"""Archived resource comparisons retain fixed cohorts, windows and exports."""

import csv
import io
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime
from typing import Any

import pytest
from openpyxl import load_workbook

from core.models.workbench_terms import (
    DECISION_GRAIN_LABELS,
    RESOURCE_STATE_LABELS,
    RESOURCE_VIEW_LABELS,
)
from core.services.scheduler.calendar.admin import CalendarAdmin
from core.services.workbench.facts import resource_calendar, resource_projection
from core.services.workbench.facts.archived_calendar import ArchivedCalendar
from core.services.workbench.facts.candidate_baseline import AdmissionBaseline
from core.services.workbench.facts.candidate_read_source import read_candidate_source
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_metrics import COVERAGE_MEMBER_FIELDS
from core.services.workbench.facts.decision_read_models import ALL_RESOURCE_METRIC_KEYS, ZERO_AVAILABLE_CAPACITY_REASON
from core.services.workbench.facts.export_cells import local_time_text
from core.services.workbench.facts.resource_projection import ResourceTaskIndex
from core.services.workbench.run import result_preparation
from core.services.workbench.run.decision_export import read_decision_export, write_run_decision_export
from core.services.workbench.run.decision_export_cells import STATE_LABELS
from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.calendar_normalization import work_calendar_normalization_context
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import BASE, api, compute, compute_two_objectives
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import FIRST_READ, add_pair, operation_ref, representative_archive
from tests.workbench.test_run_decision_api import decision

DAY = "2026-09-09"
WINDOW = {"range_start": DAY + "T08:00:00", "range_end": DAY + "T16:00:00"}


def resource_document(client, run_ref, section: Any = "resources", **query: Any):
    response = client.get(BASE + "/runs/" + run_ref + "/decision/" + section, query_string=query)
    assert response.status_code == 200, response.get_json()
    assert response.headers["Cache-Control"] == "no-store"
    return response.get_json()


def summary_part(data):
    """The combined workspace data is the decision summary plus its resource result and query."""
    return {key: value for key, value in data.items() if key not in ("resource_result", "resource_query")}


def reassigned_run(case, monkeypatch):
    add_pair(case)
    case.conn.commit()
    return representative_archive(case, monkeypatch, count=2,
        edits={-1: lambda row: row.update(machine_id="M2", operator_id="O2")})


def row_by_ref(document, resource_ref):
    return next(row for row in document["data"]["items"] if row["resource_ref"] == resource_ref)


def record_calendar_normalizations(scoped, reads):
    """Append to ``reads``, for each normalized resource calendar, the resource whose streamed archived days it reads."""
    streamed, original_stream = [], ArchivedCalendar.iter_resources
    original_calendar = resource_calendar.ResourceCalendar.__init__

    def record_stream(factory, resources, start, end):
        for ref, calendar in original_stream(factory, resources, start, end):
            streamed.append((ref, calendar["days"]))
            yield ref, calendar

    def record_calendar(value, day_rows, **kwargs):
        reads.append(next(ref for ref, days in streamed if days is day_rows))
        original_calendar(value, day_rows, **kwargs)

    scoped.setattr(ArchivedCalendar, "iter_resources", record_stream)
    scoped.setattr(resource_calendar.ResourceCalendar, "__init__", record_calendar)


def test_candidate_switch_keeps_unused_resources_and_archived_capacity(candidate_case, monkeypatch):
    case = candidate_case
    run_ref, refs = reassigned_run(case, monkeypatch=monkeypatch)
    client, _ = api(case)
    query = {**WINDOW, "selected_candidate_ref": refs[0], "reference_candidate_ref": refs[0]}
    documents = {}
    for kind, used, unused in (("machine", "M1", "M2"), ("operator", "O1", "O2")):
        document = resource_document(client, run_ref, **dict(query, resource_kind=kind))
        documents[kind] = document
        resource_refs = {case.ref(kind, used), case.ref(kind, unused)}
        assert set(document["data"]["scope"]["resource_refs"][kind]) == resource_refs
        assert {row["resource_ref"] for row in document["data"]["items"]} == resource_refs
        idle = row_by_ref(document, case.ref(kind, unused))["after"]
        assert idle["available_hours"] == 8
        assert idle["occupied_hours"] == idle["summed_load_hours"] == idle["utilization_ratio"] == 0
        assert row_by_ref(document, case.ref(kind, used))["after"]["occupied_hours"] == 0.75
        summary = document["data"]["summary"]["after"]
        assert summary["resource_count"] == 2 and summary["used_resource_count"] == 1
        assert summary["available_hours"] == 16 and summary["occupied_hours"] == 0.75
        assert summary["utilization_ratio"] == pytest.approx(0.75 / 16)
        assert summary["balance_cv"] == pytest.approx(1)
        switched = resource_document(client, run_ref, **dict(query, selected_candidate_ref=refs[-1],
                                                           reference_candidate_ref=refs[-1], resource_kind=kind))
        assert switched["data"]["scope"]["resource_refs"] == document["data"]["scope"]["resource_refs"]
        assert row_by_ref(switched, case.ref(kind, used))["after"]["occupied_hours"] == 0
        assert row_by_ref(switched, case.ref(kind, unused))["after"]["occupied_hours"] == 0.75
    window_reads, calendar_reads = [], []
    original_window = ResourceTaskIndex.window

    def record_window(index, resource, calendar, **values):
        window_reads.append(resource["ref"])
        return original_window(index, resource, calendar, **values)

    def unexpected_execution(_baseline):
        pytest.fail("普通覆盖汇总只需要真实正式成员。")

    with monkeypatch.context() as scoped:
        scoped.setattr(ResourceTaskIndex, "window", record_window)
        record_calendar_normalizations(scoped, calendar_reads)
        scoped.setattr(AdmissionBaseline, "_execution", unexpected_execution)
        overview = decision(client, run_ref, **query)["data"]
    cohort_refs = {case.ref(kind, code) for kind, codes in (("machine", ("M1", "M2")), ("operator", ("O1", "O2"))) for code in codes}
    assert set(calendar_reads) == cohort_refs and len(calendar_reads) == len(cohort_refs)
    assert all(window_reads.count(ref) == len(refs) for ref in cohort_refs)
    assert len(window_reads) == len(refs) * len(cohort_refs)
    chosen = next(row for row in overview["candidates"] if row["candidate_ref"] == refs[0])
    for kind in ("machine", "operator"):
        assert chosen["metrics"][kind + "_utilization_ratio"]["value"] == pytest.approx(documents[kind]["data"]["summary"]["after"]["utilization_ratio"])
    assert chosen["metrics"]["machine_util_avg"]["value"] == 1
    window_reads.clear()
    calendar_reads.clear()
    with monkeypatch.context() as scoped:
        scoped.setattr(ResourceTaskIndex, "window", record_window)
        record_calendar_normalizations(scoped, calendar_reads)
        default_overview = decision(client, run_ref, selected_candidate_ref=refs[0], reference_candidate_ref=refs[0])["data"]
    # 默认窗总览只读排产完成时保存的资源口径，不测量资源窗口。
    assert window_reads == [] and calendar_reads == []
    machine_refs = {case.ref("machine", code) for code in ("M1", "M2")}
    with monkeypatch.context() as scoped:
        scoped.setattr(ResourceTaskIndex, "window", record_window)
        record_calendar_normalizations(scoped, calendar_reads)
        default_machines = resource_document(
            client, run_ref, selected_candidate_ref=refs[0], reference_candidate_ref=refs[0], resource_kind="machine",
        )["data"]
    # 默认窗资源明细走同一条按需测量路径：只规整本类资源的日历各一次；候选与自身比较共用一侧，每台设备只测一次窗口。
    assert sorted(calendar_reads) == sorted(machine_refs) and sorted(window_reads) == sorted(machine_refs)
    window_reads.clear()
    calendar_reads.clear()
    assert default_overview["candidates"][0]["metrics"]["machine_occupied_hours"]["value"] == pytest.approx(0.75)
    assert default_machines["summary"]["after"]["occupied_hours"] == pytest.approx(0.75)
    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(
                selected_candidate_ref=refs[-1],
                reference_candidate_ref=refs[0],
                **WINDOW,
            ),
        )
        engine = source.resources
        with monkeypatch.context() as scoped:
            scoped.setattr(ResourceTaskIndex, "window", record_window)
            record_calendar_normalizations(scoped, calendar_reads)
            engine.prepare_keys([], metric_keys=ALL_RESOURCE_METRIC_KEYS)
            assert window_reads == calendar_reads == [] and engine.indexes == engine.tasks == {}
            engine.prepare_keys([refs[-1], "reference", refs[0]], metric_keys=ALL_RESOURCE_METRIC_KEYS)
            pair_metrics = engine.metrics(refs[-1], keys=ALL_RESOURCE_METRIC_KEYS)
            reference_metrics = engine.metrics("reference", keys=ALL_RESOURCE_METRIC_KEYS)
            assert engine.metrics(refs[0], keys=ALL_RESOURCE_METRIC_KEYS) == reference_metrics
        selected = next(row for row in overview["candidates"] if row["candidate_ref"] == refs[-1])
        public_pair = {
            key: {f: v for f, v in item.items() if f not in COVERAGE_MEMBER_FIELDS}
            for key, item in pair_metrics.items()
        }
        assert public_pair == {key: selected["metrics"][key] for key in pair_metrics}
        assert set(engine.indexes) == {refs[0], refs[-1]}
        assert source.scope["resource_refs"] == overview["scope"]["resource_refs"]
    assert set(calendar_reads) == cohort_refs and len(calendar_reads) == len(cohort_refs)
    assert all(window_reads.count(ref) == 2 for ref in cohort_refs)
    assert len(window_reads) == 2 * len(cohort_refs)
    for kind, idle in (("machine", "M2"), ("operator", "O2")):
        absent = resource_document(client, run_ref, **{**WINDOW, "comparison_mode": "admission_official",
                                                     "selected_candidate_ref": refs[0], "resource_kind": kind})
        assert absent["data"]["baseline"]["state"] == "absent"
        before = absent["data"]["summary"]["before"]
        assert before["available_hours"] == before["known_available_hours"] == 16
        assert before["known_capacity_count"] == 2
        for field in ("occupied_hours", "summed_load_hours", "utilization_ratio", "high_pressure_count"):
            assert before[field] is None and absent["data"]["summary"]["deltas"][field] is None
        # 没有参照安排：三项比例的带状态差值只能是缺值，不冒充可比较或不适用。
        assert {key: value["state"] for key, value in absent["data"]["summary"]["metric_deltas"].items()} == {
            "utilization_ratio": "unavailable", "demand_ratio": "unavailable", "peak_utilization": "unavailable",
            "balance_cv": "unavailable"}
        for row in absent["data"]["items"]:
            assert row["before"]["available_hours"] == 8 and row["before"]["high_pressure"] is None
            assert all(row["deltas"][field] is None for field in ("occupied_hours", "summed_load_hours", "utilization_ratio", "peak_utilization"))
            assert {value["state"] for value in row["metric_deltas"].values()} == {"unavailable"}
        assert row_by_ref(absent, case.ref(kind, idle))["after"]["occupied_hours"] == 0
    case.conn.execute("UPDATE WorkbenchCalendarDefaults SET periods_json='[{\"start\":\"08:00\",\"end\":\"12:00\",\"day_offset\":0}]'")
    case.conn.execute("UPDATE Machines SET name='Current lathe' WHERE machine_id='M1'")
    case.conn.commit()
    previous = documents["machine"]
    reread = resource_document(client, run_ref, **dict(query, resource_kind="machine", snapshot_ref=previous["meta"]["snapshot_ref"]))
    assert reread["data"] == previous["data"]


def test_increase_ranking_needs_a_reference_arrangement(candidate_case, monkeypatch):
    case = candidate_case
    run_ref, refs = reassigned_run(case, monkeypatch=monkeypatch)
    client, _ = api(case)
    query = {**WINDOW, "selected_candidate_ref": refs[-1], "resource_kind": "machine"}
    order = [case.ref("machine", "M2"), case.ref("machine", "M1")]
    absent = resource_document(client, run_ref, **query, comparison_mode="admission_official")["data"]
    assert absent["baseline"]["state"] == "absent"
    rankings = absent["rankings"]
    assert rankings["top_increase"] == []
    assert rankings["limit"] == 10 and rankings["total"] == len(absent["items"]) == 2
    assert [row["resource_ref"] for row in rankings["top_pressure"]] == order
    assert all("drill" in row for row in absent["items"] + rankings["top_pressure"])
    compared = resource_document(client, run_ref, **query, reference_candidate_ref=refs[0])["data"]
    assert compared["baseline"]["state"] == "available"
    increase = compared["rankings"]["top_increase"]
    assert [row["resource_ref"] for row in increase] == order
    assert [row["deltas"]["utilization_ratio"] for row in increase] == pytest.approx([0.75 / 8, -0.75 / 8])
    # 增幅排名读的数值差值与页面读的带状态差值是同一个差。
    assert [(row["metric_deltas"]["utilization_ratio"]["state"], row["metric_deltas"]["utilization_ratio"]["value"])
            for row in increase] == [("comparable", row["deltas"]["utilization_ratio"]) for row in increase]


def test_partial_night_window_splits_days_and_preserves_overlap_identity(candidate_case, monkeypatch):
    case = candidate_case
    second, boundary = case.operation(seq=2), case.operation(seq=3)
    case.conn.commit()
    calendar = CalendarAdmin(case.conn)
    context = work_calendar_normalization_context(case.conn)
    night_periods = [{"start": "22:00", "end": "06:00", "day_offset": 0}]
    calendar.repo.upsert_many([
        calendar.build_work_calendar_from_payload(
            {
                "date": DAY,
                "periods": night_periods,
                "efficiency": 1,
                "allow_normal": "yes",
                "allow_urgent": "yes",
            },
            context=context,
        )
    ])
    calendar.operator_calendar_repo.upsert_many([
        calendar.build_operator_calendar_from_payload(
            {
                "operator_id": "O1",
                "date": DAY,
                "periods": night_periods,
                "efficiency": 0.5,
                "allow_normal": "yes",
                "allow_urgent": "yes",
            },
            context=context,
        )
    ])
    case.conn.commit()
    times = {case.op_id: ("2026-09-09T23:00:00", "2026-09-10T01:00:00"),
             second: ("2026-09-10T00:00:00", "2026-09-10T02:00:00"),
             boundary: ("2026-09-10T01:30:00", "2026-09-10T02:30:00")}
    allocated_tasks = result_preparation._candidate_tasks

    def row_refs_against_operation_order(payload, identities, computation, *, candidate_key):
        """Hand each candidate its own random row refs in the reverse of operation-ref order, so the conflict's two
        separately sorted ref lists never pair up by position."""
        tasks = allocated_tasks(payload, identities, computation, candidate_key=candidate_key)
        row_refs = sorted((task["row_ref"] for task in tasks), reverse=True)
        for task, row_ref in zip(sorted(tasks, key=lambda task: task["operation_ref"]), row_refs):
            task["row_ref"] = row_ref
        return tasks

    with monkeypatch.context() as allocation:
        allocation.setattr(result_preparation, "_candidate_tasks", row_refs_against_operation_order)
        run_ref, refs = representative_archive(case, monkeypatch, case.settings(end_date="2026-09-10"), count=2,
            edits={0: lambda row: row.update(start_time=times[row["op_id"]][0], end_time=times[row["op_id"]][1])})
    client, _ = api(case)
    export_path = BASE + "/runs/" + run_ref + "/decision/export"
    query = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[0],
             "range_start": "2026-09-09T23:30:00", "range_end": "2026-09-10T01:30:00"}
    expected_refs = {operation_ref(case, case.op_id), operation_ref(case, second)}
    for kind, key in (("machine", "M1"), ("operator", "O1")):
        ref = case.ref(kind, key)
        document = resource_document(client, run_ref, **dict(query, resource_kind=kind))
        after = row_by_ref(document, ref)["after"]
        assert after["available_hours"] == after["occupied_hours"] == after["span_occupied_hours"] == 2
        assert after["summed_load_hours"] == after["span_summed_hours"] == 3
        assert after["overlap_hours"] == after["span_overlap_hours"] == 1
        assert row_by_ref(document, ref)["deltas"]["overlap_span_hours"] == 0
        assert after["outside_calendar_hours"] == 0
        assert after["utilization_ratio"] == 1 and after["demand_ratio"] == 1.5
        assert after["conflict"] is True and after["high_pressure"] is True
        day_document = resource_document(client, run_ref, "resource-days", **dict(query, resource_kind=kind, resource_ref=ref))
        days = day_document["data"]
        assert [row["date"] for row in days["items"]] == [DAY, "2026-09-10"]
        first, next_day = days["items"]
        assert first["start"] == query["range_start"] and first["end"] == "2026-09-10T00:00:00"
        assert next_day["start"] == "2026-09-10T00:00:00" and next_day["end"] == query["range_end"]
        assert first["after"]["occupied_hours"] == first["after"]["summed_load_hours"] == 0.5
        assert next_day["after"]["occupied_hours"] == 1.5 and next_day["after"]["summed_load_hours"] == 2.5
        assert first["after"]["conflicts"] == []
        conflict = next_day["after"]["conflicts"][0]
        assert (conflict["start"], conflict["end"]) == ("2026-09-10T00:00:00", "2026-09-10T01:00:00")
        assert set(conflict["operation_refs"]) == expected_refs and len(conflict["row_refs"]) == 2
        assert conflict["drill"]["candidate_ref"] == refs[0] and conflict["drill"]["resource_ref"] == ref
        task_refs = {task["operation_ref"] for day in days["items"] for task in day["after"]["tasks"]}
        assert task_refs == expected_refs
        assert operation_ref(case, boundary) not in task_refs
        # Each conflict membership names the operation of its own saved row, looked up in the same day side's tasks.
        sides = (("before", "基准"), ("after", "所选"))
        expected_conflicts = {side_label: [] for _side, side_label in sides}
        for day in days["items"]:
            for side, side_label in sides:
                owners = {task["row_ref"]: task["operation_ref"] for task in day[side]["tasks"]}
                expected_conflicts[side_label] += [(day["date"], local_time_text(item["start"]), local_time_text(item["end"]), owners[row_ref], row_ref)
                                                   for item in day[side]["conflicts"] for row_ref in item["row_refs"]]
        assert all(len(rows) == len(conflict["row_refs"]) for rows in expected_conflicts.values())
        membership_count = sum(len(rows) for rows in expected_conflicts.values())
        response = client.get(export_path, query_string=dict(query, resource_kind=kind, resource_ref=ref, section="resource-days",
                                                            snapshot_ref=day_document["meta"]["snapshot_ref"], format="xlsx"))
        assert response.status_code == 200, response.get_json()
        assert int(response.headers["X-Workbench-Row-Count"]) == len(days["items"]) + membership_count
        book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=False)
        try:
            iterator = book["资源逐日"].iter_rows()
            headers = [cell.value for cell in next(iterator)]
            day_cells = [dict(zip(headers, row)) for row in iterator]
            assert len(day_cells) == len(days["items"])
            for day, cells in zip(days["items"], day_cells):
                for side, side_label in sides:
                    members = {operation for item in day[side]["conflicts"] for operation in item["operation_refs"]}
                    for header, count in (("冲突段数", len(day[side]["conflicts"])), ("冲突工序数", len(members))):
                        cell = cells[side_label + header]
                        assert cell.value == count and type(cell.value) is int and cell.data_type == "n"
            iterator = book["资源冲突"].iter_rows()
            headers = [cell.value for cell in next(iterator)]
            conflict_cells: Any = [dict(zip(headers, row)) for row in iterator]
            assert len(conflict_cells) == membership_count
            for side_label, rows in expected_conflicts.items():
                group = [row for row in conflict_cells if row["比较侧"].value == side_label]
                assert [tuple(row[header].value for header in ("日期", "冲突起点（含）", "冲突终点（不含）", "工序永久编号", "安排永久编号"))
                        for row in group] == rows
                assert all(row["工序永久编号"].data_type == row["安排永久编号"].data_type == "s" for row in group)
        finally:
            book.close()
        shifts = resource_document(client, run_ref, **dict(query, resource_kind=kind, grain="shift"))["data"]
        heatmap = next(row for row in shifts["heatmap"]["items"] if row["resource_ref"] == ref)
        assert len(heatmap["cells"]) == 1
        shift = heatmap["cells"][0]
        assert (shift["start"], shift["end"]) == (query["range_start"], query["range_end"])
        assert shift["after"]["occupied_hours"] == 2 and shift["after"]["summed_load_hours"] == 3
        assert heatmap["continuations"] == [{"group_key": "2026-09-10", "bucket_key": shift["bucket_key"], "date": DAY,
            "start": query["range_start"], "end": query["range_end"], "continuation_start": "2026-09-10T00:00:00",
            "continuation_end": query["range_end"], "basis": "continuation_of_archived_work_period"}]
        selected_shift = resource_document(client, run_ref, "resource-days", **dict(query, resource_kind=kind, resource_ref=ref,
            grain="shift", bucket_start=shift["start"], bucket_end=shift["end"]))["data"]
        assert len(selected_shift["items"]) == 1
        assert len(selected_shift["items"][0]["after"]["tasks"]) == 2
        assert {row["row_ref"] for row in selected_shift["items"][0]["after"]["tasks"]} == {
            row["row_ref"] for day in days["items"] for row in day["after"]["tasks"]}
    reference_query = dict(query, reference_candidate_ref=refs[-1], resource_kind="machine", resource_ref=case.ref("machine", "M1"))
    compared = resource_document(client, run_ref, **reference_query)
    assert compared["data"]["items"][0]["deltas"]["overlap_span_hours"] == 1
    response = client.get(export_path, query_string=dict(reference_query, snapshot_ref=compared["meta"]["snapshot_ref"],
                                                        section="resources", format="csv"))
    assert response.status_code == 200, response.get_json()
    exported = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
    assert len(exported) == 1 and float(exported[0]["变化排程冲突覆盖时长（小时）"]) == 1
    full_shift_query = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[0], "resource_kind": "machine",
                        "resource_ref": case.ref("machine", "M1"), "grain": "shift",
                        "range_start": DAY + "T22:00:00", "range_end": "2026-09-10T06:00:00"}
    full_shift = resource_document(client, run_ref, "resource-days", **full_shift_query)
    shift_after = full_shift["data"]["items"][0]["after"]
    assert shift_after["peak_utilization"] == 3.5 / 8 and shift_after["daily_peak_utilization"] == 0.5
    for fmt in ("csv", "xlsx"):
        response = client.get(export_path, query_string={**full_shift_query, "snapshot_ref": full_shift["meta"]["snapshot_ref"],
                                                        "section": "resource-days", "format": fmt})
        assert response.status_code == 200, response.get_json()
        if fmt == "csv":
            table = list(csv.reader(io.StringIO(response.data.decode("utf-8-sig"))))
        else:
            book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=False)
            try:
                table = list(book["资源班次"].iter_rows(values_only=True))
            finally:
                book.close()
        headers, values = table[0], list(table[1])
        assert len(headers) == len(set(headers)) == len(values)
        assert float(str(values[headers.index("所选时段占用比例（%）")])) == 43.75
        assert float(str(values[headers.index("所选日峰占用比例（%）")])) == 50
        assert values[headers.index("资源粒度")] == DECISION_GRAIN_LABELS[full_shift_query["grain"]]

    midnight_query = {**full_shift_query, "range_start": "2026-09-10T00:00:00"}
    midnight = resource_document(client, run_ref, **midnight_query)["data"]
    heatmap = next(row for row in midnight["heatmap"]["items"] if row["resource_ref"] == midnight_query["resource_ref"])
    assert heatmap["cells"] == []
    assert heatmap["continuations"] == [{
        "group_key": "2026-09-10", "bucket_key": "shift:" + midnight_query["range_start"] + "/" + midnight_query["range_end"],
        "date": DAY, "start": midnight_query["range_start"], "end": midnight_query["range_end"],
        "continuation_start": midnight_query["range_start"], "continuation_end": midnight_query["range_end"],
        "basis": "continuation_of_archived_work_period"}]
    midnight_detail_query = dict(midnight_query, bucket_start=midnight_query["range_start"], bucket_end=midnight_query["range_end"])
    midnight_detail = resource_document(client, run_ref, "resource-days", **midnight_detail_query)
    assert len(midnight_detail["data"]["items"]) == 1
    tail = midnight_detail["data"]["items"][0]
    assert tail["date"] == tail["group_key"] == DAY
    assert (tail["start"], tail["end"]) == (midnight_query["range_start"], midnight_query["range_end"])
    assert tail["after"]["available_hours"] == 6
    assert {task["operation_ref"] for task in tail["after"]["tasks"]} == {
        operation_ref(case, case.op_id), operation_ref(case, second), operation_ref(case, boundary)}
    response = client.get(export_path, query_string={**midnight_detail_query,
        "snapshot_ref": midnight_detail["meta"]["snapshot_ref"], "section": "resource-days", "format": "csv"})
    assert response.status_code == 200, response.get_json()
    exported = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
    assert len(exported) == 1 and exported[0]["日期"] == DAY
    assert (exported[0]["时段起点（含）"], exported[0]["时段终点（不含）"]) == (
        local_time_text(tail["start"]), local_time_text(tail["end"]))
    assert float(exported[0]["所选可排总时长（小时）"]) == 6


