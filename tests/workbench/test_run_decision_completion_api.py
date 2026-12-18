"""Exact candidate completion sets and remaining work retain independent anchors."""

import csv
import io
from contextlib import nullcontext
from types import SimpleNamespace

from openpyxl import load_workbook

from core.models.duration import HOUR_US
from core.models.workbench_terms import PREPARATION_ALLOCATION_LABELS
from core.services.workbench.facts.completion_scope import project_completion_summary
from core.services.workbench.run.decision_completion_queries import (
    completion_batches,
    normalize_completion_filters,
    read_completion_page,
)
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_candidate_support import BASE, api, compute, compute_two_objectives
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import operation_ref
from tests.workbench.test_completion_scope import batch_item
from tests.workbench.test_run_decision_api import decision
from tests.workbench.test_run_decision_impact_api import detail

RUN, FIRST, SECOND = (format(number, "048x") for number in range(1, 4))


def completion_source(deliveries, pending, selected):
    scopes = {key: project_completion_summary(items, pending[key])
              for key, items in deliveries.items()}
    batch_refs = sorted({row["batch_ref"] for items in deliveries.values() for row in items})
    scope = {"run_ref": RUN, "selected_candidate_ref": selected, "comparison_mode": "candidates",
             "reference": {"kind": "candidate", "candidate_ref": FIRST}, "reference_state": "available",
             "range_start": "2026-10-13T08:00:00", "range_end": "2026-10-13T09:00:00",
             "resource_view": "selected_batches", "metric_scope": "full_admission", "time_basis": "factory_local",
             "batch_count": len(batch_refs), "operation_count": len(batch_refs)}
    rows = [{"candidate_ref": key, "label": "候选 " + str(index)} for index, key in enumerate(deliveries, 1)]
    selected_row = next(row for row in rows if row["candidate_ref"] == selected)
    def paged(candidate_ref, *, batch_refs=None, order="asc", offset, limit):
        del order
        allowed = None if batch_refs is None else set(batch_refs)
        filtered = [
            row
            for row in deliveries[candidate_ref]
            if allowed is None or row["batch_ref"] in allowed
        ]
        return filtered[offset:offset + limit], len(filtered)

    source = SimpleNamespace(run={"run_ref": RUN}, scope=scope, batch_refs=batch_refs,
                             baseline={"kind": "candidate", "candidate_ref": FIRST, "state": "available"},
                             selected_ref=selected, selected=selected_row, rows=rows, reference_ref=FIRST,
                             comparison_mode="candidates", resource_view="selected_batches",
                             paged_completion_deliveries=paged)
    source.completion = SimpleNamespace(
        delivery=deliveries.__getitem__, scope=lambda key, coverage=None: scopes[key],
        remaining_batches=lambda key: {row["batch_ref"]: row for row in scopes[key]["remaining_batches"]},
    )
    return source


