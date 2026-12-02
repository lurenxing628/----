"""Saved runtime requirements and actual type events retain their API provenance."""

import csv
import io
import json
from contextlib import nullcontext
from datetime import datetime

import pytest
from openpyxl import load_workbook

from core.algorithm_contracts.changeover_events import CHANGEOVER_METRIC_VERSION
from core.models.enums import SOURCE_TYPE_LABELS
from core.models.workbench_terms import (
    CHANGEOVER_SIDE_LABELS,
    EFFORT_EVIDENCE_SOURCE_LABELS,
    EFFORT_ROLE_LABELS,
    PREPARATION_ALLOCATION_LABELS,
    SETUP_STATE_LABELS,
)
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_metrics import METRIC_VERSION
from core.services.workbench.facts.export_cells import local_time_text
from core.services.workbench.run.decision_export_cells import STATE_LABELS
from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import BASE, api, compute
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import add_pair, operation_ref
from tests.workbench.run_jobs_support import RUN_NOW
from tests.workbench.run_jobs_support import service as run_service
from tests.workbench.test_material_stage_release import add_requirement
from tests.workbench.test_run_decision_api import decision
from tests.workbench.test_run_decision_impact_api import detail
from web.routes.workbench.preflight import admit_preflight_input_token

DAY = "2026-09-09"
WINDOW = {"range_start": DAY + "T08:00:00", "range_end": DAY + "T16:00:00"}


def run(case, key, settings=None):
    input_ref = case.preflight(settings)
    service = run_service(case.conn)
    preview = service.preview(admit_preflight_input_token(input_ref), now=RUN_NOW)["write_context"]
    assert preview["capabilities"]["scheduling.run"] is True, preview["blocked_reasons"]
    accepted = service.accept(input_ref, preview["write_token"], key)
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    return result["run_ref"], [row["candidate_ref"] for row in result["candidates"]]