def test_unknown_operator_capacity_and_known_zero_capacity_remain_distinct(candidate_case, monkeypatch):
    case = candidate_case
    add_pair(case)
    add_pair(case, "M3", "O3")
    case.conn.commit()
    calendar = CalendarAdmin(case.conn)
    context = work_calendar_normalization_context(case.conn)
    day_periods = [{"start": "08:00", "end": "16:00", "day_offset": 0}]
    calendar.operator_calendar_repo.upsert_many([
        *(
            calendar.build_operator_calendar_from_payload(
                {
                    "operator_id": "O1",
                    "date": override_day,
                    "periods": day_periods,
                    "efficiency": 1,
                    "allow_normal": "yes",
                    "allow_urgent": "yes",
                },
                context=context,
            )
            for override_day in ("2026-09-07", "2026-09-08")
        ),
        calendar.build_operator_calendar_from_payload(
            {
                "operator_id": "O2",
                "date": DAY,
                "periods": day_periods,
                "efficiency": 1,
                "allow_normal": "no",
                "allow_urgent": "no",
            },
            context=context,
        ),
    ])
    case.conn.execute(
        "INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days,status) "
        "VALUES ('S_INACTIVE','Inactive shift','2026-09-08',1,'inactive')"
    )
    case.conn.executemany(
        "INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id) VALUES (?,'S_INACTIVE')",
        [("O1",), ("O3",)],
    )
    case.conn.commit()
    slot = {"start_time": DAY + "T08:00:00", "end_time": DAY + "T08:45:00"}
    run_ref, refs = representative_archive(
        case, monkeypatch, case.settings(start_date="2026-09-08"), count=3,
        edits={
            0: lambda row: row.update(machine_id="M1", operator_id="O1", **slot),
            -2: lambda row: row.update(machine_id="M3", operator_id="O3", **slot),
            -1: lambda row: row.update(machine_id="M2", operator_id="O2", **slot),
        },
    )
    client, _ = api(case)
    query = {**WINDOW, "selected_candidate_ref": refs[0], "reference_candidate_ref": refs[0]}
    operators = resource_document(client, run_ref, **dict(query, resource_kind="operator"))
    missing = row_by_ref(operators, case.ref("operator", "O1"))["after"]
    assert missing["available_hours"] is missing["utilization_ratio"] is None
    assert missing["span_occupied_hours"] == missing["span_summed_hours"] == 0.75
    assert missing["unknown_days"] == 1
    assert missing["off_shift_actual_work"] is False and missing["zero_capacity_reservation"] is None
    summary = operators["data"]["summary"]["after"]
    assert summary["known_capacity_count"] == 1 and summary["unknown_capacity_count"] == 2
    assert summary["available_hours"] is summary["utilization_ratio"] is None
    assert summary["off_shift_actual_work_count"] == 0 and summary["known_off_shift_actual_work_count"] == 0
    assert summary["zero_capacity_reservation_count"] is None and summary["known_zero_capacity_reservation_count"] == 0
    idle_unknown = row_by_ref(operators, case.ref("operator", "O3"))["after"]
    assert idle_unknown["available_hours"] is None and idle_unknown["high_pressure"] is False
    overview = decision(client, run_ref, **query)["data"]
    chosen = next(row for row in overview["candidates"] if row["candidate_ref"] == refs[0])
    # 双信号分离：O1 班表未知上的计划预约使 zero_capacity_reservation 未知（resource_evidence_incomplete），
    # 而另一方案中 O2 在已知零容量日上的整道计划预约直接确认 zero_capacity_reservation=True（count=1）。
    planned_zero = next(row for row in overview["candidates"] if row["candidate_ref"] == refs[-1])["metrics"]["operator_zero_capacity_reservation_count"]
    assert chosen["metrics"]["operator_zero_capacity_reservation_count"]["reason"]["code"] == "resource_evidence_incomplete"
    assert planned_zero["value"] == 1 and planned_zero["state"] == "complete"
    for metric, field, expected in (("operator_available_hours", "available_hours", {case.ref("operator", "O2")}),
                                    ("operator_high_pressure_count", "high_pressure", {case.ref("operator", "O2"), case.ref("operator", "O3")}),
                                    ("operator_zero_capacity_reservation_count", "zero_capacity_reservation", {case.ref("operator", "O2"), case.ref("operator", "O3")})):
        value = chosen["metrics"][metric]
        assert "covered_resource_refs" not in value and value["member_unit"] == "operator"
        assert value["known_count"] == len(expected) and value["unknown_count"] == 3 - len(expected)
        assert expected == {row["resource_ref"] for row in operators["data"]["items"] if row["after"][field] is not None}
    machines = resource_document(client, run_ref, **dict(query, resource_kind="machine"))
    assert row_by_ref(machines, case.ref("machine", "M1"))["after"]["available_hours"] == 8
    unknown = resource_document(client, run_ref, **dict(query, resource_kind="operator", pressure_filter="unknown"))
    assert {row["resource_ref"] for row in unknown["data"]["items"]} == {case.ref("operator", "O1"), case.ref("operator", "O3")}
    alternate = dict(query, selected_candidate_ref=refs[-1], resource_kind="operator", pressure_filter="zero_capacity_reservation")
    zero = resource_document(client, run_ref, **alternate)
    assert [row["resource_ref"] for row in zero["data"]["items"]] == [case.ref("operator", "O2")]
    unfiltered = resource_document(client, run_ref, **dict(alternate, pressure_filter="all"))
    actual = row_by_ref(unfiltered, case.ref("operator", "O2"))["after"]
    assert actual["available_hours"] == actual["occupied_hours"] == 0
    assert actual["outside_calendar_hours"] == 0.75 and actual["unknown_days"] == 0
    assert actual["utilization_ratio"] is None
    assert actual["off_shift_actual_work"] is False and actual["zero_capacity_reservation"] is True
    assert actual["calendar_state"] == "complete" and actual["actual_work_state"] == "not_recorded"
    # 两侧都确认这一天没有可排容量：资源行、逐日、热力图格（含默认窗口的缓存日）的三项比例差值都是“两侧不适用”；
    # 班表未知的资源与汇总只能是缺值。
    idle = {"value": None, "state": "not_applicable", "direction": "neutral", "reference_value": None,
            "selected_value": None, "reason": ZERO_AVAILABLE_CAPACITY_REASON}
    ratios = ("utilization_ratio", "demand_ratio", "peak_utilization")
    rest_ref, unknown_ref = case.ref("operator", "O2"), case.ref("operator", "O1")
    assert row_by_ref(unfiltered, rest_ref)["metric_deltas"] == {field: idle for field in ratios}
    assert {value["state"] for value in row_by_ref(unfiltered, unknown_ref)["metric_deltas"].values()} == {"unavailable"}
    assert {key: value["state"] for key, value in unfiltered["data"]["summary"]["metric_deltas"].items()} == {
        "utilization_ratio": "unavailable", "demand_ratio": "unavailable", "peak_utilization": "unavailable",
        "balance_cv": "unavailable"}
    rest_cells = next(row for row in unfiltered["data"]["heatmap"]["items"] if row["resource_ref"] == rest_ref)["cells"]
    assert [cell["metric_deltas"]["utilization_ratio"] for cell in rest_cells] == [idle]
    rest_days = resource_document(client, run_ref, "resource-days", **dict(
        query, selected_candidate_ref=refs[-1], resource_kind="operator", resource_ref=rest_ref))["data"]
    assert [item["metric_deltas"] for item in rest_days["items"]] == [{field: idle for field in ratios}]
    assert rest_days["summary"]["metric_deltas"] == {field: idle for field in ratios}
    default_window = resource_document(client, run_ref, selected_candidate_ref=refs[-1], reference_candidate_ref=refs[0],
                                       resource_kind="operator")["data"]
    default_cells = next(row for row in default_window["heatmap"]["items"] if row["resource_ref"] == rest_ref)["cells"]
    assert next(cell for cell in default_cells if cell["date"] == DAY)["metric_deltas"] == {field: idle for field in ratios}