def test_partial_completion_anchor_and_remaining_export_exclude_arranged_prefixes(candidate_case):
    case = candidate_case
    # Eleven hours of real work in one eight-hour shift: the candidate completes B1 and leaves both B2 operations.
    case.conn.execute("UPDATE Batches SET quantity=1,due_date='2026-09-09' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000,unit_us=10800000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1, due_date="2026-09-10")
    first_b2 = case.operation("B2", unit_us=4 * HOUR_US)
    second_b2 = case.operation("B2", seq=2, unit_us=2 * HOUR_US)
    case.config(dispatch_mode="batch_order", sort_strategy="due_date_first")
    run_ref, refs = compute(case, case.settings("B1", "B2", end_date="2026-09-09"))
    client = api(case)
    anchor = refs[0]
    query = {"selected_candidate_ref": anchor, "reference_candidate_ref": anchor}
    overview = decision(client, run_ref, **query)["data"]
    recommendation = overview["recommendation"]
    assert recommendation["candidate_ref"] == recommendation["viewed_candidate_ref"] == anchor
    assert "completion_groups" not in overview
    batch_refs = {code: case.ref("batch", code) for code in ("B1", "B2")}
    remaining_refs = {operation_ref(case, op) for op in (first_b2, second_b2)}
    op_refs = remaining_refs | {operation_ref(case, case.op_id)}
    # 工序安排的锚点就是所看的候选（selected_candidate_ref），不再有独立的锚点参数。
    all_batches = detail(client, run_ref, "completion-batches", **query)
    data = all_batches["data"]
    assert data["candidate"]["candidate_ref"] == anchor
    assert data["scope"]["selected_candidate_ref"] == anchor
    assert data["source"]["role"] == "completion_anchor"
    assert data["source"]["grain"] == "full_admission_per_candidate_batch" and data["source"]["available"] is True
    token = all_batches["meta"]["snapshot_ref"]
    assert data["filters"] == {"section": "completion-batches", "completion_filter": "all", "sort": "batch_id", "order": "asc"}
    retired = client.get(BASE + "/runs/" + run_ref + "/decision/completion-batches",
                         query_string=dict(query, completion_candidate_ref=anchor))
    assert retired.status_code == 422 and retired.get_json()["error"]["code"] == "invalid_input"
    assert {row["batch_ref"] for row in data["items"]} == set(batch_refs.values())
    complete = detail(client, run_ref, "completion-batches", **dict(query, completion_filter="complete"))["data"]
    unfinished = detail(client, run_ref, "completion-batches", **dict(query, completion_filter="unfinished"))["data"]
    assert [row["batch_ref"] for row in complete["items"]] == [batch_refs["B1"]]
    assert complete["items"][0]["remaining_drill"] is None
    assert [row["batch_ref"] for row in unfinished["items"]] == [batch_refs["B2"]]
    item = unfinished["items"][0]
    assert item["completion_state"] == "incomplete" and item["schedule_complete"] is False
    assert item["unplanned_operation_count"] == item["remaining_work"]["operation_count"] == 2
    assert item["deferred_operation_count"] == 0
    assert item["remaining_drill"]["candidate_ref"] == anchor
    assert item["remaining_drill"]["detail_query"]["work_scope"] == "remaining"
    assert item["remaining_drill"]["detail_query"]["batch_ref"] == batch_refs["B2"]
    assert unfinished["summary"] == complete["summary"] == data["summary"]
    changed = client.get(BASE + "/runs/" + run_ref + "/decision/completion-batches",
                         query_string=dict(query, completion_filter="unfinished", snapshot_ref=token))
    assert changed.status_code == 409 and changed.get_json()["error"]["code"] == "snapshot_stale"
    drill = recommendation["completion_scope"]["drill"]
    assert drill["candidate_ref"] == anchor and drill["detail_query"]["work_scope"] == "remaining"
    full = detail(client, run_ref, "preparation", **query)["data"]
    remaining = detail(client, run_ref, "preparation", **dict(query, work_scope="remaining"))
    assert {row["operation_ref"] for row in full["items"]} == op_refs and full["page"]["total"] == 3
    assert {row["operation_ref"] for row in remaining["data"]["items"]} == remaining_refs
    assert remaining["data"]["page"]["total"] == 2 and remaining["data"]["summary"] == full["summary"]
    hours = {row["operation_ref"]: row["after"]["required_standard_hours"] for row in remaining["data"]["items"]}
    assert all(row["after"]["allocation_state"] == "unplanned" for row in remaining["data"]["items"])
    assert hours == {operation_ref(case, first_b2): 4, operation_ref(case, second_b2): 2}
    empty = detail(client, run_ref, "preparation", **dict(query, work_scope="remaining", batch_ref=batch_refs["B1"]))
    assert empty["data"]["items"] == [] and empty["data"]["page"]["total"] == 0
    empty = detail(client, run_ref, "preparation", **dict(query, work_scope="remaining", allocation_state="new_schedule"))
    assert empty["data"]["items"] == [] and empty["data"]["page"]["total"] == 0
    intersected = detail(client, run_ref, "preparation", **dict(query, work_scope="remaining", allocation_state="unplanned",
                                                               batch_ref=batch_refs["B2"], machine_ref=case.ref("machine", "M1")))
    assert intersected["data"]["items"] == remaining["data"]["items"]
    export_query = dict(query, work_scope="remaining", snapshot_ref=remaining["meta"]["snapshot_ref"], section="preparation")
    for fmt in ("csv", "xlsx"):
        response = client.get(BASE + "/runs/" + run_ref + "/decision/export", query_string=dict(export_query, format=fmt))
        assert response.status_code == 200, response.get_json()
        assert response.headers["X-Workbench-Snapshot-Ref"] == remaining["meta"]["snapshot_ref"]
        assert int(response.headers["X-Workbench-Row-Count"]) == 2
        if fmt == "csv":
            records = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
            assert {row["工序永久编号"]: float(row["所选所需标准工时"]) for row in records} == hours
            assert all(row["所选工序安排状态"] == PREPARATION_ALLOCATION_LABELS["unplanned"] for row in records)
        else:
            book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=False)
            try:
                rows = list(book["准备需求"].iter_rows())
                assert len(rows) == 3
                headers = [cell.value for cell in rows[0]]
                cells = [dict(zip(headers, row)) for row in rows[1:]]
                assert {row["工序永久编号"].value: row["所选所需标准工时"].value for row in cells} == hours
                assert all(row["所选所需标准工时"].data_type == "n" for row in cells)
            finally:
                book.close()
    stale = client.get(BASE + "/runs/" + run_ref + "/decision/preparation",
                       query_string=dict(query, snapshot_ref=remaining["meta"]["snapshot_ref"], work_scope="all"))
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"