def receipt(case, run_ref):
    return json.loads(case.conn.execute("SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (run_ref,)).fetchone()[0])


def by_operation(document):
    return {row["operation_ref"]: row for row in document["data"]["items"]}


def adopt(case, candidate_ref, key):
    adopter = service(case.conn)
    preview = adopter.preview(candidate_ref)
    assert preview["validation"]["can_adopt"] is True, preview
    return adopter.adopt(candidate_ref, preview["write_context"]["write_token"], key, INTENT)["data"]["official_plan"]


def test_real_worker_saves_one_requirement_used_by_all_candidates_and_workspaces(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=6 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=2,unit_hours=0.5 WHERE id=?", (case.op_id,))
    case.conn.commit()
    run_ref, refs = compute(case)
    saved = receipt(case, run_ref)["operation_effort"]
    assert saved["effort_basis"] == "runtime_requirement_v1" and len(saved["items"]) == 1
    item = saved["items"][0]
    ref = operation_ref(case, case.op_id)
    assert item["operation_ref"] == ref and item["quantity_basis"] == "batch" and item["target_quantity"] == 6
    assert (item["setup_standard_hours"], item["processing_standard_hours"], item["required_standard_hours"]) == (2, 3, 5)
    assert item["requirement_role"] == "new_schedule"
    client, _ = api(case)
    query = dict(WINDOW, selected_candidate_ref=refs[0], reference_candidate_ref=refs[0])
    with CandidateStore(case.conn).snapshot():
        source = DecisionSource(CandidateStore(case.conn), run_ref, admitted_query=admit_decision_query(**query))
        for method in (source.operation_arrangements, source.preparation.rows, source.preparation.summary,
                       source.changeovers.events, source.changeovers.metrics):
            assert method("reference") is method(refs[0])
    overview = decision(client, run_ref, **query)["data"]
    assert len(overview["metric_definitions"]) == 52
    definitions = {row["key"]: row for row in overview["metric_definitions"]}
    assert definitions["scheduled_setup_hours"]["label"] == "新安排准备标准工时"
    assert definitions["scheduled_setup_hours"]["improvement"] == "neutral"
    assert definitions["scheduled_setup_hours"]["metric_version"] == METRIC_VERSION
    assert definitions["type_changeover_count"]["label"] == "工种切换次数"
    assert definitions["type_changeover_count"]["metric_version"] == CHANGEOVER_METRIC_VERSION
    assert definitions["changed_machine_count"]["metric_version"] == CHANGEOVER_METRIC_VERSION
    assert definitions["changeover_count"]["label"] == "算法工种切换"
    for candidate in overview["candidates"]:
        assert candidate["metrics"]["scheduled_setup_hours"]["value"] == 2
        assert candidate["metrics"]["scheduled_setup_hours"]["member_unit"] == "operation"
        assert "allocation_groups" not in candidate["coverage"]["preparation"]
        delta = candidate["deltas"]["scheduled_setup_hours"]
        assert delta["value"] == 0 and delta["direction"] == "equal"
    preparation = detail(client, run_ref, "preparation", **query)
    projected = preparation["data"]["items"][0]
    assert projected["operation_ref"] == ref and projected["after"]["allocation_state"] == "new_schedule"
    for field in ("setup_standard_hours", "processing_standard_hours", "required_standard_hours", "target_quantity"):
        assert projected["after"][field] == item[field]
    assert projected["after"]["standard"]["standard_total_hours"] == 5
    assert projected["after"]["evidence_source"]["run_ref"] == run_ref
    operation = detail(client, run_ref, "operations", **query)["data"]["items"][0]
    assert operation["effort"]["standard_total_hours"] == 5
    assert operation["runtime_effort"]["after"]["required_standard_hours"] == 5
    workspace = client.get(BASE + "/candidates/" + refs[0] + "/workspace")
    assert workspace.status_code == 200, workspace.get_json()
    task = workspace.get_json()["data"]["tasks"][0]
    assert (datetime.fromisoformat(task["end"]) - datetime.fromisoformat(task["start"])).total_seconds() / 3600 == 5
    assert task["operation_effort"]["required_standard_hours"] == 5
    case.conn.execute("UPDATE BatchOperations SET setup_hours=9,unit_hours=2 WHERE id=?", (case.op_id,))
    case.conn.commit()
    reread = detail(client, run_ref, "preparation", **dict(query, snapshot_ref=preparation["meta"]["snapshot_ref"]))
    assert reread["data"] == preparation["data"]


def test_unplanned_and_material_deferred_work_remain_neutral(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1,due_date=? WHERE batch_id='B1'", (DAY,))
    case.conn.execute("UPDATE BatchOperations SET setup_hours=2,unit_hours=3 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1, due_date="2026-09-10")
    missing_id = case.operation("B2", setup_hours=3, unit_hours=4)
    case.config(dispatch_mode="batch_order", sort_strategy="due_date_first")
    # Twelve hours of work in one eight-hour shift: the real candidate leaves B2 unplanned.
    run_ref, refs = compute(case, case.settings("B1", "B2", end_date=DAY))
    client, _ = api(case)
    query = dict(WINDOW, selected_candidate_ref=refs[0])
    document = detail(client, run_ref, "preparation", **query)
    row = by_operation(document)[operation_ref(case, missing_id)]
    assert row["after"]["allocation_state"] == "unplanned"
    assert row["after"]["setup_standard_hours"] == 3
    summary = document["data"]["summary"]
    assert "coverage" not in summary
    assert summary["after"]["pending_setup_hours"]["value"] == 5
    assert summary["after"]["scheduled_setup_hours"]["value"] == 2
    assert summary["after"]["unplanned_setup_hours"]["value"] == 3
    assert row["drill"]["selected"]["operation_ref"] == operation_ref(case, missing_id)
    stage_id = case.operation(seq=2, setup_hours=1, unit_hours=0.25)
    case.conn.commit()
    _stage_original_run, stage_original_refs = run(case, "prep-stage-before-material-run")
    adopt(case, stage_original_refs[0], "prep-stage-before-material-adopt")
    add_requirement(case, stage_id, [])
    stage_run, stage_refs = run(case, "prep-material-stage-real", case.settings(material_strategy="stage"))
    stage_query = dict(WINDOW, selected_candidate_ref=stage_refs[0], comparison_mode="admission_official")
    staged = detail(client, stage_run, "preparation", **stage_query)
    deferred = by_operation(staged)[operation_ref(case, stage_id)]["after"]
    assert deferred["allocation_state"] == "deferred"
    assert staged["data"]["summary"]["after"]["deferred_setup_hours"]["value"] is None
    assert deferred["standard"]["setup_standard_hours"] == 1
    stage_delta = staged["data"]["summary"]["deltas"]["scheduled_setup_hours"]
    assert stage_delta["value"] == -1 and stage_delta["state"] == "different_coverage" and stage_delta["direction"] == "neutral"


def test_partial_result_saves_and_reads_back_unplanned_derived_requirement(candidate_case):
    # 没有可用设备的工序不排，结果是 partial，同时保留该工序派生出的准备、加工与所需标准工时。
    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.batch("B2", quantity=2)
    unplanned_id = case.operation("B2", op_type_id="T2", op_type_name="Milling", machine_id=None, operator_id=None,
                                  setup_hours=0.5, unit_hours=1.5)
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2"))
    saved = {item["op_id"]: item for item in receipt(case, run_ref)["operation_effort"]["items"]}[unplanned_id]
    assert saved["target_quantity"] == 2
    assert (saved["setup_standard_hours"], saved["processing_standard_hours"], saved["required_standard_hours"]) == (0.5, 3.0, 3.5)
    client, _ = api(case)
    rows = by_operation(detail(client, run_ref, "preparation", **dict(WINDOW, selected_candidate_ref=refs[0])))
    assert rows[operation_ref(case, case.op_id)]["after"]["allocation_state"] == "new_schedule"
    row = rows[operation_ref(case, unplanned_id)]["after"]
    assert row["allocation_state"] == "unplanned"
    assert (row["setup_standard_hours"], row["processing_standard_hours"], row["required_standard_hours"]) == (0.5, 3.0, 3.5)


def test_preparation_pages_filters_snapshot_and_all_filtered_exports(candidate_case):
    case = candidate_case
    add_pair(case)
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0.2,unit_hours=0.05 WHERE id=?", (case.op_id,))
    ids = [case.op_id]
    for sequence in range(2, 28):
        machine, operator = ("M1", "O1") if sequence <= 25 else ("M2", "O2")
        ids.append(case.operation(seq=sequence, machine_id=machine, operator_id=operator, setup_hours=0.2, unit_hours=0.05))
    case.conn.commit()
    run_ref, refs = compute(case)
    client, _ = api(case)
    query = dict(WINDOW, selected_candidate_ref=refs[0], reference_candidate_ref=refs[0], machine_ref=case.ref("machine", "M1"),
                 sort="after_setup_hours", order="asc")
    task_calls, original_tasks = [], DecisionSource.analysis_tasks

    def count_tasks(self, key):
        task_calls.append(self.computation_key(key))
        return original_tasks(self, key)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(DecisionSource, "analysis_tasks", count_tasks)
        initial = detail(client, run_ref, "preparation", **query)
    assert set(task_calls) <= {refs[0], "reference"}
    token = initial["meta"]["snapshot_ref"]
    page = initial["data"]["page"]
    assert (page["number"], page["size"], page["total"], page["has_more"]) == (1, 20, 25, True)
    following = detail(client, run_ref, "preparation", **dict(query, page=2, snapshot_ref=token))
    wide = detail(client, run_ref, "preparation", **dict(query, size=50, snapshot_ref=token))
    rows = initial["data"]["items"] + following["data"]["items"]
    assert rows == wide["data"]["items"] and len(rows) == 25
    assert [row["operation_ref"] for row in rows] == sorted(row["operation_ref"] for row in rows)
    assert following["data"]["summary"] == initial["data"]["summary"]
    complete_query = {key: value for key, value in query.items() if key != "machine_ref"}
    unfiltered = detail(client, run_ref, "preparation", **complete_query)
    assert unfiltered["data"]["summary"] == initial["data"]["summary"]
    machines = initial["data"]["filter_options"]["machines"]
    assert {row["ref"] for row in machines} == {case.ref("machine", "M1"), case.ref("machine", "M2")}
    path = BASE + "/runs/" + run_ref + "/decision/preparation"
    for change in ({"machine_ref": case.ref("machine", "M2")}, {"allocation_state": "unplanned"}):
        stale = client.get(path, query_string=dict(query, snapshot_ref=token, **change))
        assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"
    export_path = BASE + "/runs/" + run_ref + "/decision/export"
    for fmt in ("csv", "xlsx"):
        response = client.get(export_path, query_string=dict(query, snapshot_ref=token, section="preparation", format=fmt))
        assert response.status_code == 200, response.get_json()
        assert int(response.headers["X-Workbench-Row-Count"]) == 25
        if fmt == "csv":
            exported = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
        else:
            book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=False)
            try:
                iterator = book["准备需求"].iter_rows()
                headers = [cell.value for cell in next(iterator)]
                cells = [dict(zip(headers, row)) for row in iterator]
                exported = [{name: cell.value for name, cell in row.items()} for row in cells]
                for actual, expected in zip(cells, rows):
                    for header, field in (("所选准备标准工时", "setup_standard_hours"), ("所选加工标准工时", "processing_standard_hours"),
                                          ("所选所需标准工时", "required_standard_hours")):
                        assert actual[header].value == pytest.approx(expected["after"][field]) if expected["after"][field] is not None else actual[header].value is None
                        if expected["after"][field] is not None:
                            assert actual[header].data_type == "n" and type(actual[header].value) in (int, float)
                    assert actual["所选执行目标量"].value == 3 and actual["所选执行目标量"].data_type == "n"
                    assert actual["所选归档标准总工时"].value == pytest.approx(0.35)
            finally:
                book.close()
        assert [row["工序永久编号"] for row in exported] == [row["operation_ref"] for row in rows]
        for actual, expected in zip(exported, rows):
            # 单段安排与只存了受理需求设备的工序，设备列仍是那一台设备。
            machine = expected["after"]["machine"]
            assert actual["所选设备编号"] == (machine["ref"] if machine else "" if fmt == "csv" else None)
            # 代号格按各列自己的页面词表写中文。
            for side, label in (("before", "基准"), ("after", "所选")):
                value = expected[side]
                assert (actual[label + "来源"], actual[label + "准备状态"], actual[label + "安排类型"], actual[label + "工序安排状态"],
                        actual[label + "需求来源类型"]) == (
                    SOURCE_TYPE_LABELS[value["source"]], SETUP_STATE_LABELS[value["setup_state"]],
                    EFFORT_ROLE_LABELS[value["requirement_role"]], PREPARATION_ALLOCATION_LABELS[value["allocation_state"]],
                    EFFORT_EVIDENCE_SOURCE_LABELS[value["evidence_source"]["kind"]])
            for header, field in (("所选准备标准工时", "setup_standard_hours"), ("所选加工标准工时", "processing_standard_hours"),
                                  ("所选所需标准工时", "required_standard_hours")):
                value = expected["after"][field]
                if value is None:
                    assert actual[header] == ("" if fmt == "csv" else None)
                else:
                    assert float(actual[header]) == pytest.approx(value)
    response = client.get(export_path, query_string=dict(query, snapshot_ref=token, section="all", filter_section="preparation", format="xlsx"))
    assert response.status_code == 200, response.get_json()
    book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=True)
    try:
        assert book.sheetnames == ["方案总览", "批次影响", "工序变化", "资源影响", "覆盖工序", "准备需求", "工种切换",
                                  "推荐说明", "工序安排", "剩余需求", "共同计算", "目标预算", "进步事件", "搜索动作", "搜索阶段",
                                  "评价范围", "范围成员", "真实桥接", "指标计算方式", "比较范围"]
        expected_changeover_rule = "同一设备上相邻两段非零实占的工种不同，后一段实占开始时间在所选范围内（含开始、不含结束）"
        metric_sheet_rows = list(book["指标计算方式"].iter_rows(values_only=True))
        metric_by_label = {row[0]: dict(zip(metric_sheet_rows[0], row)) for row in metric_sheet_rows[1:]}
        for label in ("工种切换次数", "有切换设备数"):
            assert metric_by_label[label]["范围"] == "后一段实占开始时间在当前范围内的设备工种切换"
            assert metric_by_label[label]["来源"] == "设备工种切换记录"
        scope_notes = {
            row[0]: (row[1] if len(row) > 1 else None)
            for row in book["比较范围"].iter_rows(values_only=True)
        }
        assert scope_notes["工种切换计算方式"] == expected_changeover_rule
        # 筛选条件里所选设备写页面下拉显示的名称。
        machine = next(row for row in machines if row["ref"] == query["machine_ref"])
        assert "设备：" + machine["label"] in scope_notes["筛选条件"].split(" · ")
        assert len(list(book["准备需求"].iter_rows(values_only=True))) - 1 == 25
        assert int(response.headers["X-Workbench-Row-Count"]) == sum(len(list(book[name].iter_rows(values_only=True))) - 1 for name in book.sheetnames[:-2])
    finally:
        book.close()


def test_changeover_machine_options_list_only_machines_holding_machine_time(candidate_case):
    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T3','磨削')")
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','点检台')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T3')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    point_id = case.operation(seq=2, op_type_id="T3", op_type_name="磨削", setup_hours=0, unit_hours=0)
    case.conn.commit()
    run_ref, refs = compute(case)
    lathe, bench = case.ref("machine", "M1"), case.ref("machine", "M2")
    with CandidateStore(case.conn).snapshot():
        point, = [row for row in DecisionSource(CandidateStore(case.conn), run_ref).analysis_tasks(refs[0])
                  if row["operation_ref"] == operation_ref(case, point_id)]
    assert point["machine"]["ref"] == bench and point["start"] == point["end"]
    client, _ = api(case)
    query = dict(WINDOW, selected_candidate_ref=refs[0])
    # A machine holding only a point event takes part in no changeover sequence; requirements may still name it.
    changeovers = detail(client, run_ref, "changeovers", **query)["data"]
    assert [row["ref"] for row in changeovers["filter_options"]["machines"]] == [lathe]
    preparation = detail(client, run_ref, "preparation", **query)["data"]
    assert {lathe, bench} <= {row["ref"] for row in preparation["filter_options"]["machines"]}
    filtered = detail(client, run_ref, "changeovers", **dict(query, machine_ref=bench))["data"]
    assert filtered["items"] == [] and filtered["selected_machine"] == {"ref": bench, "label": "点检台", "kind": "machine"}


def test_changeover_api_keeps_type_identity_points_predecessors_and_partial_overlap(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET op_type_name='车削',setup_hours=1,unit_hours=0 WHERE id=?", (case.op_id,))
    for code in ("T2", "T3"):
        case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES (?,?)", (code, "精车" if code == "T2" else "磨削"))
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1',?)", (code,))
    second_id = case.operation(seq=2, op_type_id="T1", op_type_name="精车", setup_hours=1, unit_hours=0)
    point_id = case.operation(seq=3, op_type_id="T3", op_type_name="磨削", setup_hours=0, unit_hours=0)
    third_id = case.operation(seq=4, op_type_id="T2", op_type_name="精车", setup_hours=1, unit_hours=0)
    case.batch("B2", quantity=1)
    overlap_id = case.operation("B2", seq=1, op_type_id="T2", op_type_name="精车", setup_hours=1, unit_hours=0)
    case.operation("B2", seq=2, op_type_id="T1", op_type_name="车削", setup_hours=1, unit_hours=0)
    case.conn.commit()
    run_ref, refs = compute(case)
    _first_ref, second_ref, third_ref, _point_ref = [
        operation_ref(case, item) for item in (case.op_id, second_id, third_id, point_id)
    ]
    client, _ = api(case)
    query = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[-1], "event_side": "selected",
             "range_start": DAY + "T08:00:00", "range_end": DAY + "T12:00:00"}
    document = detail(client, run_ref, "changeovers", **query)
    assert document["data"]["metric_version"] == CHANGEOVER_METRIC_VERSION
    assert document["data"]["filter_options"]["batches"] == []
    count = document["data"]["summary"]["after"]["type_changeover_count"]
    assert count["value"] == 1 and count["state"] == "complete"
    assert count["metric_version"] == CHANGEOVER_METRIC_VERSION
    assert document["data"]["summary"]["after"]["changed_machine_count"]["value"] == 1
    assert document["data"]["summary"]["after"]["changed_machine_count"]["metric_version"] == CHANGEOVER_METRIC_VERSION
    event, = document["data"]["items"]
    assert (event["previous_operation_ref"], event["next_operation_ref"]) == (second_ref, third_ref)
    assert event["previous"]["type_ref"] == case.ref("op_type", "T1") and event["next"]["type_ref"] == case.ref("op_type", "T2")
    assert event["previous"]["process_label"] == event["next"]["process_label"] == "精车"
    export_path = BASE + "/runs/" + run_ref + "/decision/export"
    for fmt in ("csv", "xlsx"):
        response = client.get(export_path, query_string=dict(query, snapshot_ref=document["meta"]["snapshot_ref"], section="changeovers", format=fmt))
        assert response.status_code == 200, response.get_json()
        assert int(response.headers["X-Workbench-Row-Count"]) == 1
        if fmt == "csv":
            exported = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
        else:
            book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=False)
            try:
                iterator = book["工种切换"].iter_rows()
                headers = [cell.value for cell in next(iterator)]
                cells = [dict(zip(headers, row)) for row in iterator]
                exported = [{name: cell.value for name, cell in row.items()} for row in cells]
                assert cells[0]["设备序列位置"].data_type == "n"
                assert cells[0]["事件编号"].data_type == cells[0]["前序安排永久编号"].data_type == "s"
            finally:
                book.close()
        assert len(exported) == 1
        assert (exported[0]["前序工序永久编号"], exported[0]["后序工序永久编号"]) == (second_ref, third_ref)
        assert (exported[0]["前序安排永久编号"], exported[0]["后序安排永久编号"]) == (event["previous_row_ref"], event["next_row_ref"])
        assert exported[0]["事件编号"] == event["event_ref"] and exported[0]["事件侧"] == CHANGEOVER_SIDE_LABELS[event["event_side"]]
        assert exported[0]["事件状态"] == STATE_LABELS[event["state"]]
        assert tuple(exported[0][header] for header in ("前序开始", "前序结束", "后序开始", "后序结束")) == tuple(
            local_time_text(event[field]) for field in ("previous_start", "previous_end", "next_start", "next_end"))
        assert exported[0]["计算方式"] == "同一设备上相邻两段实占的工种不同，后一段实占开始时间在所选范围内（含开始、不含结束）"
        assert exported[0]["事件指标版本"] == CHANGEOVER_METRIC_VERSION
    for first, last in (("08:00:00", "09:00:00"), ("09:00:00", "10:00:00")):
        empty = detail(client, run_ref, "changeovers", **dict(query, range_start=DAY + "T" + first, range_end=DAY + "T" + last))
        assert empty["data"]["summary"]["after"]["type_changeover_count"]["value"] == 0 and empty["data"]["items"] == []
    narrow_query = dict(query, range_start=DAY + "T10:00:00", range_end=DAY + "T11:00:00")
    narrow = detail(client, run_ref, "changeovers", **narrow_query)
    witness, = narrow["data"]["items"]
    assert witness["event_ref"] == event["event_ref"] and witness["predecessor_outside_window"] is True
    assert witness["drill"]["previous"]["operation_ref"] == second_ref and witness["drill"]["next"]["operation_ref"] == third_ref
    assert witness["drill"]["next"]["candidate_ref"] == refs[0]
    repeated = detail(client, run_ref, "changeovers", **dict(narrow_query, snapshot_ref=narrow["meta"]["snapshot_ref"], size=50))
    assert repeated["data"]["items"] == narrow["data"]["items"]
    stale = client.get(BASE + "/runs/" + run_ref + "/decision/changeovers",
                       query_string=dict(narrow_query, snapshot_ref=narrow["meta"]["snapshot_ref"], event_side="reference"))
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"

    # 真实跨批同机历史实占重叠：采用 B2/B3 正式计划后，两批在 M1 上登记真实重叠完工报工并重排。
    case.batch("B3", quantity=1)
    b3_first = case.operation("B3", seq=1, op_type_id="T2", op_type_name="精车", setup_hours=1, unit_hours=0)
    b3_second = case.operation("B3", seq=2, op_type_id="T1", op_type_name="车削", setup_hours=1, unit_hours=0)
    case.operation("B3", seq=3, op_type_id="T2", op_type_name="精车", setup_hours=1, unit_hours=0)
    case.conn.commit()
    _, both_refs = run(case, "prep-changeover-both-v1", case.settings("B2", "B3"))
    v1 = adopt(case, both_refs[0], "prep-changeover-both-adopt")
    for op_id, start, end in (
        (b3_first, DAY + "T08:00:00", DAY + "T09:00:00"),
        (b3_second, DAY + "T09:00:00", DAY + "T10:00:00"),
        (overlap_id, DAY + "T09:30:00", DAY + "T11:00:00"),
    ):
        reported = case.command(
            "create",
            case.task(v1["version"], op_id),
            case.values(1, actual_start=start, actual_end=end, effective_processing_hours=1),
        )
        assert reported["result"] == "committed", reported
    overlap_run, overlap_refs = run(case, "prep-changeover-real-overlap", case.settings("B2", "B3"))
    overlap_query = {
        "selected_candidate_ref": overlap_refs[0],
        "reference_candidate_ref": overlap_refs[-1],
        "event_side": "selected",
        "range_start": DAY + "T08:00:00",
        "range_end": DAY + "T16:00:00",
    }
    partial = detail(client, overlap_run, "changeovers", **overlap_query)
    count = partial["data"]["summary"]["after"]["type_changeover_count"]
    assert count["value"] is None and count["known_subtotal"] >= 1 and count["state"] == "partial"
    assert any(
        item["overlap"] is True
        and (item["previous_operation_ref"], item["next_operation_ref"])
        == (operation_ref(case, b3_second), operation_ref(case, overlap_id))
        for item in partial["data"]["items"]
    )