def test_overnight_planned_span_window_states_its_own_capacity_reason_on_every_window_surface(candidate_case):
    """一道 10 小时计划工序在 08:00–16:00 班表上 09-09 08:00 开工、跨夜到 09-10 10:00 完工，按 09-09 20:00 至 09-10 11:00 查看。
    所选侧整道预约在 09-10 08:00–10:00 有正工作窗口交集且无班外实绩，因此在首个零容量子日、后一子日、整窗、周热格、周明细与 CSV 中
    双信号（off_shift_actual_work / zero_capacity_reservation）均为确定 False；
    无正式计划的参照侧（work_available=False）在所有子日与窗口双信号一律为未知（None）。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_hours=10 WHERE id=?", (case.op_id,))
    case.conn.commit()
    run_ref, refs = compute(case)
    client, _ = api(case)
    m1 = case.ref("machine", "M1")
    query = {"range_start": DAY + "T20:00:00", "range_end": "2026-09-10T11:00:00", "selected_candidate_ref": refs[0],
             "comparison_mode": "admission_official", "resource_kind": "machine"}

    def evidence(side):
        return (side["available_hours"], side["zero_capacity_days"],
                side["off_shift_actual_work"], side["zero_capacity_reservation"])

    days = resource_document(client, run_ref, "resource-days", **dict(query, resource_ref=m1))["data"]["items"]
    assert [[(row["start"], row["end"], row["is_actual"]) for row in day["after"]["reservations"]] for day in days] == [
        [(DAY + "T08:00:00", "2026-09-10T10:00:00", False)]] * 2
    assert [(day["start"], day["end"], evidence(day["after"]), evidence(day["before"])) for day in days] == [
        (DAY + "T20:00:00", "2026-09-10T00:00:00", (0, 1, False, False), (0, 1, None, None)),
        ("2026-09-10T00:00:00", "2026-09-10T11:00:00", (3, 0, False, False), (3, 0, None, None))]
    document = resource_document(client, run_ref, **query)
    week_cell, = next(row for row in resource_document(client, run_ref, **dict(query, grain="week"))["data"]["heatmap"]["items"]
                      if row["resource_ref"] == m1)["cells"]
    week_days = resource_document(client, run_ref, "resource-days", **dict(query, resource_ref=m1, grain="week"))
    week_item, = week_days["data"]["items"]
    window = row_by_ref(document, m1)
    assert (window["after"]["span_occupied_hours"], window["after"]["occupied_hours"], window["after"]["outside_calendar_hours"]) == (14, 2, 12)
    assert (week_item["start"], week_item["end"]) == (query["range_start"], query["range_end"])
    surfaces = [window, week_cell, week_item, week_days["data"]["summary"]]
    assert [(evidence(value["after"]), evidence(value["before"])) for value in surfaces] == [((3, 1, False, False), (3, 1, None, None))] * 4
    export_path = BASE + "/runs/" + run_ref + "/decision/export"
    for section, values, snapshot in (("resources", query, document),
                                      ("resource-days", dict(query, resource_ref=m1, grain="week"), week_days)):
        response = client.get(export_path, query_string={**values, "snapshot_ref": snapshot["meta"]["snapshot_ref"], "section": section,
                                                         "format": "csv"})
        assert response.status_code == 200, response.get_json()
        text = response.data.decode("utf-8-sig")
        exported, = [row for row in csv.DictReader(io.StringIO(text)) if row["资源永久编号"] == m1]
        assert [exported[side + field] for side in ("所选", "基准") for field in ("非工作时段实绩", "零容量时段预约", "零容量天数")] == [
            "否", "否", "1", "", "", "1"]


def test_hour_pressure_tracks_display_page_and_exports_its_exact_filter_window(candidate_case, monkeypatch):
    case = candidate_case
    run_ref, refs = reassigned_run(case, monkeypatch=monkeypatch)
    client, _ = api(case)
    query = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[0], "resource_kind": "machine", "grain": "hour",
             "range_start": DAY + "T00:00:00", "range_end": "2026-09-11T00:00:00", "heatmap_size": 7,
             "pressure_filter": "high_pressure", "pressure_threshold": 0.7}
    first = resource_document(client, run_ref, **query)
    assert first["data"]["items"] == []
    second = resource_document(client, run_ref, **dict(query, heatmap_page=2))
    data = second["data"]
    assert [row["resource_ref"] for row in data["items"]] == [case.ref("machine", "M1")]
    assert data["filters"]["display_start"] == DAY + "T07:00:00"
    assert data["filters"]["display_end"] == DAY + "T14:00:00"
    assert data["scope"]["range_start"] == query["range_start"] and data["scope"]["range_end"] == query["range_end"]
    row = data["items"][0]
    assert row["after"]["available_hours"] == 16 and row["after"]["occupied_hours"] == 0.75
    assert row["filter_summary"]["high_pressure_period_count"] == 1
    assert row["filter_summary"]["period_peak_utilization"] == 0.75
    assert row["filter_summary"]["daily_peak_utilization"] == pytest.approx(0.75 / 6)
    stale = client.get(BASE + "/runs/" + run_ref + "/decision/resources", query_string=dict(query, heatmap_page=2,
        snapshot_ref=first["meta"]["snapshot_ref"]))
    assert stale.status_code == 409
    effective = {key: value for key, value in data["filters"].items() if key != "section" and value is not None}
    export_query = {**{key: value for key, value in query.items() if key != "heatmap_size"}, **effective, "snapshot_ref": second["meta"]["snapshot_ref"], "section": "resources", "format": "csv"}
    response = client.get(BASE + "/runs/" + run_ref + "/decision/export", query_string=export_query)
    assert response.status_code == 200, response.get_json()
    exported = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
    assert [row["资源永久编号"] for row in exported] == [case.ref("machine", "M1")]
    assert exported[0]["筛选时段起点（含）"] == local_time_text(data["filters"]["display_start"])
    assert exported[0]["筛选时段终点（不含）"] == local_time_text(data["filters"]["display_end"])
    assert exported[0]["范围起点（含）"] == local_time_text(data["scope"]["range_start"])
    assert exported[0]["范围终点（不含）"] == local_time_text(data["scope"]["range_end"])
    assert exported[0]["筛选时段高负荷区间"] == "；".join(f"{local_time_text(period['start'])} / {local_time_text(period['end'])}"
                                                    for period in row["filter_summary"]["high_pressure_periods"])
    assert exported[0]["资源指标版本"] == "decision-resource-v5"
    assert float(exported[0]["筛选时段峰占用比例（%）"]) == 75
    assert int(exported[0]["筛选时段高负荷数"]) == 1


def test_full_candidate_view_exposes_uncovered_official_pressure(candidate_case):
    case = candidate_case
    add_pair(case)
    case.batch("B2", quantity=1)
    second_id = case.operation("B2", unit_hours=6, machine_id="M2", operator_id="O2")
    case.conn.commit()
    _, old_refs = compute(case, case.settings("B1", "B2"))
    adopter = service(case.conn)
    preview = adopter.preview(old_refs[0])
    assert preview["validation"]["can_adopt"] is True, preview
    adopted = adopter.adopt(old_refs[0], preview["write_context"]["write_token"], "resource-formal-isolated-adopt", INTENT)
    assert adopted["ok"] is True
    # 1) 发布后 B2 改了工种且缺设备走 exclude：仍在在用底盘但候选中未排上，覆盖表按正式版发布时的工种命名并导出“缺失正式”。
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute(
        "UPDATE BatchOperations SET op_type_id='T2', op_type_name='Milling', machine_id=NULL, operator_id=NULL WHERE id=?",
        (second_id,),
    )
    case.conn.commit()
    accepted_missing = case.accept(
        key="resource-b2-missing-formal-run",
        settings=case.settings("B1", missing_resource_policy="exclude"),
    )
    res_missing = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
        accepted_missing["run_ref"], admit_claim=nullcontext(True)
    )
    miss_run_ref, miss_selected = res_missing["run_ref"], res_missing["candidates"][0]["candidate_ref"]
    client, _ = api(case)
    miss_query = {**WINDOW, "comparison_mode": "admission_official", "selected_candidate_ref": miss_selected}
    miss_complete = resource_document(client, miss_run_ref, **dict(miss_query, resource_view="full_candidate"))
    miss_coverage = miss_complete["data"]["coverage"]["after"]
    assert miss_coverage["formal_state"] == "available" and miss_coverage["formal_operation_count"] == 2
    assert miss_coverage["covered_formal_operation_count"] == 1 and miss_coverage["formal_coverage_complete"] is False
    assert miss_coverage["missing_formal_operation_count"] == 1
    assert {row["operation_ref"] for row in miss_coverage["missing_formal_arrangements"]} == {operation_ref(case, second_id)}
    assert miss_coverage["unplanned_operation_count"] == 1 and miss_coverage["deferred_operation_count"] == 0
    assert not {"missing_formal_operation_refs", "unplanned_operation_refs", "deferred_operation_refs"}.intersection(miss_coverage)
    response = client.get(BASE + "/runs/" + miss_run_ref + "/decision/export", query_string=dict(
        miss_query, resource_view="full_candidate", snapshot_ref=miss_complete["meta"]["snapshot_ref"], section="resources", format="xlsx"))
    assert response.status_code == 200, response.get_json()
    book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=False)
    try:
        iterator = book["覆盖工序"].iter_rows(values_only=True)
        headers = next(iterator)
        exported = [dict(zip(headers, row)) for row in iterator]
    finally:
        book.close()
    # 覆盖明细里保留正式版发布时的工种（Turning），导出覆盖工序表按本次受理目录（Milling）列出。
    assert [row["process_label"] for row in miss_coverage["missing_formal_arrangements"]] == ["Turning"]
    missing_rows = [
        (row["比较侧"], row["分类"], row["工序永久编号"], row["批次永久编号"], row["批次编号"], row["工序号"], row["工序名称"])
        for row in exported
        if row["分类"] == "缺失正式"
    ]
    assert missing_rows == [("所选", "缺失正式", operation_ref(case, second_id), case.ref("batch", "B2"), "B2", 1, "Milling")]

    # 2) 将 B2 撤出在用底盘后只排 B1：selected_batches 仅含 M1，full_candidate 仍暴露正式版 M2 的 6 小时占用与钻取。
    from tests.workbench.batch_support import withdraw_batch

    withdraw_batch(case.conn, "B2")
    accepted = case.accept(key="resource-b1-only-run", settings=case.settings("B1"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, selected = result["run_ref"], result["candidates"][0]["candidate_ref"]
    query = {**WINDOW, "comparison_mode": "admission_official", "selected_candidate_ref": selected}
    contribution = resource_document(client, run_ref, **dict(query, resource_view="selected_batches"))
    complete = resource_document(client, run_ref, **dict(query, resource_view="full_candidate"))
    assert contribution["data"]["scope"]["resource_refs"]["machine"] == [case.ref("machine", "M1")]
    assert set(complete["data"]["scope"]["resource_refs"]["machine"]) == {case.ref("machine", "M1"), case.ref("machine", "M2")}
    other = row_by_ref(complete, case.ref("machine", "M2"))
    assert other["before"]["occupied_hours"] == 6 and other["after"]["occupied_hours"] == 0
    coverage = complete["data"]["coverage"]["after"]
    assert coverage == contribution["data"]["coverage"]["after"]
    assert coverage["formal_state"] == "available" and coverage["formal_operation_count"] == 1
    assert coverage["covered_formal_operation_count"] == 1 and coverage["formal_coverage_complete"] is True
    assert coverage["missing_formal_operation_count"] == 0
    assert coverage["unplanned_operation_count"] == coverage["deferred_operation_count"] == 0
    assert other["drill"]["reference"]["reference_view"] is True
    assert other["drill"]["reference"]["plan_ref"] == adopted["data"]["official_plan"]["plan_ref"]


def test_partial_worker_resource_load_keeps_ordinary_unplanned_demand_visible(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1,due_date=? WHERE batch_id='B1'", (DAY,))
    case.conn.execute("UPDATE BatchOperations SET unit_hours=5 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1, due_date="2026-09-10")
    second_id = case.operation("B2", unit_hours=6)
    case.config(dispatch_mode="batch_order", sort_strategy="due_date_first")
    run_ref, refs = compute(case, case.settings("B1", "B2", end_date=DAY))
    client, _ = api(case)
    query = {**WINDOW, "selected_candidate_ref": refs[0], "reference_candidate_ref": refs[0]}
    document = resource_document(client, run_ref, **query)
    machine = row_by_ref(document, case.ref("machine", "M1"))["after"]
    assert machine["available_hours"] == 8 and machine["occupied_hours"] == machine["summed_load_hours"] == 5
    assert machine["utilization_ratio"] == 0.625
    coverage = document["data"]["coverage"]["after"]
    assert coverage["formal_state"] == "absent"
    assert coverage["unplanned_operation_count"] == 1
    assert coverage["deferred_operation_count"] == 0
    full = resource_document(client, run_ref, **dict(query, resource_view="full_candidate"))
    assert full["data"]["coverage"]["after"] == coverage
    formal_query = {key: value for key, value in query.items() if key != "reference_candidate_ref"}
    formal_query["comparison_mode"] = "admission_official"
    formal = resource_document(client, run_ref, **formal_query)
    assert formal["data"]["baseline"]["state"] == "absent"
    assert formal["data"]["coverage"]["before"]["unplanned_operation_count"] == 2
    export_path = BASE + "/runs/" + run_ref + "/decision/export"
    response = client.get(export_path, query_string=dict(formal_query, snapshot_ref=formal["meta"]["snapshot_ref"],
                                                        section="resources", format="xlsx"))
    assert response.status_code == 200, response.get_json()
    assert int(response.headers["X-Workbench-Row-Count"]) == 2
    book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=False)
    try:
        iterator = book["覆盖工序"].iter_rows(values_only=True)
        headers = next(iterator)
        exported = [dict(zip(headers, row)) for row in iterator]
        assert len(exported) == 1
        row = exported[0]
        assert (row["比较侧"], row["分类"], row["工序永久编号"]) == ("所选", "其他未安排", operation_ref(case, second_id))
        assert row["排产编号"] == run_ref and row["所选方案编号"] == refs[0]
        assert row["批次永久编号"] == case.ref("batch", "B2") and row["批次编号"] == "B2"
        iterator = book["资源影响"].iter_rows()
        headers = [cell.value for cell in next(iterator)]
        resources = [dict(zip(headers, row)) for row in iterator]
        assert len(resources) == 1
        resource = resources[0]
        assert resource["所选其他未安排工序数"].value == 1 and resource["所选其他未安排工序数"].data_type == "n"
        assert type(resource["所选其他未安排工序数"].value) is int
        # 排产时没有正式计划：正式范围的三个数留空，完整覆盖写“不适用”，与页面“排产时尚无正式计划。”一致。
        assert [resource[header].value for header in ("正式归档工序数", "所选覆盖正式工序数", "所选完整覆盖正式范围",
                                                      "所选缺失正式工序数")] == [None, None, "不适用", None]
        read_scope = formal["data"]["scope"]
        assert resource["范围起点（含）"].value == local_time_text(read_scope["range_start"])
        assert resource["范围终点（不含）"].value == local_time_text(read_scope["range_end"])
        assert resource["资源视角"].value == RESOURCE_VIEW_LABELS[read_scope["resource_view"]]
        read = row_by_ref(formal, resource["资源永久编号"].value)
        for side, label in (("before", "基准"), ("after", "所选")):
            assert resource[label + "覆盖状态"].value == RESOURCE_STATE_LABELS[read[side]["state"]]
            assert resource[label + "班表完整状态"].value == STATE_LABELS[read[side]["calendar_state"]]
            assert resource[label + "实际工作片段状态"].value == "未记录实际工作片段"
        assert resource["所选方案编号"].value == refs[0]
        scope = {row[0]: row[1] if len(row) > 1 else None for row in book["比较范围"].iter_rows(values_only=True)}
        assert scope["比较模式"] == "排产时的正式计划" and scope["查看基准状态"] == "排产时无正式计划"
        assert scope["查看基准编号"] == formal["data"]["baseline"]["baseline_ref"] and scope["所选方案编号"] == refs[0]
    finally:
        book.close()


def test_resource_paging_heatmap_snapshot_and_full_filtered_exports(candidate_case, monkeypatch):
    import json
    from collections import Counter

    from core.services.workbench.run.decision_resource_engine import DecisionResources

    case = candidate_case
    batch_codes, op_ids = ["B1"], [case.op_id]
    for index in range(2, 26):
        machine, operator, batch = f"M{index:02d}", f"O{index:02d}", f"B{index:02d}"
        add_pair(case, machine, operator, r"设备'甲\N" + str(index))
        case.batch(batch)
        op_ids.append(case.operation(batch, machine_id=machine, operator_id=operator))
        batch_codes.append(batch)
    case.conn.commit()
    # 后两个方案在 M1 的 8 小时班里逐日改占（基准、所选两个结束时刻）：第一天是 B1 那道工序，占 4 与 4.4 小时；后三天把
    # B02–B04 的工序挪到 M1，占 (7.8, 7.9)、(4.4, 4.6)、(4, 4.05) 小时。
    occupied_until = {DAY: ("12:00:00", "12:24:00"), "2026-09-10": ("15:48:00", "15:54:00"),
                      "2026-09-11": ("12:24:00", "12:36:00"), "2026-09-14": ("12:00:00", "12:03:00")}

    def arranged_on_m1(side):
        ends = {op_id: (day, until[side]) for op_id, (day, until) in zip(op_ids, occupied_until.items())}

        def edit(row):
            if row["op_id"] in ends:
                day, end = ends[row["op_id"]]
                row.update(machine_id="M1", operator_id="O1", start_time=day + "T08:00:00", end_time=day + "T" + end)
        return edit

    run_ref, refs = representative_archive(case, monkeypatch, case.settings(*batch_codes), count=3,
                                           edits={1: arranged_on_m1(0), 2: arranged_on_m1(1)})
    client, _ = api(case)
    query = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[0], "resource_kind": "machine",
             "resource_view": "selected_batches", "range_start": DAY + "T00:00:00", "range_end": "2026-10-04T00:00:00",
             "sort": "label", "order": "asc"}
    calendar_refs, measurement_refs, calculation_keys, full_cells, drill_calls = [], [], [], [], []
    day_facts_calls, day_statistics_calls = [], []
    single_windows, bulk_windows = [], []
    measurements = []
    original_measurement = resource_projection._ResourceMeasurement.__init__
    original_values = resource_projection._ResourceMeasurement._values
    original_cell = resource_projection._ResourceMeasurement.cell
    original_drill = DecisionResources.drill
    original_facts = ResourceTaskIndex.period_facts
    original_statistics = resource_projection._ResourceMeasurement.period_statistics
    original_single = resource_projection.ResourceUtilizationMetrics.window
    original_bulk = resource_projection.ResourceUtilizationMetrics.windows_at_boundaries

    def record_facts(index, resource, calendar, **kwargs):
        day_facts_calls.append(resource["ref"])
        return original_facts(index, resource, calendar, **kwargs)

    def record_statistics(value, low, high, calendar_days, grain, group, threshold, *, whole=False):
        day_statistics_calls.append((value.resource["ref"], low, high))
        return original_statistics(value, low, high, calendar_days, grain, group, threshold, whole=whole)

    def record_single(metrics, low, high, **kwargs):
        single_windows.append((id(metrics), low, high))
        return original_single(metrics, low, high, **kwargs)

    def record_bulk(metrics, boundaries, **kwargs):
        for index, raw in enumerate(original_bulk(metrics, boundaries, **kwargs)):
            bulk_windows.append((id(metrics), boundaries[index], boundaries[index + 1]))
            yield raw

    def record_measurement(value, resource, *args, **kwargs):
        measurement_refs.append(resource["ref"])
        original_measurement(value, resource, *args, **kwargs)
        measurements.append(value)

    def record_values(value, low, high, calendar_days, *, potential_work=None, prepared=None):
        result = original_values(value, low, high, calendar_days, potential_work=potential_work, prepared=prepared)
        effective_work = (result.raw["span_occupied_hours"] > 0 or not value.work_available
                          if potential_work is None else potential_work)
        calculation_keys.append((value.resource["ref"], low, high, value._day_key(calendar_days), effective_work))
        return result

    def record_cell(value, low, high, calendar_days, *, whole=False):
        full_cells.append((value.resource["ref"], whole))
        return original_cell(value, low, high, calendar_days, whole=whole)

    def record_drill(engine, key, resource, **kwargs):
        drill_calls.append((key, resource["ref"]))
        return original_drill(engine, key, resource, **kwargs)

    with monkeypatch.context() as scoped:
        record_calendar_normalizations(scoped, calendar_refs)
        scoped.setattr(resource_projection._ResourceMeasurement, "__init__", record_measurement)
        scoped.setattr(resource_projection._ResourceMeasurement, "_values", record_values)
        scoped.setattr(resource_projection._ResourceMeasurement, "cell", record_cell)
        scoped.setattr(DecisionResources, "drill", record_drill)
        scoped.setattr(ResourceTaskIndex, "period_facts", record_facts)
        scoped.setattr(resource_projection._ResourceMeasurement, "period_statistics", record_statistics)
        scoped.setattr(resource_projection.ResourceUtilizationMetrics, "window", record_single)
        scoped.setattr(resource_projection.ResourceUtilizationMetrics, "windows_at_boundaries", record_bulk)
        first = resource_document(client, run_ref, **dict(query, heatmap_size=7))
    cohort_refs = set(first["data"]["scope"]["resource_refs"]["machine"])
    assert len(cohort_refs) == 25
    assert Counter(calendar_refs) == Counter(measurement_refs) == Counter({ref: 1 for ref in cohort_refs})
    assert len(calculation_keys) == 25 * (1 + 25) + 20 * 7 and len(set(calculation_keys)) == 650
    assert sum(len(key[3]) == 1 for key in calculation_keys) == 25 * 25 + 20 * 7
    assert len(single_windows) == 25 + 20 * 7 and len(bulk_windows) == 25 * 25
    assert len(single_windows + bulk_windows) == 790 and len(set(single_windows + bulk_windows)) == 650
    assert Counter(Counter(calculation_keys).values()) == {1: 510, 2: 140}
    duplicates = {key for key, count in Counter(calculation_keys).items() if count == 2}
    assert {(key[0], key[1], key[2]) for key in duplicates} == {
        (row["resource_ref"], datetime.fromisoformat(cell["start"]), datetime.fromisoformat(cell["end"]))
        for row in first["data"]["heatmap"]["items"] for cell in row["cells"]}
    retained_contexts = sum(len(value._value_cache) for value in measurements)
    retained_variants = sum(sum(len(variants) for variants in value._value_cache.values()) for value in measurements)
    assert retained_contexts == retained_variants == 25 + 20 * 7
    assert all(all(value._value_cache.values()) for value in measurements)
    assert Counter(whole for _ref, whole in full_cells) == {True: 25, False: 20 * 7}
    assert day_facts_calls == [] and len(day_statistics_calls) == 20 * 7
    output_rows = (first["data"]["items"] + first["data"]["rankings"]["top_pressure"] +
                   first["data"]["rankings"]["top_increase"])
    output_refs = {row["resource_ref"] for row in output_rows}
    assert Counter(drill_calls) == Counter({(key, ref): 1 for key in (refs[0], "reference") for ref in output_refs})
    print("U5_RESOURCE_FACT_COUNTS=" + json.dumps({
        "resources": len(cohort_refs), "natural_days": 25, "visible_resources": 20, "visible_buckets": 7,
        "normalized_calendars": len(calendar_refs), "measurements": len(measurement_refs),
        "numeric_calculations": len(calculation_keys), "unique_numeric_keys": len(set(calculation_keys)),
        "complete_window_rows": 25, "complete_period_rows": len(full_cells) - 25,
        "drill_resources": len(output_refs), "drill_locations": len(drill_calls),
        "single_metrics_windows": len(single_windows), "bulk_metrics_windows": len(bulk_windows),
        "retained_value_contexts": retained_contexts, "retained_value_variants": retained_variants,
        "intentional_visible_recalculations": len(duplicates),
        "full_day_period_facts_calls": len(day_facts_calls), "visible_period_statistics": len(day_statistics_calls),
        "public_period_sides": 2 * 20 * 7}, sort_keys=True))
    token = first["meta"]["snapshot_ref"]
    page = first["data"]["page"]
    assert (page["number"], page["size"], page["total"], page["has_more"]) == (1, 20, 25, True)
    second = resource_document(client, run_ref, **dict(query, page=2, snapshot_ref=token, heatmap_size=7))
    rows = first["data"]["items"] + second["data"]["items"]
    assert len(rows) == len({row["resource_ref"] for row in rows}) == 25
    assert rows == sorted(rows, key=lambda row: (row["label"], row["resource_ref"]))
    assert len(first["data"]["items"]) == 20 and len(second["data"]["items"]) == 5
    for row in output_rows:
        for key in ("selected", "reference"):
            assert row["drill"][key]["resource_ref"] == row["resource_ref"]
            assert row["drill"][key]["candidate_ref"] == refs[0]
    other_dates = resource_document(client, run_ref, **dict(query, heatmap_page=2, heatmap_size=7, snapshot_ref=token))
    assert other_dates["data"]["summary"] == first["data"]["summary"]
    assert {row["date"] for row in other_dates["data"]["heatmap"]["buckets"]}.isdisjoint(
        row["date"] for row in first["data"]["heatmap"]["buckets"])
    assert len(first["data"]["heatmap"]["items"]) == 20
    assert all(len(row["cells"]) == 7 for row in first["data"]["heatmap"]["items"])
    path = BASE + "/runs/" + run_ref + "/decision/resources"
    for change in ({"range_end": "2026-10-03T00:00:00"}, {"resource_view": "full_candidate"}, {"pressure_filter": "high_pressure"}):
        response = client.get(path, query_string=dict(query, snapshot_ref=token, **change))
        assert response.status_code == 409 and response.get_json()["error"]["code"] == "snapshot_stale"
    export_path = BASE + "/runs/" + run_ref + "/decision/export"
    for fmt in ("csv", "xlsx"):
        response = client.get(export_path, query_string=dict(query, snapshot_ref=token, section="resources", format=fmt))
        assert response.status_code == 200, response.get_json()
        assert int(response.headers["X-Workbench-Row-Count"]) == 25
        if fmt == "csv":
            reader = csv.DictReader(io.StringIO(response.data.decode("utf-8-sig")))
            assert reader.fieldnames is not None and len(reader.fieldnames) == len(set(reader.fieldnames))
            exported = list(reader)
        else:
            book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=False)
            try:
                assert book.sheetnames == ["资源影响", "覆盖工序", "指标计算方式", "比较范围"]
                coverage_rows = list(book["覆盖工序"].iter_rows(values_only=True))
                assert len(coverage_rows) == 1 and "工序永久编号" in coverage_rows[0]
                iterator = book["资源影响"].iter_rows()
                headers = [cell.value for cell in next(iterator)]
                assert len(headers) == len(set(headers))
                cells = [dict(zip(headers, row)) for row in iterator]
                exported = [{name: cell.value for name, cell in row.items()} for row in cells]
                assert all(row["所选占用比例（%）"].data_type == "n" for row in cells)
                for header in ("所选其他未安排工序数", "所选缺料未安排工序数"):
                    assert all(row[header].data_type == "n" and type(row[header].value) is int and row[header].value == 0 for row in cells)
                definitions: Any = book["指标计算方式"].iter_rows(values_only=True)
                definition_headers = next(definitions)
                assert {dict(zip(definition_headers, row))["常用指标"] for row in definitions} == {"是", "否"}
            finally:
                book.close()
        assert [row["资源永久编号"] for row in exported] == [row["resource_ref"] for row in rows]
        for actual, expected in zip(exported, rows):
            assert float(actual["所选占用比例（%）"]) == pytest.approx(expected["after"]["utilization_ratio"] * 100)
            assert float(actual["所选日峰占用比例（%）"]) == pytest.approx(expected["after"]["daily_peak_utilization"] * 100)
            assert "所选时段占用比例（%）" not in actual
            assert actual["资源名称"] == expected["label"]
        # 排产时没有正式计划：两种格式的正式范围三个数都留空，完整覆盖写“不适用”。
        empty = "" if fmt == "csv" else None
        assert {tuple(row[header] for header in ("正式归档工序数", "所选覆盖正式工序数", "所选完整覆盖正式范围", "所选缺失正式工序数"))
                for row in exported} == {(empty, empty, "不适用", empty)}
    combined = client.get(export_path, query_string=dict(query, snapshot_ref=token, section="all", filter_section="resources", format="xlsx"))
    assert combined.status_code == 200, combined.get_json()
    book = load_workbook(io.BytesIO(combined.data), read_only=True, data_only=True)
    try:
        assert book.sheetnames == ["方案总览", "批次影响", "工序变化", "资源影响", "覆盖工序", "准备需求", "工种切换",
                                  "推荐说明", "工序安排", "剩余需求", "共同计算", "目标预算", "进步事件", "搜索动作", "搜索阶段",
                                  "评价范围", "范围成员", "真实桥接", "指标计算方式", "比较范围"]
        assert len(list(book["资源影响"].iter_rows(values_only=True))) - 1 == 25
    finally:
        book.close()
    actual, _snapshot = read_decision_export(case.conn, run_ref, "resources", **FIRST_READ, **query)
    assert len(actual["export_resources"][0]["items"]) == 25
    assert all({"before", "after", "filter_summary"}.issubset(row) and "drill" not in row
               for row in actual["export_resources"][0]["items"])
    boundary = deepcopy(actual)
    coverage = boundary["export_resources"][0]["coverage"]
    # The renderer's bound: 2,400 real operations (80 batches of 30, never scheduled) give each coverage class 800
    # complete rows in the shape ``coverage_operation_rows`` writes, every class's refs joined past one cell's 32,767.
    catalog = []
    for batch_number in range(1, 81):
        code = f"C{batch_number:02d}"
        case.batch(code)
        catalog += [(operation_ref(case, case.operation(code, seq=seq)), case.ref("batch", code), code, seq) for seq in range(1, 31)]
    case.conn.commit()
    categories = ("缺失正式", "其他未安排", "缺料未安排")
    coverage_rows = {category: sorted(catalog[index * 800:(index + 1) * 800]) for index, category in enumerate(categories)}
    assert all(len("、".join(row[0] for row in rows)) > 32767 for rows in coverage_rows.values())
    boundary["export_coverage_operations"] = [[run_ref, refs[0], refs[0], "所选", category, *row, "Turning"]
                                              for category in categories for row in coverage_rows[category]]
    coverage.update(
        formal_state="available", formal_operation_count=800, covered_formal_operation_count=0, formal_coverage_complete=False,
        missing_formal_operation_count=800, unplanned_operation_count=800, deferred_operation_count=800,
    )
    source_query = {key: value for key, value in query.items() if key not in ("resource_kind", "sort", "order")}
    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(store, run_ref, admitted_query=admit_decision_query(**source_query))
        engine = source.resources
        resource = engine.resource(case.ref("machine", "M1"), "machine")
        calendar = engine.resource_calendar(resource)
        hour_start, hour_end = datetime.fromisoformat(DAY + "T08:00:00"), datetime.fromisoformat(DAY + "T09:00:00")
        detailed = engine.periods(resource, threshold=0.9, grain="hour", start=hour_start, end=hour_end, details=True)[0]
        assert detailed["before"]["tasks"][0]["drill"]["candidate_ref"] == refs[0]
        assert detailed["after"]["tasks"][0]["drill"]["candidate_ref"] == refs[0]
        original_index = engine.index(refs[0])
        assert detailed["after"]["high_pressure"] is False and detailed["after"]["pressure_threshold"] == 0.9
        measured = []
        with monkeypatch.context() as scoped:
            scoped.setattr(resource_projection._ResourceMeasurement, "__init__",
                           lambda *args, _init=resource_projection._ResourceMeasurement.__init__, **kwargs:
                           measured.append(args[1]["ref"]) or _init(*args, **kwargs))
            refreshed = engine.periods(resource, threshold=0.7, grain="hour", start=hour_start, end=hour_end)[0]
        assert measured == [] and engine.index(refs[0]) is original_index and engine.resource_calendar(resource) is calendar
        assert refreshed["after"]["occupied_hours"] == detailed["after"]["occupied_hours"] == 0.75
        assert refreshed["after"]["pressure_threshold"] == 0.7 and refreshed["after"]["high_pressure"] is True
    download = write_run_decision_export(boundary, first["meta"], "xlsx", "resources")
    assert download.row_count == 25 + 3 * 800
    book = load_workbook(io.BytesIO(download.content), read_only=True, data_only=False)
    try:
        assert book.sheetnames == ["资源影响", "覆盖工序", "指标计算方式", "比较范围"]
        iterator = book["资源影响"].iter_rows()
        headers = [cell.value for cell in next(iterator)]
        resource_cells = [dict(zip(headers, row)) for row in iterator]
        assert len(resource_cells) == 25
        assert resource_cells[0]["正式归档工序数"].value == 800
        assert resource_cells[0]["所选覆盖正式工序数"].value == 0 and resource_cells[0]["所选完整覆盖正式范围"].value == "否"
        for header in ("所选缺失正式工序数", "所选其他未安排工序数", "所选缺料未安排工序数"):
            assert all(row[header].data_type == "n" and type(row[header].value) is int and row[header].value == 800 for row in resource_cells)
        iterator = book["覆盖工序"].iter_rows()
        headers = [cell.value for cell in next(iterator)]
        coverage_cells: Any = [dict(zip(headers, row)) for row in iterator]
        assert len(coverage_cells) == 3 * 800
        assert {row["比较侧"].value for row in coverage_cells} == {"所选"}
        assert [row["分类"].value for row in coverage_cells] == [category for category in categories for _ in range(800)]
        for category in categories:
            group = [row for row in coverage_cells if row["分类"].value == category]
            assert [tuple(row[header].value for header in ("工序永久编号", "批次永久编号", "批次编号", "工序号"))
                    for row in group] == coverage_rows[category]
            assert all(row["工序永久编号"].data_type == row["批次编号"].data_type == "s" and row["工序号"].data_type == "n"
                       for row in group)
        assert coverage_cells[-1]["工序永久编号"].value == coverage_rows["缺料未安排"][-1][0]
    finally:
        book.close()
    day_query = {key: value for key, value in query.items() if key not in ("sort", "order")}
    day_query["resource_ref"] = case.ref("machine", "M1")
    day_query.update(reference_candidate_ref=refs[1], selected_candidate_ref=refs[2])
    calls = []
    original_window = ResourceTaskIndex.window

    def record_window(index, resource, calendar, **kwargs):
        calls.append(resource["ref"])
        return original_window(index, resource, calendar, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(ResourceTaskIndex, "window", record_window)
        initial_days = resource_document(client, run_ref, "resource-days", **day_query)
    # 基准与所选是两个方案，各按自己的安排只量这一台设备一次。
    assert calls == [day_query["resource_ref"]] * 2
    day_token = initial_days["meta"]["snapshot_ref"]
    next_days = resource_document(client, run_ref, "resource-days", **dict(day_query, page=2, snapshot_ref=day_token))
    days = initial_days["data"]["items"] + next_days["data"]["items"]
    assert len(days) == 25 and [row["date"] for row in days] == sorted(row["date"] for row in days)
    wide_days = resource_document(client, run_ref, "resource-days", **dict(day_query, size=50, snapshot_ref=day_token))
    assert wide_days["data"]["items"] == days
    response = client.get(export_path, query_string=dict(day_query, snapshot_ref=day_token, section="resource-days", format="csv"))
    assert response.status_code == 200, response.get_json()
    exported_days = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
    assert int(response.headers["X-Workbench-Row-Count"]) == len(days)
    assert [row["日期"] for row in exported_days] == [row["date"] for row in days]
    # 比率乘百与两侧相减留下的二进制尾巴是绝对量，按十位小数取掉：四天的变化写 5、1.25、2.5、0.625 个百分点。
    by_date = {row["date"]: row for row in days}
    assert {day: (by_date[day]["before"]["occupied_hours"], by_date[day]["after"]["occupied_hours"]) for day in occupied_until} == {
        DAY: (4, 4.4), "2026-09-10": (7.8, 7.9), "2026-09-11": (4.4, 4.6), "2026-09-14": (4, 4.05)}
    expected_ratios = {DAY: ["50", "55", "5"], "2026-09-10": ["97.5", "98.75", "1.25"],
                       "2026-09-11": ["55", "57.5", "2.5"], "2026-09-14": ["50", "50.625", "0.625"]}
    exported_by_date = {row["日期"]: row for row in exported_days}
    assert {day: [exported_by_date[day][prefix + "占用比例（%）"] for prefix in ("基准", "所选", "变化")]
            for day in expected_ratios} == expected_ratios
    assert [row["时段起点（含）"] for row in exported_days] == [local_time_text(row["start"]) for row in days]
    assert [row["时段终点（不含）"] for row in exported_days] == [local_time_text(row["end"]) for row in days]
    assert {row["范围起点（含）"] for row in exported_days} == {local_time_text(initial_days["data"]["scope"]["range_start"])}
    assert {row["范围终点（不含）"] for row in exported_days} == {local_time_text(initial_days["data"]["scope"]["range_end"])}
    daily_workbook = client.get(export_path, query_string=dict(day_query, snapshot_ref=day_token, section="resource-days", format="xlsx"))
    assert daily_workbook.status_code == 200, daily_workbook.get_json()
    assert int(daily_workbook.headers["X-Workbench-Row-Count"]) == len(days)
    book = load_workbook(io.BytesIO(daily_workbook.data), read_only=True, data_only=False)
    try:
        assert book.sheetnames == ["资源逐日", "资源冲突", "覆盖工序", "指标计算方式", "比较范围"]
        assert len(list(book["覆盖工序"].iter_rows(values_only=True))) == 1
        conflicts = list(book["资源冲突"].iter_rows(values_only=True))
        assert len(conflicts) == 1 and "安排永久编号" in conflicts[0]
        iterator = book["资源逐日"].iter_rows()
        headers = [cell.value for cell in next(iterator)]
        day_cells = [dict(zip(headers, row)) for row in iterator]
        cells_by_date = {row["日期"].value: row for row in day_cells}
        for day, texts in expected_ratios.items():
            ratios = [cells_by_date[day][prefix + "占用比例（%）"] for prefix in ("基准", "所选", "变化")]
            assert [cell.value for cell in ratios] == [float(text) for text in texts], day
            assert all(cell.data_type == "n" for cell in ratios), day
        for header in ("基准冲突工序数", "所选冲突工序数"):
            assert all(row[header].data_type == "n" and type(row[header].value) is int and row[header].value == 0 for row in day_cells)
        # 「比较范围」附页筛选条件照页面写：所选资源写名称，关注线写页面下拉的“≥”加一位小数百分数（默认关注线 0.9）。
        scope = {row[0]: row[1] if len(row) > 1 else None for row in book["比较范围"].iter_rows(values_only=True)}
        assert initial_days["data"]["filters"]["pressure_threshold"] == 0.9
        assert scope["筛选条件"] == "资源类型：设备 · 资源：" + initial_days["data"]["resource"]["label"] + " · 时间粒度：天 · 关注线：≥90.0%"
    finally:
        book.close()
    actual_days, _snapshot = read_decision_export(case.conn, run_ref, "resource-days", **FIRST_READ, **day_query)
    assert all("drill" not in row and all("drill" not in item for side in ("before", "after") for item in row[side]["tasks"] + row[side]["conflicts"])
               for row in actual_days["export_resource_days"]["items"])
    combined_days = client.get(export_path, query_string=dict(day_query, snapshot_ref=day_token, section="all",
                                                             filter_section="resource-days", format="xlsx"))
    assert combined_days.status_code == 200, combined_days.get_json()
    book = load_workbook(io.BytesIO(combined_days.data), read_only=True, data_only=True)
    try:
        assert book.sheetnames == ["方案总览", "批次影响", "工序变化", "资源影响", "资源逐日", "资源冲突", "覆盖工序", "准备需求", "工种切换",
                                  "推荐说明", "工序安排", "剩余需求", "共同计算", "目标预算", "进步事件", "搜索动作", "搜索阶段",
                                  "评价范围", "范围成员", "真实桥接", "指标计算方式", "比较范围"]
        assert len(list(book["资源影响"].iter_rows(values_only=True))) - 1 == 1
        iterator = book["资源逐日"].iter_rows(values_only=True)
        headers = next(iterator)
        exported_days: Any = [dict(zip(headers, row)) for row in iterator]
        assert [row["日期"] for row in exported_days] == [row["date"] for row in days]
        assert {row["资源永久编号"] for row in exported_days} == {day_query["resource_ref"]}
        assert exported_days[0]["所选占用比例（%）"] == 55
    finally:
        book.close()


def test_overview_file_writes_zero_when_two_machines_trade_an_operation_at_equal_total_occupancy(candidate_case, monkeypatch):
    """两台设备各一个 8 小时班，把 0.1 小时的工序从第二台挪到第一台：占用 (1.7, 4.4) → (1.8, 4.3)，总占用仍是 6.1 小时。
    组汇总按各资源的整数微秒合计，两侧占用比例相同：差值为 0、方向持平，总览文件写 0，推荐说明写“与当前基准相同”。
    推荐方案（第一个候选）与所选方案是同一份挪动后的安排。"""
    case = candidate_case
    add_pair(case)
    for code in ("B2", "B3"):
        case.batch(code)
    long_job = case.operation("B2", machine_id="M2", operator_id="O2")
    moved = case.operation("B3", machine_id="M2", operator_id="O2")
    case.conn.commit()

    def arrangement(times):
        def edit(row):
            machine, operator, start, end = times[row["op_id"]]
            row.update(machine_id=machine, operator_id=operator, start_time=DAY + "T" + start, end_time=DAY + "T" + end)
        return edit

    first = ("M1", "O1", "08:00:00", "09:42:00")
    second = ("M2", "O2", "08:00:00", "12:18:00")
    after_move = arrangement({case.op_id: first, long_job: second, moved: ("M1", "O1", "09:42:00", "09:48:00")})
    run_ref, refs = representative_archive(case, monkeypatch, case.settings("B1", "B2", "B3"), count=3, edits={
        0: after_move,
        1: arrangement({case.op_id: first, long_job: second, moved: ("M2", "O2", "12:18:00", "12:24:00")}),
        2: after_move})
    client, _ = api(case)
    query = {**WINDOW, "reference_candidate_ref": refs[1], "selected_candidate_ref": refs[2]}
    document = decision(client, run_ref, **query)
    (candidate,) = [row for row in document["data"]["candidates"] if row["candidate_ref"] == refs[2]]
    (reference,) = [row for row in document["data"]["candidates"] if row["candidate_ref"] == refs[1]]
    comparison = document["data"]["recommendation"]["current_comparison"]
    assert comparison["candidate_ref"] == refs[0]
    texts = {entry["metric_key"]: entry["text"] for entry in comparison["all_differences"]}
    for key, label in (("machine_utilization_ratio", "设备占用比例"), ("operator_utilization_ratio", "人员占用比例")):
        delta = candidate["deltas"][key]
        assert (delta["state"], delta["direction"], delta["value"]) == ("comparable", "equal", 0), (key, delta)
        # 已知小计（同范围配对）用同一个整数合计：两侧都是 6.1 / 16。
        assert candidate["metrics"][key]["known_subtotal"] == reference["metrics"][key]["known_subtotal"] == 0.38125
        assert texts[key] == label + "与当前基准相同。"
    response = client.get(BASE + "/runs/" + run_ref + "/decision/export",
                          query_string=dict(query, snapshot_ref=document["meta"]["snapshot_ref"], section="overview", format="csv"))
    assert response.status_code == 200, response.get_json()
    rows = {row["指标"]: row for row in csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))) if row["候选编号"] == refs[2]}
    assert [[rows[label][header] for header in ("数值", "基准数值", "差值（候选减基准）")] for label in ("设备占用比例", "人员占用比例")] == [
        ["38.125", "38.125", "0"]] * 2


def test_resource_workspace_shares_source_restores_view_and_keeps_resource_failures(candidate_case, monkeypatch):
    from core.services.workbench.run import decision_resource_workspace as workspace
    from core.services.workbench.run import decision_session as source_module
    from tests.workbench.test_run_decision_api import decision_summary
    from web.routes.workbench.read_context import bind_read_snapshot

    case = candidate_case
    add_pair(case)
    case.conn.commit()
    run_ref, refs = compute(case)
    client, statements = api(case)
    path = BASE + "/runs/" + run_ref + "/decision/resource-workspace"
    query = {**WINDOW, "selected_candidate_ref": refs[-1], "reference_candidate_ref": refs[0]}
    constructed, summary_sources, resource_sources = [], [], []
    original_source, original_summary, original_resource = source_module.DecisionSource, workspace.decision_summary, workspace.resource_details

    def source_once(*args, **kwargs):
        source = original_source(*args, **kwargs)
        constructed.append(source)
        return source

    def summary_from(source):
        summary_sources.append(source)
        return original_summary(source)

    def resources_from(source, *args, **kwargs):
        resource_sources.append(source)
        return original_resource(source, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(source_module, "DecisionSource", source_once)
        scoped.setattr(workspace, "decision_summary", summary_from)
        scoped.setattr(workspace, "resource_details", resources_from)
        combined = client.get(path, query_string=query)
    assert combined.status_code == 200 and combined.headers["Cache-Control"] == "no-store"
    result = combined.get_json()
    assert constructed == summary_sources == resource_sources and len(constructed) == 1
    assert set(result) == {"ok", "schema_version", "data", "meta", "warnings"}
    resource = result["data"]["resource_result"]
    assert result["ok"] is resource["ok"] is True
    assert result["meta"]["as_of"] == resource["meta"]["as_of"]
    assert result["meta"]["snapshot_ref"] != resource["meta"]["snapshot_ref"]
    assert "snapshot_ref" not in result["data"]["resource_query"]
    independent_summary = decision_summary(client, run_ref, **query)
    independent_resources = resource_document(client, run_ref, **query, heatmap_size=7)
    assert summary_part(result["data"]) == independent_summary["data"]
    assert resource["data"] == independent_resources["data"]
    assert resource["schema_version"] == independent_resources["schema_version"]
    assert resource["warnings"] == independent_resources["warnings"]
    threshold = client.get(path, query_string={**query, "pressure_threshold": 0.5}).get_json()
    assert summary_part(threshold["data"]) == independent_summary["data"]
    assert threshold["data"]["resource_result"]["data"] == resource_document(
        client, run_ref, **query, pressure_threshold=0.5, heatmap_size=7)["data"]

    no_selected = client.get(path, query_string={**WINDOW, "reference_candidate_ref": refs[0]}).get_json()
    initial_summary = decision_summary(client, run_ref, **WINDOW, reference_candidate_ref=refs[0])["data"]
    assert summary_part(no_selected["data"]) == initial_summary
    assert no_selected["data"]["resource_result"]["data"]["candidate"]["candidate_ref"] == initial_summary["scope"]["selected_candidate_ref"]
    token = resource["meta"]["snapshot_ref"]
    paging = client.get(path, query_string={**query, "resource_snapshot_ref": token, "page": 2}).get_json()
    assert paging["ok"] and paging["data"]["resource_result"]["ok"]
    assert paging["data"]["resource_query"]["snapshot_ref"] == token
    assert paging["data"]["resource_result"]["meta"]["snapshot_ref"] == token
    assert paging["data"]["resource_result"]["data"]["page"]["number"] == 2
    assert paging["meta"]["as_of"] == paging["data"]["resource_result"]["meta"]["as_of"]
    store = CandidateStore(case.conn)
    with store.snapshot():
        source = original_source(store, run_ref, admitted_query=admit_decision_query(**query))
        state, scope = source.state(), {"kind": "run-decision", **source.scope}
    old_summary = bind_read_snapshot(scope, state, as_of=DAY + "T08:01:00")
    old_resource = bind_read_snapshot({**scope, "filters": resource["data"]["filters"]}, state, as_of=DAY + "T08:02:00")
    only_summary = client.get(path, query_string={**query, "snapshot_ref": old_summary["snapshot_ref"]}).get_json()
    assert only_summary["ok"] and only_summary["data"]["resource_result"]["ok"]
    assert only_summary["meta"]["as_of"] == only_summary["data"]["resource_result"]["meta"]["as_of"] == old_summary["as_of"]
    both_old = client.get(path, query_string={**query, "snapshot_ref": old_summary["snapshot_ref"],
                                             "resource_snapshot_ref": old_resource["snapshot_ref"]}).get_json()
    assert both_old["ok"] and both_old["data"]["resource_result"]["ok"]
    assert both_old["meta"]["snapshot_ref"] == old_summary["snapshot_ref"]
    assert both_old["data"]["resource_result"]["meta"]["snapshot_ref"] == old_resource["snapshot_ref"]
    assert both_old["meta"]["as_of"] == old_summary["as_of"]
    assert both_old["data"]["resource_result"]["meta"]["as_of"] == old_resource["as_of"]
    export = client.get(BASE + "/runs/" + run_ref + "/decision/export",
        query_string={**query, "snapshot_ref": token, "section": "resources", "format": "csv"})
    assert export.status_code == 200, export.get_json()
    assert export.headers["X-Workbench-Snapshot-Ref"] == token
    exported_resources = list(csv.DictReader(io.StringIO(export.data.decode("utf-8-sig"))))
    assert {row["资源永久编号"] for row in exported_resources} == set(resource["data"]["scope"]["resource_refs"]["machine"])

    invalid_ref = "e" * 48
    restored = client.get(path, query_string={**query, "resource_ref": invalid_ref, "resource_snapshot_ref": "expired-view", "page": 9})
    assert restored.status_code == 200
    restored = restored.get_json()
    assert restored["data"]["resource_result"]["ok"]
    assert "resource_ref" not in restored["data"]["resource_query"] and "snapshot_ref" not in restored["data"]["resource_query"]
    assert restored["data"]["resource_query"]["page"] == 1
    assert client.get(BASE + "/runs/" + run_ref + "/decision/resources", query_string={**query, "resource_ref": invalid_ref}).status_code == 404
    display = {"grain": "hour", "display_start": DAY + "T07:00:00", "display_end": DAY + "T17:00:00",
               "resource_snapshot_ref": "expired-view", "heatmap_page": 9}
    restored = client.get(path, query_string={**query, **display}).get_json()
    assert restored["data"]["resource_result"]["ok"] and restored["data"]["resource_query"]["grain"] == "hour"
    assert not {"display_start", "display_end", "snapshot_ref"}.intersection(restored["data"]["resource_query"])
    assert restored["data"]["resource_query"]["heatmap_page"] == 1
    ordinary_display = {key: value for key, value in display.items() if key != "resource_snapshot_ref"}
    assert client.get(BASE + "/runs/" + run_ref + "/decision/resources", query_string={**query, **ordinary_display}).status_code == 422
    for invalid in ({"pressure_threshold": 0}, {"resource_ref": "malformed"}, {"page": "01"},
                    {"heatmap_size": 15}, {"display_start": DAY + "T09:00:00"},
                    {"grain": "hour", "display_start": "invalid-time", "display_end": "invalid-time"}, {"unknown": "field"}):
        rejected = client.get(path, query_string={**query, **invalid})
        ordinary = client.get(BASE + "/runs/" + run_ref + "/decision/resources", query_string={**query, **invalid})
        assert rejected.status_code == ordinary.status_code
        assert rejected.get_json()["error"]["code"] == ordinary.get_json()["error"]["code"] == "invalid_input"
        assert rejected.get_json()["error"]["message"] == ordinary.get_json()["error"]["message"]
    duplicate = client.get(path, query_string=list(query.items()) + [("grain", "day"), ("grain", "week")])
    assert duplicate.status_code == 422
    stale = client.get(path, query_string={**query, "resource_snapshot_ref": "expired-view"}).get_json()
    assert stale["ok"] and summary_part(stale["data"]) == summary_part(result["data"])
    assert not stale["data"]["resource_result"]["ok"]
    assert stale["data"]["resource_result"]["status"] == 409 and stale["data"]["resource_result"]["error"]["code"] == "snapshot_stale"
    stale_summary = client.get(path, query_string={**query, "snapshot_ref": "expired-summary"})
    assert stale_summary.status_code == 409 and not stale_summary.get_json()["ok"]
    pending = case.accept(key="resource-workspace-pending")
    no_result = client.get(BASE + "/runs/" + pending["run_ref"] + "/decision/resource-workspace").get_json()
    assert no_result["ok"] and no_result["data"]["candidates"] == [] and no_result["data"]["resource_result"] is None
    assert no_result["data"]["resource_query"]["page"] == 1
    # All client connections were query_only; writes above belong to the test's
    # explicit saved arrangement and pending-run setup, never to these readers.
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")) for sql in statements)

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.run import decision_resource_workspace
    from web.read_cache import get_read_cache

    get_read_cache(case.app).clear()
    with monkeypatch.context() as err_patch:
        err_patch.setattr(
            decision_resource_workspace,
            "resource_details",
            lambda *_, **__: (_ for _ in ()).throw(
                WorkbenchCommandRejected("candidate_binding_invalid", "模拟候选资源损坏", 500)
            ),
        )
        broken = client.get(path, query_string=query).get_json()
    assert broken["ok"] and not broken["data"]["resource_result"]["ok"]
    assert broken["data"]["resource_result"]["status"] == 500
    err_payload = broken["data"]["resource_result"]["error"]
    assert err_payload["code"] == "candidate_binding_invalid"
    assert isinstance(err_payload.get("request_ref"), str) and len(err_payload["request_ref"]) == 32


def test_attention_line_reuses_one_request_resource_index_and_measurements(candidate_case, monkeypatch):
    from collections import Counter

    case = candidate_case
    run_ref, refs = compute_two_objectives(case)
    client, _statements = api(case)
    path = BASE + "/runs/" + run_ref + "/decision/resource-workspace"
    window = {"range_start": "2026-09-08T00:00:00", "range_end": "2026-09-15T00:00:00"}
    basis = client.get(path, query_string=window).get_json()["data"]["selection_basis"]["selected_candidate_ref"]
    selected = next(ref for ref in refs if ref != basis)
    query = {**window, "selected_candidate_ref": selected, "reference_candidate_ref": refs[0]}

    def counted(read):
        built = []
        with monkeypatch.context() as scoped:
            for owner, name in ((ResourceTaskIndex, "index"), (resource_projection._ResourceMeasurement, "measurement")):
                scoped.setattr(owner, "__init__", lambda *args, _init=owner.__init__, _name=name, **kwargs:
                               built.append(_name) or _init(*args, **kwargs))
            value = read()
        return value, Counter(built)

    default, default_built = counted(lambda: client.get(path, query_string=query).get_json())
    lowered, lowered_built = counted(lambda: client.get(path, query_string={**query, "pressure_threshold": 0.8}).get_json())
    assert default_built["index"] > 0 and lowered_built == default_built
    assert summary_part(lowered["data"]) == summary_part(default["data"])
    assert lowered["data"]["resource_result"]["data"]["filters"]["pressure_threshold"] == 0.8
    assert lowered["data"]["resource_result"]["data"] == resource_document(
        client, run_ref, **query, pressure_threshold=0.8, heatmap_size=7)["data"]
    export = {**query, "filter_section": "resources", "resource_kind": "machine"}
    default_export, default_export_built = counted(lambda: read_decision_export(
        case.conn, run_ref, "all", **FIRST_READ, **export))
    lowered_export, lowered_export_built = counted(lambda: read_decision_export(
        case.conn, run_ref, "all", **FIRST_READ, **export, pressure_threshold=0.8))
    assert default_export_built["index"] > 0 and lowered_export_built == default_export_built
    assert lowered_export[0]["export_resources"][0]["filters"]["pressure_threshold"] == 0.8
    assert lowered_export[0]["candidates"] == default_export[0]["candidates"]


def test_default_resource_cohorts_stay_compact_and_keep_candidate_first_labels(candidate_case):
    import json

    case = candidate_case
    case.conn.execute("UPDATE Machines SET name='正式旧车床' WHERE machine_id='M1'")
    case.conn.execute("UPDATE Operators SET name='正式旧操作工' WHERE operator_id='O1'")
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','基线旧M2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','基线旧O2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.execute("UPDATE BatchOperations SET machine_id='M1', operator_id='O1' WHERE id=?", (case.op_id,))
    case.conn.commit()
    _, old_refs = compute(case, case.settings("B1", "B2"))
    adopter = service(case.conn)
    preview = adopter.preview(old_refs[0])
    assert preview["validation"]["can_adopt"] is True, preview
    adopted = adopter.adopt(old_refs[0], preview["write_context"]["write_token"], "side-res-cand-priority-adopt", INTENT)
    assert adopted["ok"] is True

    case.conn.execute("UPDATE Machines SET name='未用改名车床' WHERE machine_id='M1'")
    case.conn.execute("UPDATE Operators SET name='未用改名操作工' WHERE operator_id='O1'")
    case.conn.execute("DELETE FROM MachineOpTypes WHERE machine_id='M1'")
    case.conn.execute("UPDATE Machines SET name='候选新M2' WHERE machine_id='M2'")
    case.conn.execute("UPDATE Operators SET name='候选新O2' WHERE operator_id='O2'")
    case.conn.execute("UPDATE BatchOperations SET machine_id='M2', operator_id='O2' WHERE id=?", (case.op_id,))
    case.conn.commit()
    accepted = case.accept(key="side-res-second-run", settings=case.settings("B1", "B2"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, selected_ref = result["run_ref"], result["candidates"][0]["candidate_ref"]

    summary_raw, = case.conn.execute(
        "SELECT summary_json FROM WorkbenchRunCandidateReadModels WHERE candidate_ref=?",
        (selected_ref,),
    ).fetchone()
    official_raw, = case.conn.execute(
        "SELECT official_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?",
        (run_ref,),
    ).fetchone()
    summary_doc = json.loads(summary_raw)
    official_doc = json.loads(official_raw)
    for doc in (summary_doc, official_doc):
        assert "default_resource_cohorts" in doc
        assert not {"default_resources", "window_rows", "day_periods", "day_filter_summaries"}.intersection(doc)
        # 每个统计口径的资源成员只存身份与名称；资源目录只在受理上下文存一份。
        assert all(set(row) == {"kind", "ref", "label"}
                   for view in doc["resource_views"].values() for row in view["resources"])
    assert "resources" not in official_doc

    client, _ = api(case)
    overview_off = decision(client, run_ref, comparison_mode="admission_official", selected_candidate_ref=selected_ref)["data"]

    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")
    m2_ref, o2_ref = case.ref("machine", "M2"), case.ref("operator", "O2")
    off_cohort = {r["ref"]: r["label"] for r in overview_off["resource_cohort"]["resources"]}
    assert off_cohort == {
        m1_ref: "正式旧车床",
        o1_ref: "正式旧操作工",
        m2_ref: "候选新M2",
        o2_ref: "候选新O2",
    }

    res_off_default = resource_document(
        client, run_ref, comparison_mode="admission_official", selected_candidate_ref=selected_ref, resource_kind="machine",
    )["data"]
    res_off_window = resource_document(
        client, run_ref, **WINDOW, comparison_mode="admission_official", selected_candidate_ref=selected_ref, resource_kind="machine",
    )["data"]
    for data in (res_off_default, res_off_window):
        for ref, expected_label in ((m1_ref, "正式旧车床"), (m2_ref, "候选新M2")):
            item = next(r for r in data["items"] if r["resource_ref"] == ref)
            assert item["label"] == item["before"]["label"] == item["after"]["label"] == expected_label
            cell = next(r for r in data["heatmap"]["items"] if r["resource_ref"] == ref)["cells"][0]
            assert cell["before"]["label"] == cell["after"]["label"] == expected_label

    overview_cand = decision(
        client, run_ref, comparison_mode="candidates", selected_candidate_ref=selected_ref, reference_candidate_ref=selected_ref,
    )["data"]
    cand_cohort = {r["ref"]: r["label"] for r in overview_cand["resource_cohort"]["resources"]}
    assert cand_cohort == {m2_ref: "候选新M2", o2_ref: "候选新O2"}
    res_cand_default = resource_document(
        client, run_ref, comparison_mode="candidates", selected_candidate_ref=selected_ref,
        reference_candidate_ref=selected_ref, resource_kind="machine",
    )["data"]
    cand_item = next(r for r in res_cand_default["items"] if r["resource_ref"] == m2_ref)
    assert cand_item["label"] == cand_item["before"]["label"] == cand_item["after"]["label"] == "候选新M2"
    cand_cell = next(r for r in res_cand_default["heatmap"]["items"] if r["resource_ref"] == m2_ref)["cells"][0]
    assert cand_cell["before"]["label"] == cand_cell["after"]["label"] == "候选新M2"


def test_closed_out_coselected_batch_has_no_unplanned_operations_on_reference_or_candidate(candidate_case):
    """v1 含 B1/B2 且 B1 在次日排产起点前结案时，同选 B1+B2 的正式参考与候选两侧未安排工序均为空。"""
    case = candidate_case
    case.batch("B2")
    op_b = case.operation("B2", machine_id="M1", operator_id="O1")
    case.conn.execute("UPDATE BatchOperations SET machine_id='M1', operator_id='O1' WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, old_refs = compute(case, case.settings("B1", "B2", start_date="2026-09-09"))
    adopter = service(case.conn)
    preview = adopter.preview(old_refs[0])
    assert preview["validation"]["can_adopt"] is True, preview
    v1 = adopter.adopt(old_refs[0], preview["write_context"]["write_token"], "closed-out-ref-v1", INTENT)["data"]["official_plan"]

    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T08:45:00", effective_processing_hours=0.75),
    )

    accepted = case.accept(
        key="closed-out-coselected-run",
        settings=case.settings("B1", "B2", start_date="2026-09-10", completed_policy="preserve_actuals"),
    )
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, selected_ref = result["run_ref"], result["candidates"][0]["candidate_ref"]

    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(
                comparison_mode="admission_official",
                selected_candidate_ref=selected_ref,
            ),
        )
        ref_cov_refs = source.resources.coverage_operation_refs("reference")
        cand_cov_refs = source.resources.coverage_operation_refs(selected_ref)
        assert ref_cov_refs["unplanned_operation_refs"] == []
        assert ref_cov_refs["missing_formal_operation_refs"] == []
        assert cand_cov_refs["unplanned_operation_refs"] == []
        assert cand_cov_refs["missing_formal_operation_refs"] == []
        assert source.resources.coverage("reference")["unplanned_operation_count"] == 0
        assert source.resources.coverage(selected_ref)["unplanned_operation_count"] == 0
        cand_src = read_candidate_source(store, selected_ref)
        assert {row["op_id"] for row in cand_src.raw_tasks} == {op_b}
        assert cand_src.unplanned == []

    client, _ = api(case)
    overview = decision(
        client, run_ref, comparison_mode="admission_official", selected_candidate_ref=selected_ref
    )["data"]
    selected_card = next(c for c in overview["candidates"] if c["candidate_ref"] == selected_ref)
    assert selected_card["completeness"] == "complete"
    assert selected_card["status"] == "completed"
    assert selected_card["metrics"]["expected_operation_count"]["value"] == 1
    assert selected_card["metrics"]["scheduled_operation_count"]["value"] == 1
    assert selected_card["metrics"]["unplanned_operation_count"]["value"] == 0
    assert overview["baseline"]["metrics"]["expected_operation_count"]["value"] == 1
    assert overview["baseline"]["metrics"]["scheduled_operation_count"]["value"] == 1
    scheduled_delta = selected_card["deltas"]["scheduled_operation_count"]
    assert scheduled_delta["value"] == 0
    assert scheduled_delta["state"] == "comparable"
    assert scheduled_delta["direction"] == "equal"

    ws = client.get(BASE + "/candidates/" + selected_ref + "/workspace")
    assert ws.status_code == 200, ws.get_json()
    ws_data = ws.get_json()["data"]
    assert ws_data["candidate"]["completeness"] == "complete"
    assert ws_data["unplanned_operations"] == []
    assert ws_data["delivery_risks"]["summary"]["incomplete_batch_count"] == 0


def test_multisegment_and_parallel_actuals_preserve_resource_occupancy_and_drill_bounds(candidate_case):
    """多段实绩（M1/O1 08-09 + M2/O2 10-11）与同操作工 O1 并行单段实绩（M2/O1 08-09）：
    1. 候选工作台任务 DTO 输出 occupied_machine_refs / occupied_operator_refs（契约 C）；
    2. 决策默认窗、自定义窗、正式参考与候选对比均按真实报工段计 M1/M2/O1/O2 且不把合法历史并行计为排程冲突；
    3. 资源明细与冲突钻取保留 48 位永久 row_ref，且冲突钻取只框命中分段，不拉入同日无关后段。
    """
    from core.models.workbench_run_baseline import RunCandidateBaselineScope
    from core.models.workbench_run_candidate import RunCandidateReadScope
    from core.services.workbench.run.candidate_baseline import WorkbenchRunCandidateBaselineQueryService
    from core.services.workbench.run.candidate_comparison import (
        analysis_source,
        comparison_rows,
        read_candidate_comparison,
    )

    case = candidate_case
    add_pair(case, "M2", "O2")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    op_b1_2 = case.operation("B1", seq=2, unit_hours=1.0, machine_id="M1", operator_id="O1")
    case.batch("B2", quantity=2, due_date="2026-09-20")
    op_b2_1 = case.operation("B2", seq=1, unit_hours=0.5, machine_id="M2", operator_id="O1")
    case.operation("B2", seq=2, unit_hours=1.0, machine_id="M2", operator_id="O2")
    case.conn.commit()

    adopter = service(case.conn)
    _, v1_refs = compute(case, case.settings("B1", "B2", start_date=DAY))
    v1_preview = adopter.preview(v1_refs[0])
    assert v1_preview["validation"]["can_adopt"] is True, v1_preview
    v1 = adopter.adopt(v1_refs[0], v1_preview["write_context"]["write_token"], "multi-seg-adopt-v1", INTENT)["data"]["official_plan"]

    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1_ref, o2_ref = case.ref("operator", "O1"), case.ref("operator", "O2")

    # B1.op1（quantity=3）分两段完工：段1 M1/O1 08-09，段2 M2/O2 09-10（总跨度 08-10，物理包络 2h，但实占 M1=1h, M2=1h）。
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(
            1,
            actual_start=DAY + "T08:00:00",
            actual_end=DAY + "T09:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=m1_ref,
            actual_operator_ref=o1_ref,
        ),
    )
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(
            2,
            actual_start=DAY + "T09:00:00",
            actual_end=DAY + "T10:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=m2_ref,
            actual_operator_ref=o2_ref,
        ),
    )
    # B2.op1（quantity=2）由同一操作工 O1 在 M2 上与 B1.op1 段1 并行完工（08-09）——合法历史并行，非排程冲突。
    case.command(
        "create",
        case.task(v1["version"], op_b2_1),
        case.values(
            2,
            actual_start=DAY + "T08:00:00",
            actual_end=DAY + "T09:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=m2_ref,
            actual_operator_ref=o1_ref,
        ),
    )

    accepted = case.accept(
        key="multi-seg-run-0002",
        settings=case.settings("B1", "B2", start_date=DAY, completed_policy="preserve_actuals"),
    )
    run_result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run_result["state"] == "complete", run_result
    run_ref = run_result["run_ref"]
    cand_ref = run_result["candidates"][0]["candidate_ref"]

    client, _ = api(case)
    # 1. 契约 C：候选工作台任务 DTO 携带 occupied_machine_refs / occupied_operator_refs / occupied_segments。
    ws = client.get(BASE + "/candidates/" + cand_ref + "/workspace")
    assert ws.status_code == 200, ws.get_json()
    ws_tasks = {row["operation_ref"]: row for row in ws.get_json()["data"]["tasks"]}
    b1_op1_ref = operation_ref(case, case.op_id)
    b1_op2_ref = operation_ref(case, op_b1_2)
    m1_label = case.conn.execute("SELECT name FROM Machines WHERE machine_id='M1'").fetchone()[0]
    m2_label = case.conn.execute("SELECT name FROM Machines WHERE machine_id='M2'").fetchone()[0]
    o1_label = case.conn.execute("SELECT name FROM Operators WHERE operator_id='O1'").fetchone()[0]
    o2_label = case.conn.execute("SELECT name FROM Operators WHERE operator_id='O2'").fetchone()[0]
    expected_multi_segments = [
        {
            "start": DAY + "T08:00:00",
            "end": DAY + "T09:00:00",
            "role": "actual",
            "machine": {"ref": m1_ref, "label": m1_label},
            "operator": {"ref": o1_ref, "label": o1_label},
        },
        {
            "start": DAY + "T09:00:00",
            "end": DAY + "T10:00:00",
            "role": "actual",
            "machine": {"ref": m2_ref, "label": m2_label},
            "operator": {"ref": o2_ref, "label": o2_label},
        },
    ]
    assert ws_tasks[b1_op1_ref]["occupied_machine_refs"] == [m1_ref, m2_ref]
    assert ws_tasks[b1_op1_ref]["occupied_operator_refs"] == [o1_ref, o2_ref]
    assert ws_tasks[b1_op1_ref]["occupied_segments"] == expected_multi_segments
    assert ws_tasks[b1_op2_ref]["occupied_machine_refs"] == [m1_ref]
    assert ws_tasks[b1_op2_ref]["occupied_operator_refs"] == [o1_ref]
    assert ws_tasks[b1_op2_ref]["occupied_segments"] == []

    # 1b. run2 受理时的 v1 正式基线行仍是 basis_kind='planned'（虽然 facts.execution 已有两段实绩）：
    # AdmissionBaseline.segment 严禁误展开 planned 行，对照叠层与正式参考工作台均保持单段计划占用且 occupied_segments=[]；
    # 同时原安排 M1/O1 对候选两段 M1/O1 + M2/O2 必判 machine_changed / operator_changed 为 True。
    baseline_svc = WorkbenchRunCandidateBaselineQueryService(case.conn)
    base2_data, _ = baseline_svc.baseline(
        RunCandidateBaselineScope(cand_ref), bind_snapshot=lambda scope, state: state, continuation=False
    )
    base2_rows = {row["operation_ref"]: row for row in base2_data["comparisons"]}
    base2_by_op = {ref: row["baseline_segment"] for ref, row in base2_rows.items()}
    assert base2_by_op[b1_op1_ref]["occupied_machine_refs"] == [m1_ref]
    assert base2_by_op[b1_op1_ref]["occupied_operator_refs"] == [o1_ref]
    assert base2_by_op[b1_op1_ref]["occupied_segments"] == []
    assert base2_rows[b1_op1_ref]["candidate"]["occupied_segments"] == expected_multi_segments
    assert base2_rows[b1_op1_ref]["delta"]["machine_changed"] is True
    assert base2_rows[b1_op1_ref]["delta"]["operator_changed"] is True
    ref2_ws = client.get(
        BASE + "/runs/" + run_ref + "/decision/reference-workspace",
        query_string={"selected_candidate_ref": cand_ref, "comparison_mode": "admission_official"},
    )
    assert ref2_ws.status_code == 200, ref2_ws.get_json()
    ref2_tasks = {row["operation_ref"]: row for row in ref2_ws.get_json()["data"]["tasks"]}
    assert ref2_tasks[b1_op1_ref]["occupied_machine_refs"] == [m1_ref]
    assert ref2_tasks[b1_op1_ref]["occupied_segments"] == []

    # 2. 决策默认窗与自定义窗：M2/O2 进入资源集合，M1 不被 08-11 包络虚增，O1 历史并行不记冲突。
    for extra_query in ({}, {"range_start": DAY + "T08:00:00", "range_end": DAY + "T16:00:00"}):
        query = {"selected_candidate_ref": cand_ref, "reference_candidate_ref": cand_ref, **extra_query}
        machines = resource_document(client, run_ref, **dict(query, resource_kind="machine"))
        operators = resource_document(client, run_ref, **dict(query, resource_kind="operator"))
        assert {row["resource_ref"] for row in machines["data"]["items"]} == {m1_ref, m2_ref}
        assert {row["resource_ref"] for row in operators["data"]["items"]} == {o1_ref, o2_ref}
        m1_after = row_by_ref(machines, m1_ref)["after"]
        m2_after = row_by_ref(machines, m2_ref)["after"]
        o1_after = row_by_ref(operators, o1_ref)["after"]
        o2_after = row_by_ref(operators, o2_ref)["after"]
        # M1: B1.op1 seg1 (1h) + B1.op2 (planned, 3h) = 4h；若误用包络 08-11 则会变 6h。
        assert m1_after["occupied_hours"] == pytest.approx(4.0)
        assert m1_after["overlap_hours"] == 0.0 and m1_after["conflict"] is False
        # M2: B2.op1 (1h) + B1.op1 seg2 (1h) + B2.op2 (planned, 2h) = 4h。
        assert m2_after["occupied_hours"] == pytest.approx(4.0)
        assert m2_after["overlap_hours"] == 0.0 and m2_after["conflict"] is False
        # O1: B1.op1 seg1 (08-09) 与 B2.op1 (08-09) 合法并行 -> 班内已占 1h+3h=4h，工序累加 5h，排程冲突 0h。
        assert o1_after["occupied_hours"] == pytest.approx(4.0)
        assert o1_after["summed_load_hours"] == pytest.approx(5.0)
        assert o1_after["overlap_hours"] == 0.0 and o1_after["conflict"] is False
        # O2: B1.op1 seg2 (1h) + B2.op2 (2h) = 3h。
        assert o2_after["occupied_hours"] == pytest.approx(3.0)
        assert o2_after["overlap_hours"] == 0.0 and o2_after["conflict"] is False

    # 3. 候选对比（read_candidate_comparison）与全量分析（/candidates/<ref>/analysis）
    # 一致采用分段实占与无假冲突，并检出多段换设备/人员变动进入 machine_changes 与 changed_operation_refs。
    cmp_data, _ = read_candidate_comparison(
        case.conn,
        RunCandidateReadScope(cand_ref, DAY + "T08:00:00", DAY + "T16:00:00"), **FIRST_READ,
    )
    assert cmp_data["resource_common"]["after"]["operator"]["overlap_hours"] == 0.0
    assert cmp_data["resource_common"]["after"]["machine"]["occupied_hours"] == pytest.approx(8.0)
    assert b1_op1_ref in cmp_data["machine_changes"]["operation_refs"]
    analysis_resp = client.get(BASE + "/candidates/" + cand_ref + "/analysis")
    assert analysis_resp.status_code == 200, analysis_resp.get_json()
    assert b1_op1_ref in analysis_resp.get_json()["data"]["operations"]["changed_operation_refs"]
    cmp_store = CandidateStore(case.conn)
    with cmp_store.snapshot():
        cmp_rows = {row["operation_ref"]: row for row in comparison_rows(analysis_source(cmp_store, cmp_store.candidate_run(cand_ref), cand_ref))}
        assert cmp_rows[b1_op1_ref]["delta"]["machine_changed"] is True
        assert cmp_rows[b1_op1_ref]["delta"]["operator_changed"] is True

    # 4. 采用 v2 后再起一轮，正式参考侧（execution_seed）复用受理已存 actual_occupancies 产出同口径；
    # 同时新建合法独立批次 B3（缺料在 stage 策略下暂缓），合法验证正式参考工作台的 execution_seed 多段、planned 空段与 unplanned 空数组。
    v2_preview = adopter.preview(cand_ref)
    assert v2_preview["validation"]["can_adopt"] is True, v2_preview
    adopter.adopt(cand_ref, v2_preview["write_context"]["write_token"], "multi-seg-adopt-v2", INTENT)
    case.batch("B3", quantity=2, due_date="2026-09-20")
    op_b3_1 = case.operation("B3", seq=1, unit_hours=0.5, machine_id="M1", operator_id="O1")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT-B3-STAGE','B3缺料件','件')")
    req_id = case.conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
        "reviewed_batch_quantity,quantity_review_required) VALUES ('B3','MAT-B3-STAGE',2,0,'no',2,0)"
    ).lastrowid
    case.conn.execute(
        "INSERT INTO BatchMaterialStages(requirement_id,operation_id) VALUES (?,?)",
        (req_id, op_b3_1),
    )
    case.conn.commit()
    run3_accepted = case.accept(
        key="multi-seg-run-0003",
        settings=case.settings(
            "B1",
            "B2",
            "B3",
            start_date=DAY,
            completed_policy="preserve_actuals",
            material_strategy="stage",
            ready_check=True,
        ),
    )
    run3 = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(run3_accepted["run_ref"], admit_claim=nullcontext(True))
    assert run3["state"] == "partial", run3
    run3_ref = run3["run_ref"]
    run3_cand = run3["candidates"][0]["candidate_ref"]
    for extra_query in ({}, {"range_start": DAY + "T08:00:00", "range_end": DAY + "T16:00:00"}):
        q = {"comparison_mode": "admission_official", "selected_candidate_ref": run3_cand, **extra_query}
        ops_doc = resource_document(client, run3_ref, **dict(q, resource_kind="operator"))
        o1_before = row_by_ref(ops_doc, o1_ref)["before"]
        o2_before = row_by_ref(ops_doc, o2_ref)["before"]
        assert o1_before["overlap_hours"] == 0.0 and o1_before["conflict"] is False
        assert o2_before["occupied_hours"] == pytest.approx(3.0)

    base3_data, _ = baseline_svc.baseline(
        RunCandidateBaselineScope(run3_cand), bind_snapshot=lambda scope, state: state, continuation=False
    )
    base3_rows = {row["operation_ref"]: row for row in base3_data["comparisons"]}
    base3_by_op = {ref: row["baseline_segment"] for ref, row in base3_rows.items()}
    assert base3_by_op[b1_op1_ref]["occupied_machine_refs"] == [m1_ref, m2_ref]
    assert base3_by_op[b1_op1_ref]["occupied_operator_refs"] == [o1_ref, o2_ref]
    assert base3_by_op[b1_op1_ref]["occupied_segments"] == expected_multi_segments
    assert base3_rows[b1_op1_ref]["delta"]["machine_changed"] is False
    assert base3_rows[b1_op1_ref]["delta"]["operator_changed"] is False
    assert base3_by_op[b1_op2_ref]["occupied_machine_refs"] == [m1_ref]
    assert base3_by_op[b1_op2_ref]["occupied_segments"] == []

    ref3_ws = client.get(
        BASE + "/runs/" + run3_ref + "/decision/reference-workspace",
        query_string={"selected_candidate_ref": run3_cand, "comparison_mode": "admission_official"},
    )
    assert ref3_ws.status_code == 200, ref3_ws.get_json()
    ref3_data = ref3_ws.get_json()["data"]
    ref3_tasks = {row["operation_ref"]: row for row in ref3_data["tasks"]}
    assert ref3_tasks[b1_op1_ref]["occupied_machine_refs"] == [m1_ref, m2_ref]
    assert ref3_tasks[b1_op1_ref]["occupied_operator_refs"] == [o1_ref, o2_ref]
    assert ref3_tasks[b1_op1_ref]["occupied_segments"] == expected_multi_segments
    assert ref3_tasks[b1_op2_ref]["occupied_segments"] == []
    b3_op1_ref = operation_ref(case, op_b3_1)
    ref3_unplanned = {row["operation_ref"]: row for row in ref3_data["unplanned_operations"]}
    assert b3_op1_ref in ref3_unplanned
    assert ref3_unplanned[b3_op1_ref]["occupied_machine_refs"] == []
    assert ref3_unplanned[b3_op1_ref]["occupied_operator_refs"] == []
    assert ref3_unplanned[b3_op1_ref]["occupied_segments"] == []

    # 5. 资源明细钻取：采用 v2 后再排产的 run3 里，B1.op1 按真实报工段展开（M1 段 0、M2 段 1），候选侧与正式参考侧
    # 公开 row_ref 都还原为 48 位永久编号；整数段序号写进钻取的 selected_segment_index，查看范围仍是这个时间桶；计划行没有段序号。
    from core.services.workbench.run.decision_resource_engine import DecisionResources

    run3_ws = client.get(BASE + "/candidates/" + run3_cand + "/workspace")
    assert run3_ws.status_code == 200, run3_ws.get_json()
    run3_tasks = {row["operation_ref"]: row for row in run3_ws.get_json()["data"]["tasks"]}
    parent_row_refs = {"before": ref3_tasks[b1_op1_ref]["row_ref"], "after": run3_tasks[b1_op1_ref]["row_ref"]}
    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(
            store,
            run3_ref,
            admitted_query=admit_decision_query(
                comparison_mode="admission_official",
                selected_candidate_ref=run3_cand,
                range_start=DAY + "T08:00:00",
                range_end=DAY + "T16:00:00",
            ),
        )
        engine = DecisionResources(source)
        for resource_ref, segment_index in ((m1_ref, 0), (m2_ref, 1)):
            day_rows = engine.periods(engine.resource(resource_ref, "machine"), threshold=0.9, grain="day", details=True)
            assert len(day_rows) == 1
            bucket = (day_rows[0]["start"], day_rows[0]["end"])
            for side in ("before", "after"):
                tasks = day_rows[0][side]["tasks"]
                assert all("#seg:" not in t["row_ref"] and len(t["row_ref"]) == 48 for t in tasks)
                segment_drills = [(t["segment_index"], t["drill"]["selected_segment_index"],
                                   (t["drill"]["range_start"], t["drill"]["range_end"]))
                                  for t in tasks if t["row_ref"] == parent_row_refs[side]]
                assert segment_drills == [(segment_index, segment_index, bucket)], (side, segment_drills)
        m1_rows = engine.periods(engine.resource(m1_ref, "machine"), threshold=0.9, grain="day", details=True)
        planned_entry = next(t for t in m1_rows[0]["after"]["tasks"] if t["row_ref"] == run3_tasks[b1_op2_ref]["row_ref"])
        assert planned_entry["segment_index"] is None and "selected_segment_index" not in planned_entry["drill"]


def test_formal_plan_seed_second_machine_reaches_tasks_directory_occupancy_navigation_and_downtimes(candidate_case):
    """跨机两段实绩工序采用为正式计划的执行种子（段 1 M1/O1 08-09，段 2 M2/O2 09-10），M2/O2 不在任何排程主行上。
    缩窗只覆盖第二段时：计划任务 DTO 的 occupied_segments 与候选侧同形列出两段；资源目录含 M2/O2（前端据此建泳道）；
    负荷统计只有 M2/O2 行且可用；带所选工序、资源类别与 M2 的计划导航通过恢复规则与地址范围两道准入。
    值班台停机记录同样覆盖只在实占段上出现的 M2。"""
    import json

    from werkzeug.datastructures import MultiDict

    from core.models.workbench_dashboard import DashboardAnalysisQuery
    from core.models.workbench_plan_scope import PlanReadScope
    from core.services.workbench.dashboard.analysis import read_dashboard_analysis
    from core.services.workbench.plan.queries import WorkbenchPlanQueryService
    from core.shared.local_datetime import datetime_to_us
    from web.routes.workbench.navigation_boot import WorkbenchNavigationInvalid, read_navigation

    case = candidate_case
    add_pair(case, "M2", "O2")
    op2 = case.operation("B1", seq=2, unit_hours=1.0, machine_id="M1", operator_id="O1")
    case.conn.commit()
    adopter = service(case.conn)
    _, v1_refs = compute(case, case.settings("B1", start_date=DAY))
    v1_preview = adopter.preview(v1_refs[0])
    assert v1_preview["validation"]["can_adopt"] is True, v1_preview
    v1 = adopter.adopt(v1_refs[0], v1_preview["write_context"]["write_token"], "seed-lane-adopt-v1", INTENT)["data"]["official_plan"]
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1_ref, o2_ref = case.ref("operator", "O1"), case.ref("operator", "O2")
    for quantity, start, end, machine, operator in ((1, "08", "09", m1_ref, o1_ref), (2, "09", "10", m2_ref, o2_ref)):
        outcome = case.command("create", case.task(v1["version"], case.op_id), case.values(
            quantity, actual_start=DAY + "T" + start + ":00:00", actual_end=DAY + "T" + end + ":00:00",
            effective_processing_hours=1.0, actual_machine_ref=machine, actual_operator_ref=operator))
        assert outcome["result"] == "committed", outcome
    accepted = case.accept(key="seed-lane-run-0002",
                           settings=case.settings("B1", start_date=DAY, completed_policy="preserve_actuals"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    v2_ref = run["candidates"][0]["candidate_ref"]
    v2_preview = adopter.preview(v2_ref)
    assert v2_preview["validation"]["can_adopt"] is True, v2_preview
    v2 = adopter.adopt(v2_ref, v2_preview["write_context"]["write_token"], "seed-lane-adopt-v2", INTENT)["data"]["official_plan"]
    rows = case.conn.execute("SELECT op_id, basis_kind, machine_id, operator_id FROM Schedule WHERE version=? ORDER BY op_id",
                             (v2["version"],)).fetchall()
    # 前提：B1.op1 是执行种子，两行排程主行都在 M1/O1 上，M2/O2 只出现在第二段实绩里。
    assert [tuple(row) for row in rows] == [(case.op_id, "execution_seed", "M1", "O1"), (op2, "planned", "M1", "O1")]

    label = case.conn.execute("SELECT name FROM Machines WHERE machine_id='M2'").fetchone()[0]
    m1_label = case.conn.execute("SELECT name FROM Machines WHERE machine_id='M1'").fetchone()[0]
    o1_label = case.conn.execute("SELECT name FROM Operators WHERE operator_id='O1'").fetchone()[0]
    window = {"range_start": DAY + "T09:00:00", "range_end": DAY + "T10:00:00"}
    reader = WorkbenchPlanQueryService(case.conn)
    with reader.read_snapshot() as context:
        data, _ = reader.workspace(context, PlanReadScope(v2["plan_ref"], window["range_start"], window["range_end"]))
    seed_ref = operation_ref(case, case.op_id)
    task, = data["tasks"]
    assert task["operation_ref"] == seed_ref and task["machine_ref"] == m1_ref
    assert task["occupied_segments"] == [
        {"start": DAY + "T08:00:00", "end": DAY + "T09:00:00", "role": "actual",
         "machine": {"ref": m1_ref, "label": m1_label}, "operator": {"ref": o1_ref, "label": o1_label}},
        {"start": DAY + "T09:00:00", "end": DAY + "T10:00:00", "role": "actual",
         "machine": {"ref": m2_ref, "label": label}, "operator": {"ref": o2_ref, "label": label}},
    ]
    directory = {(entry["kind"], entry["business_code"]): entry for entry in data["resources"]}
    assert directory[("machine", "M2")] == {"kind": "machine", "ref": m2_ref, "business_code": "M2", "label": label}
    assert directory[("operator", "O2")] == {"kind": "operator", "ref": o2_ref, "business_code": "O2", "label": label}
    occupancy = data["projections"]["occupancy"]
    assert occupancy["state"] == "available"
    lanes = {(row["kind"], row["resource_ref"]): row for row in occupancy["resources"]}
    # 窗内只有第二段：M1/O1 的第一段在窗外，负荷统计只剩 M2/O2 两行，按实占 1 小时计。
    assert set(lanes) == {("machine", m2_ref), ("operator", o2_ref)}
    assert lanes[("machine", m2_ref)]["state"] == "available"
    assert lanes[("machine", m2_ref)]["task_refs"] == [task["task_ref"]]
    assert lanes[("machine", m2_ref)]["occupied_hours"] == 1

    def navigation(context):
        return {"version": 1, "view": "gantt", "context": context}

    # 负荷行跳转写所选工序、它在读取范围内那一段的段序号、资源与按资源类别的甘特分组轴。
    located = dict(plan_ref=v2["plan_ref"], **window, selected_task_ref=task["task_ref"], resource_kind="machine",
                   resource_ref=m2_ref, selected_segment_index=1, gantt_mode="machine")
    assert read_navigation("gantt", MultiDict({"nav": json.dumps(navigation(located))})) == navigation(located)
    # 返回链里记住的计划负荷定位同样按计划恢复规则准入。
    back = {"run_ref": "a" * 48, "candidate_ref": "b" * 48, "return_to": {"view": "gantt", "context": located}}
    assert read_navigation("gantt", MultiDict({"nav": json.dumps(navigation(back))})) == navigation(back)
    for invalid in ({key: value for key, value in located.items() if key != "selected_task_ref"},
                    # 资源类别与资源成对出现：只留其中一个都不是可恢复的定位。
                    {key: value for key, value in located.items() if key != "resource_kind"},
                    {key: value for key, value in located.items() if key != "resource_ref"},
                    dict(located, resource_kind="supplier"), dict(located, resource_ref="not-a-reference"),
                    # 段序号只跟着所选工序出现，取值为非负整数；分组轴只认设备、人员或批次。
                    dict(plan_ref=v2["plan_ref"], selected_segment_index=1), dict(located, selected_segment_index=-1),
                    dict(located, selected_segment_index=True), dict(located, selected_segment_index=1.0),
                    dict(located, selected_segment_index="1"), dict(located, gantt_mode="supplier")):
        with pytest.raises(WorkbenchNavigationInvalid):
            read_navigation("gantt", MultiDict({"nav": json.dumps(navigation(invalid))}))

    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,status) "
        "VALUES ('M2',?,?,?,?,'maintenance','active')",
        (DAY + " 09:00:00", DAY + " 09:30:00", datetime_to_us(datetime(2026, 9, 9, 9)),
         datetime_to_us(datetime(2026, 9, 9, 9, 30))))
    case.conn.commit()
    downtimes, *_ = read_dashboard_analysis(
        case.conn, query=DashboardAnalysisQuery("downtime"), as_of=datetime(2026, 9, 9, 9)
    )
    assert [(row["machine_ref"], row["machine_label"]) for row in downtimes["downtimes"]] == [(m2_ref, label)]


def test_resource_first_screen_measures_calendars_in_one_batch_and_keeps_cross_window_drill_bounds(
    candidate_case, monkeypatch
):
    """资源首屏零解码 arrangements_json，每次请求只把整份共同设备目录的日历批量规整一次（翻热力图页同样如此）；
    默认窗热力图格与同区间自定义窗逐字段一致，跨窗报工钻取边界与自定义窗一致，且 WorkbenchRunCatalogMachines
    收录未占用的工艺目录设备。"""
    from tests.workbench.run_decision_support import add_pair
    from tests.workbench.test_material_stage_release import add_requirement

    case = candidate_case
    add_pair(case, machine="M2", operator="O2", label="设备M2")
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M3','目录闲置设备M3')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M3','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M3')")
    case.conn.execute("UPDATE BatchOperations SET machine_id='M1', operator_id='O1' WHERE id=?", (case.op_id,))
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    # B1 第 2 道工序在工艺目录指定 M3，但因缺料延后未排：M3 未被任何安排占用，仍必须进入 WorkbenchRunCatalogMachines。
    deferred_op = case.operation("B1", seq=2, machine_id="M3", operator_id="O1")
    add_requirement(case, deferred_op, [])
    case.conn.commit()

    # 先采用一版正式计划，再对 B1.op1 记一条跨默认窗口左边界（09-08 16:00 ~ 09-09 10:00）的实绩报工。
    _, old_refs = compute(case, case.settings("B1", "B2", start_date="2026-09-08", end_date="2026-09-10", material_strategy="stage"))
    adopter = service(case.conn)
    prev = adopter.preview(old_refs[0])
    assert prev["validation"]["can_adopt"] is True, prev
    v1 = adopter.adopt(old_refs[0], prev["write_context"]["write_token"], "hot-path-adopt-v1", INTENT)["data"]["official_plan"]
    m1_ref, m2_ref, m3_ref = case.ref("machine", "M1"), case.ref("machine", "M2"), case.ref("machine", "M3")
    o1_ref = case.ref("operator", "O1")
    report = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(
            3,
            actual_start="2026-09-08T16:00:00",
            actual_end="2026-09-09T10:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=m1_ref,
            actual_operator_ref=o1_ref,
        ),
    )
    assert report["result"] == "committed", report

    # 运行 9 天默认窗口（09-09 ~ 09-17），供 7 天热力图分页验证只拉可见日格。
    accepted = case.accept(
        key="hot-path-9day-run",
        settings=case.settings(
            "B1", "B2",
            start_date="2026-09-09",
            end_date="2026-09-17",
            material_strategy="stage",
            completed_policy="preserve_actuals",
        ),
    )
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result is not None and result["state"] == "partial", result
    run_ref, selected_ref = result["run_ref"], result["candidates"][0]["candidate_ref"]

    # ③ WorkbenchRunCatalogMachines 含未占用但属于工艺目录的 M3。
    stored_catalog_machines = {
        row[0]: row[1]
        for row in case.conn.execute(
            "SELECT machine_ref, label FROM WorkbenchRunCatalogMachines WHERE run_ref=?", (run_ref,)
        )
    }
    assert {m1_ref, m2_ref, m3_ref} <= set(stored_catalog_machines)
    with CandidateStore(case.conn).snapshot():
        source = DecisionSource(
            CandidateStore(case.conn),
            run_ref,
            admitted_query=admit_decision_query(
                comparison_mode="admission_official",
                selected_candidate_ref=selected_ref,
            ),
        )
        assert m3_ref not in source.occupied_machines
        assert m3_ref in {row["ref"] for row in source.catalog_machines}
        assert m3_ref in source.archive_machines

    # ① ② 跟踪 SQL 与日历规整批次，验证默认摘要与资源首屏热路径。
    client, statements = api(case)
    summary_http = client.get(
        BASE + "/runs/" + run_ref + "/decision/summary",
        query_string={"comparison_mode": "admission_official", "selected_candidate_ref": selected_ref},
    )
    assert summary_http.status_code == 200, summary_http.get_json()
    assert summary_http.get_json()["ok"] is True
    assert not any("arrangements_json" in sql for sql in statements)

    calendar_batches = []
    orig_iter_calendars = ArchivedCalendar.iter_resource_calendars

    def tracked_iter_calendars(self, resources, start, end):
        calendar_batches.append(sorted(row["ref"] for row in resources))
        return orig_iter_calendars(self, resources, start, end)

    def first_screen(heatmap_page):
        statements.clear()
        calendar_batches.clear()
        with monkeypatch.context() as patch:
            patch.setattr(ArchivedCalendar, "iter_resource_calendars", tracked_iter_calendars)
            data = resource_document(
                client,
                run_ref,
                comparison_mode="admission_official",
                selected_candidate_ref=selected_ref,
                resource_kind="machine",
                heatmap_page=heatmap_page,
                heatmap_size=7,
            )["data"]
        assert not any("arrangements_json" in sql for sql in statements)
        # 两侧窗口、筛选摘要、钻取与当页热力图格都读同一批日历：整份共同设备目录一次规整，不逐台设备再扫。
        assert calendar_batches == [sorted(row["ref"] for row in data["filter_options"]["resources"])]
        return data

    page1 = first_screen(1)
    visible_refs = [row["resource_ref"] for row in page1["items"]]
    assert {m1_ref, m2_ref} <= set(visible_refs)
    expected_shown_keys = [bucket["key"] for bucket in page1["heatmap"]["buckets"]]
    assert len(expected_shown_keys) == 7

    # 翻日格页（第 2 页）：同样一次批量规整覆盖全部设备与当页日键。
    page2 = first_screen(2)
    expected_page2_keys = [bucket["key"] for bucket in page2["heatmap"]["buckets"]]
    assert len(expected_page2_keys) == 2

    # 校验两台设备第 1、2 页的热力图单元格均按 group_key 严格对齐，并与同区间自定义窗逐字段完全一致，
    # 且跨窗报工钻取边界与自定义窗一致。
    custom_7day = resource_document(
        client,
        run_ref,
        comparison_mode="admission_official",
        selected_candidate_ref=selected_ref,
        resource_kind="machine",
        range_start="2026-09-09T00:00:00",
        range_end="2026-09-16T00:00:00",
        heatmap_page=1,
        heatmap_size=7,
    )["data"]
    custom_page2 = resource_document(
        client,
        run_ref,
        comparison_mode="admission_official",
        selected_candidate_ref=selected_ref,
        resource_kind="machine",
        range_start=page2["heatmap"]["buckets"][0]["start"],
        range_end=page2["heatmap"]["buckets"][-1]["end"],
        heatmap_page=1,
        heatmap_size=7,
    )["data"]
    for ref in visible_refs:
        default_cells = next(r for r in page1["heatmap"]["items"] if r["resource_ref"] == ref)["cells"]
        custom_cells = next(r for r in custom_7day["heatmap"]["items"] if r["resource_ref"] == ref)["cells"]
        assert [c["group_key"] for c in default_cells] == expected_shown_keys
        assert default_cells == custom_cells
        default_page2_cells = next(r for r in page2["heatmap"]["items"] if r["resource_ref"] == ref)["cells"]
        custom_page2_cells = next(r for r in custom_page2["heatmap"]["items"] if r["resource_ref"] == ref)["cells"]
        assert [c["group_key"] for c in default_page2_cells] == expected_page2_keys
        assert default_page2_cells == custom_page2_cells

    m1_default_item = next(r for r in page1["items"] if r["resource_ref"] == m1_ref)
    m1_custom_item = next(r for r in custom_7day["items"] if r["resource_ref"] == m1_ref)
    # 所选侧有跨窗报工（09-08 16:00 ~ 09-09 10:00），默认窗与自定义窗的钻取均左扩到 09-08T16:00:00；
    # 正式参考侧在窗内无 M1 占用，两者都按原窗钻取。
    assert m1_default_item["drill"]["selected"]["range_start"] == "2026-09-08T16:00:00"
    assert m1_default_item["drill"]["selected"]["drill_range_adjusted"] is True
    assert m1_custom_item["drill"]["selected"]["range_start"] == "2026-09-08T16:00:00"
    assert m1_custom_item["drill"]["selected"]["drill_range_adjusted"] is True
    assert m1_default_item["drill"]["reference"]["range_start"] == "2026-09-09T00:00:00"
    assert m1_default_item["drill"]["reference"]["drill_range_adjusted"] is False
    assert m1_custom_item["drill"]["reference"]["range_start"] == "2026-09-09T00:00:00"
    assert m1_custom_item["drill"]["reference"]["drill_range_adjusted"] is False


def test_resource_window_filters_reject_noncanonical_subsecond_timestamps(candidate_case, monkeypatch):
    """R6-MIN03：资源明细与逐日明细的 display/bucket 时段与主窗口统一走 parse_local_time，拒绝 .1 与 .000000。"""
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.run.decision_resources import admit_resource_filters

    case = candidate_case
    run_ref, refs = reassigned_run(case, monkeypatch=monkeypatch)
    client, _ = api(case)
    machine_ref = case.ref("machine", "M1")
    for bad_ts in (DAY + "T08:00:00.1", DAY + "T08:00:00.000000", DAY + " 08:00:00"):
        with pytest.raises(WorkbenchCommandRejected) as display_exc:
            admit_resource_filters("resources", grain="hour", display_start=bad_ts, display_end=DAY + "T12:00:00")
        assert (display_exc.value.code, display_exc.value.status) == ("invalid_input", 422)
        with pytest.raises(WorkbenchCommandRejected) as bucket_exc:
            admit_resource_filters(
                "resource-days",
                resource_ref=machine_ref,
                bucket_start=bad_ts,
                bucket_end=DAY + "T12:00:00",
            )
        assert (bucket_exc.value.code, bucket_exc.value.status) == ("invalid_input", 422)

        resp_display = client.get(
            BASE + "/runs/" + run_ref + "/decision/resources",
            query_string={
                **WINDOW,
                "selected_candidate_ref": refs[0],
                "grain": "hour",
                "display_start": bad_ts,
                "display_end": DAY + "T12:00:00",
            },
        )
        assert resp_display.status_code == 422 and resp_display.get_json()["error"]["code"] == "invalid_input"
        resp_bucket = client.get(
            BASE + "/runs/" + run_ref + "/decision/resource-days",
            query_string={
                **WINDOW,
                "selected_candidate_ref": refs[0],
                "resource_kind": "machine",
                "resource_ref": machine_ref,
                "bucket_start": bad_ts,
                "bucket_end": DAY + "T12:00:00",
            },
        )
        assert resp_bucket.status_code == 422 and resp_bucket.get_json()["error"]["code"] == "invalid_input"

    admitted = admit_resource_filters(
        "resources",
        grain="hour",
        display_start=DAY + "T08:00:00.123456",
        display_end=DAY + "T12:00:00",
    )
    assert admitted.filters["display_start"] == DAY + "T08:00:00.123456"
    for bool_threshold in (True, False):
        with pytest.raises(WorkbenchCommandRejected) as bool_exc:
            admit_resource_filters("resources", pressure_threshold=bool_threshold)  # type: ignore[arg-type]
        assert (bool_exc.value.code, bool_exc.value.status) == ("invalid_input", 422)


def test_explicit_dual_window_out_of_bounds_rejects_with_zero_sql_and_decision_xlsx_preserves_cr(
    candidate_case, monkeypatch
):
    """R1-MIN-4 & R1-MAJ-1：显式比较窗口 + 显式 display/bucket 越界在读库前零 SQL 返回 422；
    缺省比较窗与 resource-workspace 语义不变；决策 XLSX 导出逐表保真 \\r\\n 与独立 \\r。"""
    case = candidate_case
    cr_machine_name = "车床\r\n一号\r备注"
    cr_part_name = "主轴\r\n壳体\r单回车"
    case.conn.execute("UPDATE Machines SET name=? WHERE machine_id='M1'", (cr_machine_name,))
    case.conn.execute("UPDATE Parts SET part_name=? WHERE part_no='P1'", (cr_part_name,))
    case.conn.execute("UPDATE Batches SET part_name=? WHERE batch_id='B1'", (cr_part_name,))
    case.conn.commit()
    run_ref, refs = reassigned_run(case, monkeypatch=monkeypatch)
    client, statements = api(case)
    machine_ref = case.ref("machine", "M1")

    statements.clear()
    out_display = client.get(
        BASE + "/runs/" + run_ref + "/decision/resources",
        query_string={
            "range_start": DAY + "T09:00:00",
            "range_end": DAY + "T12:00:00",
            "selected_candidate_ref": refs[0],
            "grain": "hour",
            "display_start": DAY + "T08:00:00",
            "display_end": DAY + "T10:00:00",
        },
    )
    out_bucket = client.get(
        BASE + "/runs/" + run_ref + "/decision/resource-days",
        query_string={
            "range_start": DAY + "T09:00:00",
            "range_end": DAY + "T12:00:00",
            "selected_candidate_ref": refs[0],
            "resource_kind": "machine",
            "resource_ref": machine_ref,
            "grain": "hour",
            "bucket_start": DAY + "T11:00:00",
            "bucket_end": DAY + "T13:00:00",
        },
    )
    business_sql = [s for s in statements if not s.lstrip().upper().startswith("PRAGMA ")]

    assert out_display.status_code == 422 and out_display.get_json()["error"]["code"] == "invalid_input"
    assert out_bucket.status_code == 422 and out_bucket.get_json()["error"]["code"] == "invalid_input"
    assert business_sql == []

    # 缺省比较窗（省略 range_start/range_end）仍结合运行默认窗口拒绝越界时段；resource-workspace 自动清理失效保存视图。
    default_out = client.get(
        BASE + "/runs/" + run_ref + "/decision/resources",
        query_string={
            "selected_candidate_ref": refs[0],
            "grain": "hour",
            "display_start": "2026-09-08T08:00:00",
            "display_end": "2026-09-08T10:00:00",
        },
    )
    assert default_out.status_code == 422
    rw_dropped = client.get(
        BASE + "/runs/" + run_ref + "/decision/resource-workspace",
        query_string={
            "selected_candidate_ref": refs[0],
            "grain": "hour",
            "display_start": "2026-09-08T08:00:00",
            "display_end": "2026-09-08T10:00:00",
        },
    )
    assert rw_dropped.status_code == 200
    assert "display_start" not in rw_dropped.get_json()["data"]["resource_query"]

    # 决策 XLSX 导出（section=all）逐表保真 \r\n 与独立 \r，不被 XML 解析归一化为 \n。
    ov = decision(client, run_ref, selected_candidate_ref=refs[0], reference_candidate_ref=refs[0])
    xlsx_resp = client.get(
        BASE + "/runs/" + run_ref + "/decision/export",
        query_string={
            "selected_candidate_ref": refs[0],
            "reference_candidate_ref": refs[0],
            "snapshot_ref": ov["meta"]["snapshot_ref"],
            "section": "all",
            "format": "xlsx",
        },
    )
    assert xlsx_resp.status_code == 200
    book = load_workbook(io.BytesIO(xlsx_resp.data), read_only=True, data_only=False)
    try:
        batch_values = [cell for row in book["批次影响"].iter_rows(values_only=True) for cell in row if isinstance(cell, str)]
        res_values = [cell for row in book["资源影响"].iter_rows(values_only=True) for cell in row if isinstance(cell, str)]
        assert cr_part_name in batch_values
        assert cr_machine_name in res_values
    finally:
        book.close()


def test_clipped_hour_heatmap_cell_drill_and_export_succeed_while_cross_hour_rejects(candidate_case, monkeypatch):
    """B3-M03 & B3-m34：比较窗 08:00-11:00 下小时显示窗 08:30-10:30 生成的裁剪首格 08:30-09:00 可正常钻取与导出，
    任务钻取保留完整占用段，跨整点 08:30-09:30 返回 422；班次热力图行不再为 continuations 二次重跑 period_facts。"""
    from core.services.workbench.run.decision_resource_engine import DecisionResources

    case = candidate_case
    run_ref, refs = compute(case)
    client, _ = api(case)
    m1_ref = case.ref("machine", "M1")
    window_q = {
        "range_start": DAY + "T08:00:00",
        "range_end": DAY + "T11:00:00",
        "selected_candidate_ref": refs[0],
        "reference_candidate_ref": refs[0],
    }
    hour_heatmap = resource_document(
        client,
        run_ref,
        **window_q,
        resource_kind="machine",
        grain="hour",
        display_start=DAY + "T08:30:00",
        display_end=DAY + "T10:30:00",
    )["data"]
    first_bucket = hour_heatmap["heatmap"]["buckets"][0]
    assert (first_bucket["start"], first_bucket["end"]) == (DAY + "T08:30:00", DAY + "T09:00:00")

    bucket_q = {
        **window_q,
        "resource_kind": "machine",
        "resource_ref": m1_ref,
        "grain": "hour",
        "bucket_start": first_bucket["start"],
        "bucket_end": first_bucket["end"],
    }
    pair_calls, original_pair = [], DecisionResources.pair
    with monkeypatch.context() as pair_probe:
        pair_probe.setattr(DecisionResources, "pair", lambda engine, resource, threshold: (
            pair_calls.append(resource["ref"]), original_pair(engine, resource, threshold))[1])
        drilled = resource_document(client, run_ref, "resource-days", **bucket_q)
    # 单桶详情的摘要就是这一桶自己的两侧数值，不另算全窗两侧。
    assert pair_calls == []
    item = drilled["data"]["items"][0]
    assert (item["start"], item["end"]) == (DAY + "T08:30:00", DAY + "T09:00:00")
    assert item["after"]["occupied_hours"] == pytest.approx(0.25)
    # B1.op1 安排在 08:00-08:45：裁剪格钻取仍扩回完整任务占用起点 08:00。
    task_drill = item["after"]["tasks"][0]["drill"]
    assert task_drill["range_start"] == DAY + "T08:00:00"
    assert task_drill["range_end"] == DAY + "T09:00:00"
    assert task_drill["drill_range_adjusted"] is True

    export_resp = client.get(
        BASE + "/runs/" + run_ref + "/decision/export",
        query_string={
            **bucket_q,
            "snapshot_ref": drilled["meta"]["snapshot_ref"],
            "section": "resource-days",
            "format": "csv",
        },
    )
    assert export_resp.status_code == 200, export_resp.get_json()
    exported_rows = list(csv.DictReader(io.StringIO(export_resp.data.decode("utf-8-sig"))))
    assert len(exported_rows) == 1
    assert (exported_rows[0]["时段起点（含）"], exported_rows[0]["时段终点（不含）"]) == (
        local_time_text(item["start"]), local_time_text(item["end"]))

    cross_hour = client.get(
        BASE + "/runs/" + run_ref + "/decision/resource-days",
        query_string={
            **bucket_q,
            "bucket_start": DAY + "T08:30:00",
            "bucket_end": DAY + "T09:30:00",
        },
    )
    assert cross_hour.status_code == 422
    assert cross_hour.get_json()["error"]["code"] == "invalid_input"
    assert cross_hour.get_json()["error"]["message"] == "请选择一个完整资源时段后查看安排。"

    shift_fact_calls = []
    orig_period_facts = ResourceTaskIndex.period_facts

    def spy_period_facts(self, resource, *args, **kwargs):
        shift_fact_calls.append(resource["ref"])
        return orig_period_facts(self, resource, *args, **kwargs)

    with monkeypatch.context() as mp_shift:
        mp_shift.setattr(ResourceTaskIndex, "period_facts", spy_period_facts)
        shift_doc = resource_document(
            client,
            run_ref,
            **window_q,
            resource_kind="machine",
            grain="shift",
        )["data"]
    assert len(shift_doc["heatmap"]["items"]) == 1
    assert shift_fact_calls == [m1_ref]


def test_resource_hour_deltas_subtract_restored_microseconds_across_overview_pages_and_csv(candidate_case):
    """R20-A3：正式计划占用 5.7h、新方案占用 6.1h 时，总览、resources、resource-days 及两份 CSV 导出的小时差值均为精确 0.4，
    绝不出现浮点尾差 0.39999999999999947。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_hours=5.7, setup_hours=0 WHERE id=?", (case.op_id,))
    case.conn.commit()
    _, v1_refs = compute(case, case.settings("B1", start_date=DAY))
    adopter = service(case.conn)
    v1_preview = adopter.preview(v1_refs[0])
    assert v1_preview["validation"]["can_adopt"] is True, v1_preview
    adopter.adopt(v1_refs[0], v1_preview["write_context"]["write_token"], "r20-a3-adopt-5-7h", INTENT)

    case.conn.execute("UPDATE BatchOperations SET unit_hours=6.1, setup_hours=0 WHERE id=?", (case.op_id,))
    case.conn.commit()
    accepted = case.accept(key="r20-a3-run-6-1-hours", settings=case.settings("B1", start_date=DAY))
    computed = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, refs = computed["run_ref"], [row["candidate_ref"] for row in computed["candidates"]]
    client, _ = api(case)
    base_q = {"selected_candidate_ref": refs[0], "comparison_mode": "admission_official"}

    overview = decision(client, run_ref, **base_q)["data"]
    cand_row = next(row for row in overview["candidates"] if row["candidate_ref"] == refs[0])
    for metric_key in ("machine_occupied_hours", "machine_summed_load_hours", "operator_occupied_hours", "operator_summed_load_hours"):
        delta = cand_row["deltas"][metric_key]["value"]
        assert delta == 0.4 and repr(delta) == "0.4"

    hour_fields = ("occupied_hours", "summed_load_hours", "span_occupied_hours", "span_summed_hours")
    csv_delta_columns = (
        "变化班内已占（小时）",
        "变化班内工序区间累加（小时）",
        "变化保留安排跨度合计（小时）",
        "变化保留工序跨度累加（小时）",
    )
    for kind, code in (("machine", "M1"), ("operator", "O1")):
        res_ref = case.ref(kind, code)
        res_doc = resource_document(client, run_ref, "resources", **base_q, resource_kind=kind)
        res_data = res_doc["data"]
        row = row_by_ref(res_doc, res_ref)
        assert row["before"]["occupied_hours"] == 5.7 and row["after"]["occupied_hours"] == 6.1
        cell = next(item for item in res_data["heatmap"]["items"] if item["resource_ref"] == res_ref)["cells"][0]
        for container in (res_data["summary"]["deltas"], row["deltas"], cell["deltas"]):
            for field in hour_fields:
                assert container[field] == 0.4 and repr(container[field]) == "0.4"

        day_doc = resource_document(client, run_ref, "resource-days", **base_q, resource_kind=kind, resource_ref=res_ref)
        day_data = day_doc["data"]
        for container in (day_data["summary"]["deltas"], day_data["items"][0]["deltas"]):
            for field in hour_fields:
                assert container[field] == 0.4 and repr(container[field]) == "0.4"

        for section, snap_ref, extra in (
            ("resources", res_doc["meta"]["snapshot_ref"], {}),
            ("resource-days", day_doc["meta"]["snapshot_ref"], {"resource_ref": res_ref}),
        ):
            csv_resp = client.get(
                BASE + "/runs/" + run_ref + "/decision/export",
                query_string={**base_q, "resource_kind": kind, **extra, "snapshot_ref": snap_ref, "section": section, "format": "csv"},
            )
            assert csv_resp.status_code == 200, csv_resp.get_json()
            text = csv_resp.data.decode("utf-8-sig")
            assert "0.39999999999999947" not in text
            exported_row = next(r for r in csv.DictReader(io.StringIO(text)) if r["资源永久编号"] == res_ref)
            for col in csv_delta_columns:
                assert exported_row[col] == "0.4"