def test_completion_batches_api_paginates_all_members_under_one_snapshot(candidate_case):
    case = candidate_case
    # 两张真实代表方案（交期与切换的取舍）带 23 个小批次：完成度分页跨两页，换一张代表方案的续读票被拒。
    fillers = [f"F{index:02d}" for index in range(1, 24)]
    for code in fillers:
        case.batch(code)
        case.operation(code, unit_us=HOUR_US // 20)
    case.conn.commit()
    run_ref, refs = compute_two_objectives(case, *fillers)
    codes = ["B1", "B2", "B3", "B4", *fillers]
    client = api(case)
    query = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[-2],
             "completion_filter": "complete", "sort": "batch_id", "order": "asc"}
    first = detail(client, run_ref, "completion-batches", **query)
    token = first["meta"]["snapshot_ref"]
    second = detail(client, run_ref, "completion-batches", **dict(query, page=2, snapshot_ref=token))
    wide = detail(client, run_ref, "completion-batches", **dict(query, size=50, snapshot_ref=token))
    one, two, all_rows = (response["data"] for response in (first, second, wide))
    assert second["meta"]["snapshot_ref"] == wide["meta"]["snapshot_ref"] == token
    assert one["items"] + two["items"] == all_rows["items"]
    assert one["page"] == {"number": 1, "size": 20, "total": 27, "pages": 2, "has_more": True}
    assert two["page"] == {"number": 2, "size": 20, "total": 27, "pages": 2, "has_more": False}
    assert len(two["items"]) == 7 and all_rows["page"]["has_more"] is False
    expected = sorted((code, case.ref("batch", code)) for code in codes)
    assert [(row["batch_label"], row["batch_ref"]) for row in all_rows["items"]] == expected
    desc_rows = detail(client, run_ref, "completion-batches", **{**query, "order": "desc", "size": 50})["data"]["items"]
    assert [(row["batch_label"], row["batch_ref"]) for row in desc_rows] == list(reversed(expected))
    assert len(all_rows["items"]) == len({row["batch_ref"] for row in all_rows["items"]}) == 27
    assert all_rows["scope"]["selected_candidate_ref"] == all_rows["candidate"]["candidate_ref"] == refs[0]
    assert all(row["completion_state"] == "complete" and row["remaining_work"]["operation_count"] == 0
               and row["remaining_drill"] is None for row in all_rows["items"])
    assert all_rows["summary"]["complete_batch_count"] == 27
    assert one["summary"] == two["summary"] == all_rows["summary"]
    beyond = detail(client, run_ref, "completion-batches", **dict(query, page=3, snapshot_ref=token))["data"]
    assert beyond["items"] == [] and beyond["page"]["total"] == 27 and beyond["page"]["has_more"] is False
    empty = detail(client, run_ref, "completion-batches", **dict(query, completion_filter="unfinished"))["data"]
    assert empty["items"] == [] and empty["page"]["total"] == 0 and empty["page"]["has_more"] is False
    assert empty["filters"]["completion_filter"] == "unfinished" and empty["summary"] == all_rows["summary"]
    path = BASE + "/runs/" + run_ref + "/decision/completion-batches"
    for changed in ({"order": "desc"}, {"completion_filter": "unfinished"}, {"selected_candidate_ref": refs[1]}):
        rejected = client.get(path, query_string=dict(query, snapshot_ref=token, **changed))
        assert rejected.status_code == 409 and rejected.get_json()["error"]["code"] == "snapshot_stale"
    rejected = client.get(path, query_string=dict(query, sort="sequence", snapshot_ref=token))
    assert rejected.status_code == 422 and rejected.get_json()["error"]["code"] == "invalid_input"