def test_r21_a2_exact_eighty_percent_pressure_filter_hits_both_8h_and_6h_days_across_grains_and_csv(candidate_case):
    """R21-A2：同一真实排产下 6.4h/8h 与 4.8h/6h（均为精确 80%）在 pressure_threshold=0.8 的 day/week/shift
    高负荷筛选及 CSV 导出中双双命中，不再因 4.8/6.0=0.7999999999999999 漏筛。"""
    case = candidate_case
    add_pair(case)
    case.conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_hours=4.8, setup_hours=0, machine_id='M1', operator_id='O1' WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1, due_date="2026-09-12")
    case.operation("B2", seq=1, unit_hours=6.4, setup_hours=0, machine_id="M2", operator_id="O2")
    day1, day2 = "2026-09-09", "2026-09-10"
    cal = CalendarAdmin(case.conn)
    context = work_calendar_normalization_context(case.conn)
    p6 = [{"start": "08:00", "end": "14:00", "day_offset": 0}]
    p8 = [{"start": "08:00", "end": "16:00", "day_offset": 0}]
    cal.repo.upsert_many([
        cal.build_work_calendar_from_payload({"date": day1, "periods": p6, "efficiency": 1, "allow_normal": "yes", "allow_urgent": "yes"}, context=context),
        cal.build_work_calendar_from_payload({"date": day2, "periods": p8, "efficiency": 1, "allow_normal": "yes", "allow_urgent": "yes"}, context=context),
    ])
    cal.operator_calendar_repo.upsert_many([
        cal.build_operator_calendar_from_payload({"operator_id": "O1", "date": day1, "periods": p6, "efficiency": 1, "allow_normal": "yes", "allow_urgent": "yes"}, context=context),
        cal.build_operator_calendar_from_payload({"operator_id": "O1", "date": day2, "periods": p8, "efficiency": 1, "allow_normal": "yes", "allow_urgent": "yes"}, context=context),
        cal.build_operator_calendar_from_payload({"operator_id": "O2", "date": day1, "periods": [], "efficiency": 1, "allow_normal": "yes", "allow_urgent": "yes"}, context=context),
        cal.build_operator_calendar_from_payload({"operator_id": "O2", "date": day2, "periods": p8, "efficiency": 1, "allow_normal": "yes", "allow_urgent": "yes"}, context=context),
    ])
    case.conn.commit()

    run_ref, refs = compute(case, case.settings("B1", "B2", start_date=day1, end_date=day2))
    client, _ = api(case)
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1_ref, o2_ref = case.ref("operator", "O1"), case.ref("operator", "O2")
    base_q = {
        "range_start": day1 + "T00:00:00",
        "range_end": "2026-09-11T00:00:00",
        "selected_candidate_ref": refs[0],
        "reference_candidate_ref": refs[0],
        "pressure_threshold": 0.8,
        "pressure_filter": "high_pressure",
    }
    for kind, expected_refs in (("machine", {m1_ref, m2_ref}), ("operator", {o1_ref, o2_ref})):
        for grain in ("day", "week", "shift"):
            doc = resource_document(client, run_ref, "resources", **base_q, resource_kind=kind, grain=grain)
            items = doc["data"]["items"]
            assert {row["resource_ref"] for row in items} == expected_refs
            for row in items:
                assert row["after"]["peak_utilization"] == 0.8
                assert row["filter_summary"]["high_pressure"] is True
            csv_resp = client.get(
                BASE + "/runs/" + run_ref + "/decision/export",
                query_string={
                    **base_q,
                    "resource_kind": kind,
                    "grain": grain,
                    "snapshot_ref": doc["meta"]["snapshot_ref"],
                    "section": "resources",
                    "format": "csv",
                },
            )
            assert csv_resp.status_code == 200, csv_resp.get_json()
            csv_rows = list(csv.DictReader(io.StringIO(csv_resp.data.decode("utf-8-sig"))))
            assert {row["资源永久编号"] for row in csv_rows} == expected_refs
            assert all(row["所选高负荷"] == "是" for row in csv_rows)


def test_r21_a2_equal_cross_day_peak_utilization_deltas_stay_exact_zero_and_equal(candidate_case):
    """R21-A2：同一设备在 8h 日与 6h 日上两方案分别于各自峰值日达到 3.2h/8h 与 2.4h/6h（同为 40%），
    验证资源行、汇总、周热格、逐日与 CSV 导出的峰值占用比例差值均为精确 0.0、direction == 'equal'。"""
    case = candidate_case
    day1, day2 = "2026-09-09", "2026-09-10"
    cal = CalendarAdmin(case.conn)
    context = work_calendar_normalization_context(case.conn)
    p8 = [{"start": "08:00", "end": "16:00", "day_offset": 0}]
    p6 = [{"start": "08:00", "end": "14:00", "day_offset": 0}]
    cal.repo.upsert_many([
        cal.build_work_calendar_from_payload({"date": day1, "periods": p8, "efficiency": 1, "allow_normal": "yes", "allow_urgent": "yes"}, context=context),
        cal.build_work_calendar_from_payload({"date": day2, "periods": p6, "efficiency": 1, "allow_normal": "yes", "allow_urgent": "yes"}, context=context),
    ])
    cal.operator_calendar_repo.upsert_many([
        cal.build_operator_calendar_from_payload({"operator_id": "O1", "date": day1, "periods": p8, "efficiency": 1, "allow_normal": "yes", "allow_urgent": "yes"}, context=context),
        cal.build_operator_calendar_from_payload({"operator_id": "O1", "date": day2, "periods": p6, "efficiency": 1, "allow_normal": "yes", "allow_urgent": "yes"}, context=context),
    ])
    case.conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_hours=3.2, setup_hours=0 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1_refs = compute(case, case.settings("B1", start_date=day1, end_date=day2))
    adopter = service(case.conn)
    v1_preview = adopter.preview(v1_refs[0])
    assert v1_preview["validation"]["can_adopt"] is True, v1_preview
    adopter.adopt(v1_refs[0], v1_preview["write_context"]["write_token"], "r21-a2-adopt-3-2-on-8h", INTENT)

    case.conn.execute("UPDATE BatchOperations SET unit_hours=2.4, setup_hours=0 WHERE id=?", (case.op_id,))
    case.conn.commit()
    accepted = case.accept(key="r21-a2-run-2-4-on-6h", settings=case.settings("B1", start_date=day2, end_date=day2))
    computed = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, refs = computed["run_ref"], [row["candidate_ref"] for row in computed["candidates"]]
    client, _ = api(case)
    m1_ref = case.ref("machine", "M1")
    base_q = {
        "range_start": day1 + "T00:00:00",
        "range_end": "2026-09-11T00:00:00",
        "selected_candidate_ref": refs[0],
        "comparison_mode": "admission_official",
        "resource_kind": "machine",
    }

    week_res = resource_document(client, run_ref, "resources", **base_q, grain="week")
    res_data = week_res["data"]
    row = row_by_ref(week_res, m1_ref)
    assert row["before"]["peak_utilization"] == 0.4 and row["after"]["peak_utilization"] == 0.4
    week_cell = next(item for item in res_data["heatmap"]["items"] if item["resource_ref"] == m1_ref)["cells"][0]

    day_doc = resource_document(client, run_ref, "resource-days", **base_q, resource_ref=m1_ref, grain="day")
    week_day_doc = resource_document(client, run_ref, "resource-days", **base_q, resource_ref=m1_ref, grain="week")
    for container in (row, res_data["summary"], week_cell, day_doc["data"]["summary"], week_day_doc["data"]["items"][0]):
        assert container["deltas"]["peak_utilization"] == 0.0 and repr(container["deltas"]["peak_utilization"]) == "0.0"
        md = container["metric_deltas"]["peak_utilization"]
        assert (md["state"], md["value"], md["direction"]) == ("comparable", 0.0, "equal")

    for section, snap_ref, extra, col in (
        ("resources", week_res["meta"]["snapshot_ref"], {"grain": "week"}, "变化日峰占用比例（%）"),
        ("resource-days", week_day_doc["meta"]["snapshot_ref"], {"grain": "week", "resource_ref": m1_ref}, "变化时段占用比例（%）"),
    ):
        csv_resp = client.get(
            BASE + "/runs/" + run_ref + "/decision/export",
            query_string={**base_q, **extra, "snapshot_ref": snap_ref, "section": section, "format": "csv"},
        )
        assert csv_resp.status_code == 200, csv_resp.get_json()
        exported = next(r for r in csv.DictReader(io.StringIO(csv_resp.data.decode("utf-8-sig"))) if r["资源永久编号"] == m1_ref)
        assert exported[col] == "0"