def test_unknown_arranged_batch_has_no_invented_remaining_work():
    ref = format(101, "048x")
    unknown = [batch_item(ref, batch_issues=("no_admission_baseline",))]
    deliveries, pending = {FIRST: unknown, SECOND: unknown}, {FIRST: [], SECOND: []}
    source, filters = completion_source(deliveries, pending, FIRST), normalize_completion_filters(completion_filter="unknown")
    known = completion_batches(source, filters, read_completion_page(source, filters))
    assert known["source"]["available"] is True and known["page"]["total"] == 1
    item = known["items"][0]
    assert item["completion_state"] == "unknown" and item["schedule_complete"] is False
    assert item["scheduled_operation_count"] == 1 and item["remaining_work"]["operation_count"] == 0
    assert item["remaining_drill"] is None and "no_admission_baseline" in item["issues"]
    assert known["summary"]["unknown_batch_count"] == 1 and known["summary"]["remaining_work"]["operation_count"] == 0


def test_completion_batches_distinguishes_closed_out_batches_and_supports_closed_out_filter(candidate_case):
    from datetime import datetime

    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service

    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()

    adopter = service(case.conn)
    _, v1_cands = compute(case, case.settings("B1", "B2", start_date="2026-09-09"))
    v1 = adopter.adopt(v1_cands[0], preview(case, v1_cands[0]), "completion-closeout-v1", INTENT)["data"]["official_plan"]
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2.0),
    )

    accepted = case.accept(key="completion-closeout-run-02", settings=case.settings("B1", "B2", start_date="2026-09-10"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result is not None
    run_ref = result["run_ref"]
    anchor = result["candidates"][0]["candidate_ref"]
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")

    client = api(case)
    query = {"selected_candidate_ref": anchor, "comparison_mode": "admission_official"}
    all_data = detail(client, run_ref, "completion-batches", **query)["data"]
    assert all_data["summary"]["complete_batch_count"] == 1
    assert all_data["summary"]["closed_out_batch_count"] == 1
    assert all_data["summary"]["incomplete_batch_count"] == 0

    complete_only = detail(client, run_ref, "completion-batches", **dict(query, completion_filter="complete"))["data"]
    assert [row["batch_ref"] for row in complete_only["items"]] == [b2_ref]
    assert complete_only["items"][0]["delivery_source"] == "planned"

    closed_only = detail(client, run_ref, "completion-batches", **dict(query, completion_filter="closed_out"))["data"]
    assert [row["batch_ref"] for row in closed_only["items"]] == [b1_ref]
    assert closed_only["items"][0]["delivery_source"] == "closed_out_actual"
    assert closed_only["items"][0]["scheduled_operation_count"] == 0

    unfinished = detail(client, run_ref, "completion-batches", **dict(query, completion_filter="unfinished"))["data"]
    assert unfinished["items"] == []