def test_r21_a2_single_side_outside_calendar_hours_exact_across_views_and_csv(candidate_case):
    """R21-A2：单侧班内占用 5.7h、安排跨度 6.1h（跨 24 分钟午休非工作时段）时，
    outside_calendar_hours 在窗口行、汇总、热格、逐日、单格与 CSV 中均为精确 0.4，绝不出现 0.39999999999999947。"""
    case = candidate_case
    cal = CalendarAdmin(case.conn)
    context = work_calendar_normalization_context(case.conn)
    split_periods = [{"start": "08:00", "end": "12:00", "day_offset": 0}, {"start": "12:24", "end": "16:24", "day_offset": 0}]
    cal.repo.upsert_many([
        cal.build_work_calendar_from_payload({"date": DAY, "periods": split_periods, "efficiency": 1, "allow_normal": "yes", "allow_urgent": "yes"}, context=context),
    ])
    cal.operator_calendar_repo.upsert_many([
        cal.build_operator_calendar_from_payload({"operator_id": "O1", "date": DAY, "periods": split_periods, "efficiency": 1, "allow_normal": "yes", "allow_urgent": "yes"}, context=context),
    ])
    case.conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_hours=5.7, setup_hours=0 WHERE id=?", (case.op_id,))
    case.conn.commit()

    run_ref, refs = compute(case, case.settings("B1", start_date=DAY, end_date=DAY))
    client, _ = api(case)
    m1_ref = case.ref("machine", "M1")
    base_q = {
        "range_start": DAY + "T00:00:00",
        "range_end": "2026-09-10T00:00:00",
        "selected_candidate_ref": refs[0],
        "reference_candidate_ref": refs[0],
        "resource_kind": "machine",
    }

    res_doc = resource_document(client, run_ref, "resources", **base_q)
    row = row_by_ref(res_doc, m1_ref)
    cell = next(item for item in res_doc["data"]["heatmap"]["items"] if item["resource_ref"] == m1_ref)["cells"][0]
    day_doc = resource_document(client, run_ref, "resource-days", **base_q, resource_ref=m1_ref)
    bucket_doc = resource_document(
        client, run_ref, "resource-days", **base_q, resource_ref=m1_ref,
        bucket_start=day_doc["data"]["items"][0]["start"], bucket_end=day_doc["data"]["items"][0]["end"],
    )
    for side in (
        row["after"],
        res_doc["data"]["summary"]["after"],
        cell["after"],
        day_doc["data"]["summary"]["after"],
        day_doc["data"]["items"][0]["after"],
        bucket_doc["data"]["items"][0]["after"],
    ):
        assert side["occupied_hours"] == 5.7 and side["span_occupied_hours"] == 6.1
        assert side["outside_calendar_hours"] == 0.4 and repr(side["outside_calendar_hours"]) == "0.4"

    for section, snap_ref, extra in (
        ("resources", res_doc["meta"]["snapshot_ref"], {}),
        ("resource-days", day_doc["meta"]["snapshot_ref"], {"resource_ref": m1_ref}),
        ("resource-days", bucket_doc["meta"]["snapshot_ref"], {
            "resource_ref": m1_ref,
            "bucket_start": day_doc["data"]["items"][0]["start"],
            "bucket_end": day_doc["data"]["items"][0]["end"],
        }),
    ):
        csv_resp = client.get(
            BASE + "/runs/" + run_ref + "/decision/export",
            query_string={**base_q, **extra, "snapshot_ref": snap_ref, "section": section, "format": "csv"},
        )
        assert csv_resp.status_code == 200, csv_resp.get_json()
        text = csv_resp.data.decode("utf-8-sig")
        assert "0.39999999999999947" not in text
        exported = next(r for r in csv.DictReader(io.StringIO(text)) if r["资源永久编号"] == m1_ref)
        assert exported["所选安排跨度跨非工作时段（小时）"] == "0.4"


def test_r21_a2_single_side_span_overlap_hours_exact_across_views_and_csv(candidate_case, monkeypatch):
    """R21-A2：同资源两道重叠工序（累计 6.1h、并集 5.7h）经公开 API 读取窗口行、汇总、热格、逐日、单格与 CSV，
    span_overlap_hours（所选保留安排排程冲突额外负荷（小时））均为精确 0.4，绝不出现 0.39999999999999947。"""
    case = candidate_case
    second = case.operation(seq=2)
    case.conn.commit()
    times = {
        case.op_id: (DAY + "T08:00:00", DAY + "T11:06:00"),
        second: (DAY + "T10:42:00", DAY + "T13:42:00"),
    }
    run_ref, refs = representative_archive(
        case,
        monkeypatch,
        case.settings("B1", start_date=DAY, end_date=DAY),
        count=1,
        edits={0: lambda row: row.update(start_time=times[row["op_id"]][0], end_time=times[row["op_id"]][1])},
    )
    client, _ = api(case)
    m1_ref = case.ref("machine", "M1")
    base_q = {
        "range_start": DAY + "T00:00:00",
        "range_end": "2026-09-10T00:00:00",
        "selected_candidate_ref": refs[0],
        "reference_candidate_ref": refs[0],
        "resource_kind": "machine",
    }

    res_doc = resource_document(client, run_ref, "resources", **base_q)
    row = row_by_ref(res_doc, m1_ref)
    cell = next(item for item in res_doc["data"]["heatmap"]["items"] if item["resource_ref"] == m1_ref)["cells"][0]
    day_doc = resource_document(client, run_ref, "resource-days", **base_q, resource_ref=m1_ref)
    bucket_doc = resource_document(
        client, run_ref, "resource-days", **base_q, resource_ref=m1_ref,
        bucket_start=day_doc["data"]["items"][0]["start"], bucket_end=day_doc["data"]["items"][0]["end"],
    )
    for side in (
        row["after"],
        res_doc["data"]["summary"]["after"],
        cell["after"],
        day_doc["data"]["summary"]["after"],
        day_doc["data"]["items"][0]["after"],
        bucket_doc["data"]["items"][0]["after"],
    ):
        assert side["span_summed_hours"] == 6.1 and side["span_occupied_hours"] == 5.7
        assert side["span_overlap_hours"] == 0.4 and repr(side["span_overlap_hours"]) == "0.4"

    for section, snap_ref, extra in (
        ("resources", res_doc["meta"]["snapshot_ref"], {}),
        ("resource-days", day_doc["meta"]["snapshot_ref"], {"resource_ref": m1_ref}),
        ("resource-days", bucket_doc["meta"]["snapshot_ref"], {
            "resource_ref": m1_ref,
            "bucket_start": day_doc["data"]["items"][0]["start"],
            "bucket_end": day_doc["data"]["items"][0]["end"],
        }),
    ):
        csv_resp = client.get(
            BASE + "/runs/" + run_ref + "/decision/export",
            query_string={**base_q, **extra, "snapshot_ref": snap_ref, "section": section, "format": "csv"},
        )
        assert csv_resp.status_code == 200, csv_resp.get_json()
        text = csv_resp.data.decode("utf-8-sig")
        exported = next(r for r in csv.DictReader(io.StringIO(text)) if r["资源永久编号"] == m1_ref)
        assert exported["基准保留安排排程冲突额外负荷（小时）"] == "0.4"
        assert exported["所选保留安排排程冲突额外负荷（小时）"] == "0.4"
        assert exported["变化保留安排排程冲突额外负荷（小时）"] == "0"


def test_resource_endpoints_expose_resource_business_codes_for_same_name_resources(candidate_case):
    """Wave 2：同名设备与同名人员在 resources / resource-days / resource-workspace 均交出 resource_business_codes 且不触碰 saved_run。"""
    from core.services.workbench.run.decision_resources import admit_resource_filters, resource_details, resource_view

    case = candidate_case
    add_pair(case, "M2", "O2")
    case.conn.execute("UPDATE Machines SET name='数控车床' WHERE machine_id IN ('M1','M2')")
    case.conn.execute("UPDATE Operators SET name='张工' WHERE operator_id IN ('O1','O2')")
    case.batch("B2", due_date="2026-09-25")
    case.operation("B2", unit_hours=1.0, machine_id="M2", operator_id="O2")
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2"))
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1_ref, o2_ref = case.ref("operator", "O1"), case.ref("operator", "O2")
    client, _ = api(case)

    base_q = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[0]}
    machines_doc = resource_document(client, run_ref, "resources", **base_q, resource_kind="machine")["data"]
    assert machines_doc["resource_business_codes"][m1_ref] == "M1"
    assert machines_doc["resource_business_codes"][m2_ref] == "M2"

    days_doc = resource_document(
        client, run_ref, "resource-days", **base_q, resource_kind="machine", resource_ref=m1_ref
    )["data"]
    assert days_doc["resource_business_codes"][m1_ref] == "M1"

    ws_doc = resource_document(client, run_ref, "resource-workspace", **base_q, resource_kind="operator")["data"]
    op_codes = ws_doc["resource_result"]["data"]["resource_business_codes"]
    assert op_codes[o1_ref] == "O1" and op_codes[o2_ref] == "O2"

    with CandidateStore(case.conn).snapshot():
        src = DecisionSource(
            CandidateStore(case.conn),
            run_ref,
            admitted_query=admit_decision_query(**base_q),
        )
        admitted = admit_resource_filters("resources", resource_kind="machine")
        filters, view = resource_view(admitted.filters, src.window_bounds)
        res_data = resource_details(src, filters, view, selected_resource=None)
        assert res_data["resource_business_codes"][m1_ref] == "M1"
        assert res_data["resource_business_codes"][m2_ref] == "M2"
        assert src._saved_run is None
