"""Saved runtime requirements and actual type events retain their API provenance."""

import csv
import io
import json
from contextlib import nullcontext
from datetime import datetime

import pytest
from openpyxl import load_workbook

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.enums import SOURCE_TYPE_LABELS
from core.models.workbench_changeover import CHANGEOVER_METRIC_VERSION
from core.models.workbench_decision_history import admit_history_query
from core.models.workbench_run_candidate import RunCandidateReadScope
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
from core.services.workbench.history.metrics import materialize_history_metrics, project_history_metrics
from core.services.workbench.history.reading import HistoryReader
from core.services.workbench.history_entries.catalog import read_history_snapshot_context
from core.services.workbench.run.candidate_comparison import read_candidate_comparison
from core.services.workbench.run.decision_export_cells import STATE_LABELS
from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.field_workspace_support import FieldAPI
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import BASE, api, compute, compute_two_objectives, read
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import FIRST_READ, add_pair, operation_ref
from tests.workbench.run_jobs_support import RUN_NOW
from tests.workbench.run_jobs_support import service as run_service
from tests.workbench.test_material_stage_release import add_requirement
from tests.workbench.test_run_decision_api import decision
from tests.workbench.test_run_decision_impact_api import detail
from tests.workbench.trial_adoption_support import service as trial_adoption
from tests.workbench.trial_support import create, written_scenario
from tests.workbench.trial_support import service as trial_service
from tests.workbench.trial_support import trial_case as trial_case
from web.routes.workbench.preflight import admit_preflight_input_token

DAY = "2026-09-09"
WINDOW = {"range_start": DAY + "T08:00:00", "range_end": DAY + "T16:00:00"}


def run(case, key, settings=None):
    input_ref = case.preflight(settings)
    service = run_service(case.conn)
    preview = service.preview(admit_preflight_input_token(input_ref), now=RUN_NOW)["write_context"]
    assert preview["capabilities"]["scheduling.run"] is True, preview["blocked_reasons"]
    accepted = service.accept(input_ref, preview["write_token"], key)
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000,unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    run_ref, refs = compute(case)
    saved = receipt(case, run_ref)["operation_effort"]
    assert saved["effort_basis"] == "runtime_requirement_v1"
    assert set(saved["by_candidate"]) == set(refs)
    assert len(saved["by_candidate"][refs[0]]) == 1
    item = saved["by_candidate"][refs[0]][0]
    ref = operation_ref(case, case.op_id)
    assert item["operation_ref"] == ref and item["quantity_basis"] == "batch" and item["target_quantity"] == 6
    assert (item["setup_standard_us"], item["processing_standard_us"], item["required_standard_us"]) == (
        2 * HOUR_US, 3 * HOUR_US, 5 * HOUR_US)
    assert item["requirement_role"] == "new_schedule"
    client = api(case)
    query = dict(WINDOW, selected_candidate_ref=refs[0], reference_candidate_ref=refs[0])
    with CandidateStore(case.conn).snapshot():
        source = DecisionSource(CandidateStore(case.conn), run_ref, admitted_query=admit_decision_query(**query))
        for method in (source.operation_arrangements, source.preparation.rows, source.preparation.summary):
            assert method("reference") is method(refs[0])
        source.materialize_changeovers(refs[0])
    for method in (source.changeovers.events, source.changeovers.metrics):
        assert method("reference") is method(refs[0])
    overview = decision(client, run_ref, **query)["data"]
    assert len(overview["metric_definitions"]) == 54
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
    assert (projected["after"]["setup_standard_hours"], projected["after"]["processing_standard_hours"],
            projected["after"]["required_standard_hours"], projected["after"]["target_quantity"]) == (2, 3, 5, item["target_quantity"])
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=32400000000,unit_us=7200000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    reread = detail(client, run_ref, "preparation", **dict(query, snapshot_ref=preparation["meta"]["snapshot_ref"]))
    assert reread["data"] == preparation["data"]


def test_preparation_summary_differences_are_the_overview_differences_with_the_missing_reason(candidate_case):
    """R15-A4：首次排产没有正式计划时，准备汇总的八项差值就是决策总览所选候选的同一组差值（``metric_delta``）：
    基准侧没有可用需求，差值保留这一侧的原因与两侧各自的状态，不只剩一个没有原因的“资料待确认”。"""
    case = candidate_case
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000,unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    run_ref, refs = compute(case)
    client = api(case)
    query = dict(WINDOW, selected_candidate_ref=refs[0], comparison_mode="admission_official")
    candidate, = [row for row in decision(client, run_ref, **query)["data"]["candidates"] if row["candidate_ref"] == refs[0]]
    deltas = detail(client, run_ref, "preparation", **query)["data"]["summary"]["deltas"]
    assert len(deltas) == 8 and deltas == {key: candidate["deltas"][key] for key in deltas}
    scheduled = deltas["scheduled_setup_hours"]
    assert (scheduled["state"], scheduled["value"], scheduled["reason"]["code"]) == ("unavailable", None, "reference_required")
    assert (scheduled["reference_state"], scheduled["selected_state"]) == ("unavailable", "complete")


def test_unplanned_and_material_deferred_work_remain_neutral(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1,due_date=? WHERE batch_id='B1'", (DAY,))
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000,unit_us=10800000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1, due_date="2026-09-10")
    missing_id = case.operation("B2", setup_us=3 * HOUR_US, unit_us=4 * HOUR_US)
    case.config(dispatch_mode="batch_order", sort_strategy="due_date_first")
    # Twelve hours of work in one eight-hour shift: the real candidate leaves B2 unplanned.
    run_ref, refs = compute(case, case.settings("B1", "B2", end_date=DAY))
    client = api(case)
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
    stage_id = case.operation(seq=2, setup_us=HOUR_US, unit_us=HOUR_US // 4)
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
    # 排产窗口容量不足导致工序未排入，结果是 partial，同时保留该工序派生出的准备、加工与所需标准工时。
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1, priority='urgent' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=21600000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=2, priority="normal")
    unplanned_id = case.operation("B2", op_type_id="T1", op_type_name="Turning", machine_id="M1", operator_id="O1",
                                  setup_us=HOUR_US // 2, unit_us=3 * HOUR_US // 2)
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-09"))
    saved = {item["op_id"]: item for item in receipt(case, run_ref)["operation_effort"]["by_candidate"][refs[0]]}[unplanned_id]
    assert saved["target_quantity"] == 2
    assert (saved["setup_standard_us"], saved["processing_standard_us"], saved["required_standard_us"]) == (
        HOUR_US // 2, 3 * HOUR_US, 7 * HOUR_US // 2)
    client = api(case)
    rows = by_operation(detail(client, run_ref, "preparation", **dict(WINDOW, selected_candidate_ref=refs[0])))
    assert rows[operation_ref(case, case.op_id)]["after"]["allocation_state"] == "new_schedule"
    row = rows[operation_ref(case, unplanned_id)]["after"]
    assert row["allocation_state"] == "unplanned"
    assert (row["setup_standard_hours"], row["processing_standard_hours"], row["required_standard_hours"]) == (0.5, 3.0, 3.5)


def test_preparation_pages_filters_snapshot_and_all_filtered_exports(candidate_case):
    case = candidate_case
    add_pair(case)
    case.conn.execute("UPDATE BatchOperations SET setup_us=720000000,unit_us=180000000 WHERE id=?", (case.op_id,))
    ids = [case.op_id]
    for sequence in range(2, 28):
        machine, operator = ("M1", "O1") if sequence <= 25 else ("M2", "O2")
        ids.append(case.operation(seq=sequence, machine_id=machine, operator_id=operator, setup_us=HOUR_US // 5, unit_us=HOUR_US // 20))
    case.conn.commit()
    run_ref, refs = compute(case)
    client = api(case)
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
                                  "推荐说明", "工序安排", "剩余需求", "共同计算", "目标预算", "进步事件", "搜索阶段",
                                  "评价范围", "范围成员", "指标计算方式", "比较范围"]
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
    point_id = case.operation(seq=2, op_type_id="T3", op_type_name="磨削", setup_us=0, unit_us=0)
    case.conn.commit()
    run_ref, refs = compute(case)
    lathe, bench = case.ref("machine", "M1"), case.ref("machine", "M2")
    with CandidateStore(case.conn).snapshot():
        point, = [row for row in DecisionSource(CandidateStore(case.conn), run_ref).analysis_tasks(refs[0])
                  if row["operation_ref"] == operation_ref(case, point_id)]
    assert point["machine"]["ref"] == bench and point["start"] == point["end"]
    client = api(case)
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
    case.conn.execute("UPDATE BatchOperations SET op_type_name='车削',setup_us=3600000000,unit_us=0 WHERE id=?", (case.op_id,))
    for code in ("T2", "T3"):
        case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES (?,?)", (code, "精车" if code == "T2" else "磨削"))
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1',?)", (code,))
    second_id = case.operation(seq=2, op_type_id="T1", op_type_name="精车", setup_us=HOUR_US, unit_us=0)
    point_id = case.operation(seq=3, op_type_id="T3", op_type_name="磨削", setup_us=0, unit_us=0)
    third_id = case.operation(seq=4, op_type_id="T2", op_type_name="精车", setup_us=HOUR_US, unit_us=0)
    case.batch("B2", quantity=1)
    overlap_id = case.operation("B2", seq=1, op_type_id="T2", op_type_name="精车", setup_us=HOUR_US, unit_us=0)
    case.operation("B2", seq=2, op_type_id="T1", op_type_name="车削", setup_us=HOUR_US, unit_us=0)
    case.conn.commit()
    run_ref, refs = compute(case)
    _first_ref, second_ref, third_ref, _point_ref = [
        operation_ref(case, item) for item in (case.op_id, second_id, third_id, point_id)
    ]
    client = api(case)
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
        assert exported[0]["记录类型"] == "工种切换"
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
    b3_first = case.operation("B3", seq=1, op_type_id="T2", op_type_name="精车", setup_us=HOUR_US, unit_us=0)
    b3_second = case.operation("B3", seq=2, op_type_id="T1", op_type_name="车削", setup_us=HOUR_US, unit_us=0)
    case.operation("B3", seq=3, op_type_id="T2", op_type_name="精车", setup_us=HOUR_US, unit_us=0)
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
    # 摘要里的这次设备重叠带设备与两端各自的实际起止。
    conflict, = [
        item for item in partial["data"]["summary"]["after"]["issues"]
        if item["code"] == "arrangement_conflict"
        and (item["previous_operation_ref"], item["next_operation_ref"])
        == (operation_ref(case, b3_second), operation_ref(case, overlap_id))
    ]
    assert conflict["machine_ref"] == case.ref("machine", "M1")
    assert tuple(conflict[side + "_" + field] for side in ("previous", "next") for field in ("start", "end")) == (
        DAY + "T09:00:00", DAY + "T10:00:00", DAY + "T09:30:00", DAY + "T11:00:00")
    overlap_export_path = BASE + "/runs/" + overlap_run + "/decision/export"
    for fmt in ("csv", "xlsx"):
        resp = client.get(
            overlap_export_path,
            query_string=dict(overlap_query, snapshot_ref=partial["meta"]["snapshot_ref"], section="changeovers", format=fmt),
        )
        assert resp.status_code == 200, resp.get_json()
        if fmt == "csv":
            rows = list(csv.DictReader(io.StringIO(resp.data.decode("utf-8-sig"))))
        else:
            book = load_workbook(io.BytesIO(resp.data), read_only=True, data_only=True)
            try:
                iterator = book["工种切换"].iter_rows(values_only=True)
                headers = next(iterator)
                rows = [dict(zip(headers, r)) for r in iterator]
            finally:
                book.close()
        assert int(resp.headers["X-Workbench-Row-Count"]) == len(rows)
        event_rows = [r for r in rows if r["记录类型"] == "工种切换"]
        diag_rows = [r for r in rows if r["记录类型"] == "安排重叠诊断"]
        assert len(event_rows) == len(partial["data"]["items"]) >= 1
        assert any(
            (r["前序工序永久编号"], r["后序工序永久编号"]) == (operation_ref(case, b3_second), operation_ref(case, overlap_id))
            and (r["前序批次编号"], r["后序批次编号"]) == ("B3", "B2")
            and (r["前序开始"], r["前序结束"], r["后序开始"], r["后序结束"]) == (
                DAY + " 09:00:00", DAY + " 10:00:00", DAY + " 09:30:00", DAY + " 11:00:00")
            and r["前后安排重叠"] == "是" and r["设备安排冲突"] == "是"
            for r in diag_rows
        ), diag_rows


def test_closed_out_actuals_without_candidate_rows_precede_candidate_changeovers_in_every_entry(candidate_case):
    """B1 两道内制工序 09-09 在 M1 报完（车削 08-09、铣削 09-10）、整批结案，09-10 起的这次排产只给 B2 车削排程行。候选侧的
    默认窗预存、自定义窗重算、另一候选作参照与看板比较，都把 B1 铣削的完工实绩当作 B2 车削的前序计入这次切换：前序没有安排编号、
    不能定位，事件编号写 actual:<前序工序>，导出的前序安排列留空。两段纯历史实绩之间（车削→铣削）不计切换，两道无行工序的第 0 段
    不误报冲突；排产时的正式计划只看它自己的安排，不混入发布后才报完的实绩。"""
    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    milling_id = case.operation(seq=2, op_type_id="T2", op_type_name="Milling")
    case.batch("B2", due_date="2026-09-20")
    b2_id = case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    _, v1_refs = run(case, "closed-out-changeover-v1", case.settings("B1", "B2"))
    v1 = adopt(case, v1_refs[0], "closed-out-changeover-adopt")
    for op_id, start, end in ((case.op_id, "08:00:00", "09:00:00"), (milling_id, "09:00:00", "10:00:00")):
        reported = case.command("create", case.task(v1["version"], op_id), case.values(
            3, actual_start=DAY + "T" + start, actual_end=DAY + "T" + end, effective_processing_hours=1))
        assert reported["result"] == "committed", reported
    run_ref, refs = run(case, "closed-out-changeover-run", case.settings("B1", "B2", start_date="2026-09-10"))
    selected, m1 = refs[0], case.ref("machine", "M1")
    milling_ref, b2_ref = operation_ref(case, milling_id), operation_ref(case, b2_id)
    client = api(case)
    official = {"selected_candidate_ref": selected, "comparison_mode": "admission_official"}
    custom = {"range_start": DAY + "T00:00:00", "range_end": "2026-09-20T00:00:00"}
    previous = {"operation_ref": milling_ref, "batch_ref": case.ref("batch", "B1"), "batch_label": "B1",
                "process_label": "Milling", "type_ref": case.ref("op_type", "T2"), "type_label": "Milling"}

    def check(event, side):
        assert (event["previous_operation_ref"], event["previous_row_ref"], event["previous_segment_index"]) == (
            milling_ref, None, 0)
        assert event["next_operation_ref"] == b2_ref and event["previous"] == previous
        assert event["event_ref"] == ":".join((side, m1, "actual:" + milling_ref, "0", event["next_row_ref"], ""))
        assert event["drill"]["previous"] is None and event["drill"]["next"]["operation_ref"] == b2_ref

    default_doc = detail(client, run_ref, "changeovers", **official)
    two_day = {"range_start": DAY + "T00:00:00", "range_end": "2026-09-11T00:00:00"}
    two_day_doc = detail(client, run_ref, "changeovers", **official, **two_day)
    custom_doc = detail(client, run_ref, "changeovers", **official, **custom)
    for document, outside in ((default_doc, True), (two_day_doc, False), (custom_doc, False)):
        after = document["data"]["summary"]["after"]
        assert after["type_changeover_count"]["value"] == 1
        assert (after["state"], after["conflict_count"]) == ("complete", 0)
        event, = [item for item in document["data"]["items"] if item["event_side"] == "selected"]
        check(event, "selected")
        assert event["predecessor_outside_window"] is outside
    # 算法归档换型与设备/人员忙时同口径：窗前结案实绩仅作换型左邻（1 次），不计入本卡忙时（各 3.0h）且不触发 unproven。
    store = CandidateStore(case.conn)
    for ref in refs:
        algo_metrics = store.candidate(ref)["artifact"]["metrics"]
        assert algo_metrics["changeover_count"] == 1
        assert algo_metrics["machine_busy_hours_total"] == pytest.approx(3.0)
        assert algo_metrics["operator_busy_hours_total"] == pytest.approx(3.0)
        assert (algo_metrics["machine_used_count"], algo_metrics["operator_used_count"]) == (1, 1)
    overview_doc = decision(client, run_ref, **official)["data"]
    selected_card = next(row for row in overview_doc["candidates"] if row["candidate_ref"] == selected)
    assert selected_card["metrics"]["type_changeover_count"]["value"] == 1
    assert all(selected_card["metrics"][key + "_occupied_hours"]["value"] == pytest.approx(3.0) for key in ("machine", "operator"))
    # 自定义窗覆盖 09-09：正式参照的事件都来自 v1 自己的排程行，B1 发布后才报完的实绩不进来，也就不与 v1 的安排重叠。
    before = custom_doc["data"]["summary"]["before"]
    reference = [item for item in custom_doc["data"]["items"] if item["event_side"] == "reference"]
    assert (before["state"], before["conflict_count"]) == ("complete", 0)
    assert before["type_changeover_count"]["value"] == len(reference)
    assert all(item["previous_row_ref"] is not None for item in reference)

    peer = detail(client, run_ref, "changeovers", selected_candidate_ref=selected, reference_candidate_ref=refs[-1],
                  comparison_mode="candidates", event_side="reference")
    peer_event, = peer["data"]["items"]
    check(peer_event, "reference")

    exported = client.get(BASE + "/runs/" + run_ref + "/decision/export", query_string=dict(
        official, snapshot_ref=default_doc["meta"]["snapshot_ref"], section="changeovers", format="csv"))
    assert exported.status_code == 200, exported.get_json()
    event, = [item for item in default_doc["data"]["items"] if item["event_side"] == "selected"]
    row, = [row for row in csv.DictReader(io.StringIO(exported.data.decode("utf-8-sig"))) if row["事件编号"] == event["event_ref"]]
    assert (row["前序工序永久编号"], row["前序安排永久编号"]) == (milling_ref, "")

    dashboard, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(selected, **custom), **FIRST_READ)
    assert dashboard["summary"]["after"]["changeovers"]["value"] == 1
    assert dashboard["summary"]["before"]["changeovers"]["value"] == before["type_changeover_count"]["value"]

    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(store, run_ref, admitted_query=admit_decision_query(**official))
        for key in ("reference", selected):
            source.materialize_changeovers(key)
    # 两侧的扫描在读快照外一次交给内核。
    assert source.changeovers.metrics(selected)["type_changeover_count"]["value"] == 1
    assert source.changeovers.public_summary()["after"]["type_changeover_count"]["value"] == 1
    # 默认窗现算扫描不取预存摘要，交出它咨询过的窗前结案实绩（B1 铣削 09-09 09:00–10:00）。
    assert (m1, milling_ref, datetime(2026, 9, 9, 9), datetime(2026, 9, 9, 10)) in source.changeovers.scan(selected).consulted_keys

    # 采用这份候选后，正式时间线历史的工种切换同样计入这次切换；前序是候选没有排程行的结案实绩，出处是候选保存的占用。
    adopter = service(case.conn)
    checked = adopter.preview(selected)
    assert checked["validation"]["can_adopt"] is True and checked["validation"]["issues"] == [], checked
    adopted = adopter.adopt(selected, checked["write_context"]["write_token"], "closed-out-changeover-run-adopt", INTENT)
    assert adopted["result"] == "committed", adopted
    count = _official_history_changeovers(case, "adoption:" + adopted["receipt_ref"], custom)
    assert (count["value"], count["state"], count["source"]["path"]) == (1, "complete", "occupancy_json")


def test_two_real_candidates_compared_both_ways_precede_their_own_rows_with_one_unarranged_actual(candidate_case):
    """B0 的磨削 09-08 在 M1 报齐完工（B0 只在上一版正式计划里，不属于这次排产所选批次），之后的真实搜索给 B1–B4 出两个
    不同代表方案。两个候选都没有 B0 的排程行，但运行归档的执行快照里有这段完工实绩，所以候选互比时两侧各自把它当作自己
    M1 首段安排的前序计入一次切换：前序没有安排编号、不能定位，下钻只指向这一侧候选自己的后序安排。A 对 B 与 B 对 A
    在默认窗口和自定义窗口下摘要两侧对调。"""
    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T3','Grinding')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T3')")
    case.batch("B0", quantity=1, due_date="2026-09-08")
    grinding_id = case.operation("B0", op_type_id="T3", op_type_name="Grinding", unit_us=HOUR_US)
    case.conn.commit()
    _, prior_refs = run(case, "two-way-unarranged-prior-run", case.settings("B0", start_date="2026-09-08"))
    prior = adopt(case, prior_refs[0], "two-way-unarranged-prior-adopt")
    reported = case.command("create", case.task(prior["version"], grinding_id), case.values(
        1, actual_start="2026-09-08T08:00:00", actual_end="2026-09-08T09:00:00", effective_processing_hours=1))
    assert reported["result"] == "committed", reported
    run_ref, refs = compute_two_objectives(case)
    first, second = refs
    client = api(case)
    m1, grinding_ref = case.ref("machine", "M1"), operation_ref(case, grinding_id)
    grinding = {"operation_ref": grinding_ref, "row_ref": None, "process_type_ref": case.ref("op_type", "T3")}

    sequences = {}
    for ref in refs:
        workspace = read(client, "/candidates/" + ref + "/workspace")["data"]
        assert workspace["tasks_complete"] is True and workspace["task_count"] == 4
        sequences[ref] = sorted((task for task in workspace["tasks"] if task["machine"]["ref"] == m1), key=lambda task: task["start"])
        # 候选没有 B0 的排程行：B0 只以运行归档里的完工实绩出现。
        assert len(sequences[ref]) == 4 and grinding_ref not in {task["operation_ref"] for task in sequences[ref]}
    # 两份真实方案在 M1 上的工序顺序不同；首段安排各是本侧自己的一行，两侧互相顶替时前序事件的后序安排就对不上。
    assert [task["operation_ref"] for task in sequences[first]] != [task["operation_ref"] for task in sequences[second]]

    # 默认窗是这次排产的 09-09 至 09-25；自定义窗盖住 09-08 的完工实绩，并截在 09-09 中午。
    windows = (("default", ("2026-09-09T00:00:00", "2026-09-26T00:00:00")),
               ("custom", ("2026-09-08T00:00:00", "2026-09-09T12:00:00")))

    def expected(ref, bounds):
        # 这一侧在 M1 上的完整实占序列以 B0 完工实绩开头；相邻两段工种不同、后一段开始在窗内的计一次切换。
        chain = [grinding] + sequences[ref]
        return sorted((previous["operation_ref"], previous["row_ref"], following["operation_ref"], following["row_ref"])
                      for previous, following in zip(chain, chain[1:])
                      if previous["process_type_ref"] != following["process_type_ref"]
                      and bounds[0] <= following["start"] < bounds[1])

    # 交期优先的方案多一次内部切换（compute_two_objectives），两侧都再加上 B0 完工实绩之后的那一次。
    assert sorted(len(expected(ref, windows[0][1])) for ref in refs) == [2, 3]
    assert sorted(len(expected(ref, windows[1][1])) for ref in refs) == [1, 2]
    grinding_labels = {"operation_ref": grinding_ref, "batch_ref": case.ref("batch", "B0"), "batch_label": "B0",
                       "process_label": "Grinding", "type_ref": case.ref("op_type", "T3"), "type_label": "Grinding"}
    documents = {}
    for selected, reference in ((first, second), (second, first)):
        for name, bounds in windows:
            query = {} if name == "default" else {"range_start": bounds[0], "range_end": bounds[1]}
            data = detail(client, run_ref, "changeovers", selected_candidate_ref=selected,
                          reference_candidate_ref=reference, comparison_mode="candidates", **query)["data"]
            documents[selected, name] = data
            assert (data["scope"]["selected_candidate_ref"], data["scope"]["reference"]) == (
                selected, {"candidate_ref": reference, "kind": "candidate"})
            assert (data["scope"]["range_start"], data["scope"]["range_end"]) == bounds
            for side, owner, summary_side in (("selected", selected, "after"), ("reference", reference, "before")):
                items = [item for item in data["items"] if item["event_side"] == side]
                assert sorted((item["previous_operation_ref"], item["previous_row_ref"], item["next_operation_ref"],
                               item["next_row_ref"]) for item in items) == expected(owner, bounds)
                count = data["summary"][summary_side]["type_changeover_count"]
                assert (count["value"], count["state"]) == (len(items), "complete")
                for item in items:
                    assert item["machine_ref"] == m1
                    assert (item["drill"]["next"]["candidate_ref"], item["drill"]["next"]["reference_candidate_ref"]) == (owner, reference)
                    assert item["drill"]["next"]["operation_ref"] == item["next_operation_ref"]
                    if item["previous_row_ref"] is not None:
                        assert item["drill"]["previous"]["candidate_ref"] == owner
                        assert item["drill"]["previous"]["operation_ref"] == item["previous_operation_ref"]
                unarranged, = [item for item in items if item["previous_row_ref"] is None]
                head = sequences[owner][0]
                assert (unarranged["previous_operation_ref"], unarranged["previous_segment_index"]) == (grinding_ref, 0)
                assert (unarranged["next_operation_ref"], unarranged["next_row_ref"]) == (head["operation_ref"], head["row_ref"])
                assert unarranged["previous"] == grinding_labels
                assert unarranged["event_ref"] == ":".join((side, m1, "actual:" + grinding_ref, "0", head["row_ref"], ""))
                assert unarranged["drill"]["previous"] is None
                assert unarranged["predecessor_outside_window"] is (name == "default")
    for name, bounds in windows:
        forward, backward = documents[first, name]["summary"], documents[second, name]["summary"]
        assert (forward["before"], forward["after"]) == (backward["after"], backward["before"])
        ahead, behind = forward["deltas"]["type_changeover_count"], backward["deltas"]["type_changeover_count"]
        counts = (len(expected(first, bounds)), len(expected(second, bounds)))
        assert (ahead["selected_value"], ahead["reference_value"]) == (behind["reference_value"], behind["selected_value"]) == counts
        if name == "default":
            assert (ahead["state"], behind["state"]) == ("comparable", "comparable")
            assert ahead["value"] == -behind["value"] == counts[0] - counts[1]
        else:
            # 自定义窗里两侧计入的后序工序不同（各自 09-09 中午前开工的安排），两侧次数不直接相减。
            assert (ahead["state"], ahead["value"]) == (behind["state"], behind["value"]) == ("different_coverage", None)


def _milling_then_turning(side, previous_ref, next_ref, next_row_ref):
    """One side's only counted switch: the completed milling no row holds (its first segment) precedes the turning
    row ``next_row_ref``."""
    [event] = side["events"]
    assert (side["count"], side["state"], side["conflict_count"]) == (1, "complete", 0)
    assert (event["previous_operation_ref"], event["previous_row_ref"], event["previous_segment_index"]) == (
        previous_ref, None, 0)
    assert (event["next_operation_ref"], event["next_row_ref"]) == (next_ref, next_row_ref)
    assert (event["previous_type"], event["next_type"]) == ("Milling", "Turning")


def _trial_history_changeovers(case, scenario_ref, key, window):
    """Adopt the saved scenario and read the official timeline's changeover count in ``window`` for that adoption."""
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(scenario_ref)
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    adopted = adopter.adopt(scenario_ref, checked["write_context"]["write_token"], key, INTENT)
    assert adopted["result"] == "committed", adopted
    return _official_history_changeovers(case, "adoption:" + adopted["receipt_ref"], window)


def _official_history_changeovers(case, entry_ref, window):
    """The official timeline's changeover count in ``window`` for the adoption ``entry_ref``: read under one
    transaction, projected after it, where the kernel scans."""
    with TransactionManager(case.conn).transaction():
        _, _, anchors = read_history_snapshot_context(
            case.conn, admit_history_query({"timeline": "official"}, strict_json=True)[0], [entry_ref])
        history_query, common_window = admit_history_query(
            {"metric_keys": ["type_changeover_count"], **window}, strict_json=True)
        reader = HistoryReader(case.conn, common_window=common_window)
        materialize_history_metrics(reader, anchors[entry_ref], history_query)
    return project_history_metrics(reader, anchors[entry_ref], history_query)["metrics"]["type_changeover_count"]


def test_trial_from_a_candidate_counts_the_unarranged_predecessors_its_decision_counts(candidate_case):
    """B1 两道内制工序 09-09 在 M1 报完（车削 08-09、铣削 09-10）、整批结案，09-10 起的排产只给 B2 车削排程行。候选决策、
    从这个候选零改动建试调的原安排与当前两侧、重读草稿、保存返回、重开方案与正式采用后同窗历史都是同一次切换：B1 铣削的完工
    实绩是 B2 车削的前序；两段纯历史实绩之间（车削→铣削）不计。原安排侧读候选运行归档的实绩，当前侧读草稿准入的执行快照。"""
    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    milling_id = case.operation(seq=2, op_type_id="T2", op_type_name="Milling")
    case.batch("B2", due_date="2026-09-20")
    b2_id = case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    _, v1_refs = run(case, "trial-unarranged-v1", case.settings("B1", "B2"))
    v1 = adopt(case, v1_refs[0], "trial-unarranged-adopt")
    for op_id, start, end in ((case.op_id, "08:00:00", "09:00:00"), (milling_id, "09:00:00", "10:00:00")):
        reported = case.command("create", case.task(v1["version"], op_id), case.values(
            3, actual_start=DAY + "T" + start, actual_end=DAY + "T" + end, effective_processing_hours=1))
        assert reported["result"] == "committed", reported
    run_ref, refs = run(case, "trial-unarranged-run", case.settings("B1", "B2", start_date="2026-09-10"))
    selected = refs[0]
    milling_ref, b2_ref = operation_ref(case, milling_id), operation_ref(case, b2_id)
    window = {"range_start": DAY + "T00:00:00", "range_end": "2026-09-20T00:00:00"}
    client = api(case)
    decided = detail(client, run_ref, "changeovers", selected_candidate_ref=selected,
                     comparison_mode="admission_official", **window)
    assert decided["data"]["summary"]["after"]["type_changeover_count"]["value"] == 1

    draft = create(case, {"base": {"candidate_ref": selected}}, key="trial-unarranged-create")
    [task] = draft["tasks"]
    assert task["operation_ref"] == b2_ref and draft["validation"]["issues"] == [], draft["validation"]
    common = draft["comparison"]["changeover_common"]
    _milling_then_turning(common["before"], milling_ref, b2_ref, task["source_row_ref"])
    _milling_then_turning(common["after"], milling_ref, b2_ref, task["row_ref"])
    assert draft["comparison"]["changeovers"] == 1
    saved = written_scenario(trial_service(case.conn), trial_service(case.conn).save(draft["draft_ref"], {"name": "Unarranged predecessors"},
                                          draft["write_context"]["write_token"], "trial-unarranged-save"))
    common = saved["comparison"]["changeover_common"]
    _milling_then_turning(common["before"], milling_ref, b2_ref, task["source_row_ref"])
    _milling_then_turning(common["after"], milling_ref, b2_ref, saved["tasks"][0]["row_ref"])
    assert saved["comparison"]["changeovers"] == 1
    count = _trial_history_changeovers(case, saved["scenario_ref"], "trial-unarranged-adopt-scenario", window)
    assert (count["value"], count["state"], count["source"]["path"]) == (1, "complete", "head.admission.execution")


def test_closed_out_actual_preceding_completed_seed_counts_in_algorithm_decision_and_trial(candidate_case):
    """A6 跨段换型回归：M1 上 09-08 已结案 B1 铣削(08-09) 与 09-09 已结案 B1 车削(08-09) 构成纯历史切换（不计）；
    随后 09-09 执行 B2 铣削(09-10)、B2 车削(10-11) 并作为完工种子进入候选，09-10 续排 B2 车削(3h)。
    算法归档、两日/三日决策明细与同序列试调两侧均稳定为 2 次切换，仅 09-10 窄窗明细为 0，且忙时(5.0h)与资源使用数(1,1)未被结案背景抬高。"""
    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.conn.execute("UPDATE BatchOperations SET op_type_id='T2', op_type_name='Milling' WHERE id=?", (case.op_id,))
    b1_turning = case.operation("B1", seq=2, op_type_id="T1", op_type_name="Turning", unit_us=HOUR_US)
    case.batch("B2", due_date="2026-09-20")
    b2_milling = case.operation("B2", seq=1, op_type_id="T2", op_type_name="Milling", unit_us=HOUR_US)
    b2_turning_done = case.operation("B2", seq=2, op_type_id="T1", op_type_name="Turning", unit_us=HOUR_US)
    case.operation("B2", seq=3, op_type_id="T1", op_type_name="Turning", unit_us=HOUR_US)
    case.conn.commit()

    _, v1_refs = run(case, "a6-cross-seg-v1-run", case.settings("B1", "B2", start_date="2026-09-08"))
    v1 = adopt(case, v1_refs[0], "a6-cross-seg-v1-adopt")
    field_api = FieldAPI(case)
    for op_id, day, start, end in (
        (case.op_id, "2026-09-08", "08:00:00", "09:00:00"),
        (b1_turning, DAY, "08:00:00", "09:00:00"),
        (b2_milling, DAY, "09:00:00", "10:00:00"),
        (b2_turning_done, DAY, "10:00:00", "11:00:00"),
    ):
        reported = field_api.create(
            case.values(3, actual_start=day + "T" + start, actual_end=day + "T" + end, effective_processing_hours=1),
            task={"task_ref": case.task(v1["version"], op_id), "plan_ref": v1["plan_ref"]},
        )
        assert reported["result"] == "committed", reported

    run_ref, refs = run(case, "a6-cross-seg-v2-run", case.settings("B1", "B2", start_date="2026-09-10"))
    assert len(refs) >= 2
    selected = refs[0]
    b1_turning_ref = operation_ref(case, b1_turning)
    b2_milling_ref = operation_ref(case, b2_milling)
    b2_turning_done_ref = operation_ref(case, b2_turning_done)
    expected_pairs = [(b1_turning_ref, b2_milling_ref), (b2_milling_ref, b2_turning_done_ref)]

    store = CandidateStore(case.conn)
    for ref in refs:
        algo_metrics = store.candidate(ref)["artifact"]["metrics"]
        assert algo_metrics["changeover_count"] == 2
        assert algo_metrics["machine_busy_hours_total"] == pytest.approx(5.0)
        assert algo_metrics["operator_busy_hours_total"] == pytest.approx(5.0)
        assert (algo_metrics["machine_used_count"], algo_metrics["operator_used_count"]) == (1, 1)

    client = api(case)
    official = {"selected_candidate_ref": selected, "comparison_mode": "admission_official"}
    for bounds in (
        {"range_start": DAY + "T00:00:00", "range_end": "2026-09-11T00:00:00"},
        {"range_start": "2026-09-08T00:00:00", "range_end": "2026-09-11T00:00:00"},
    ):
        doc = detail(client, run_ref, "changeovers", **official, **bounds)["data"]
        after = doc["summary"]["after"]
        assert after["type_changeover_count"]["value"] == 2
        assert (after["state"], after["conflict_count"]) == ("complete", 0)
        selected_items = [item for item in doc["items"] if item["event_side"] == "selected"]
        assert [(item["previous_operation_ref"], item["next_operation_ref"]) for item in selected_items] == expected_pairs
        assert selected_items[0]["previous_row_ref"] is None and selected_items[1]["previous_row_ref"] is not None

    next_day = detail(
        client,
        run_ref,
        "changeovers",
        **official,
        range_start="2026-09-10T00:00:00",
        range_end="2026-09-11T00:00:00",
    )["data"]
    assert next_day["summary"]["after"]["type_changeover_count"]["value"] == 0
    assert (next_day["summary"]["after"]["state"], next_day["summary"]["after"]["conflict_count"]) == ("complete", 0)
    assert [item for item in next_day["items"] if item["event_side"] == "selected"] == []

    draft = create(case, {"base": {"candidate_ref": selected}}, key="a6-cross-seg-trial-create")
    assert draft["validation"]["issues"] == [], draft["validation"]
    assert draft["comparison"]["changeovers"] == 2
    common = draft["comparison"]["changeover_common"]
    for side_name in ("before", "after"):
        side = common[side_name]
        assert (side["count"], side["state"], side["conflict_count"]) == (2, "complete", 0)
        assert [(ev["previous_operation_ref"], ev["next_operation_ref"]) for ev in side["events"]] == expected_pairs
        assert side["events"][0]["previous_row_ref"] is None and side["events"][1]["previous_row_ref"] is not None


def test_completed_work_outside_the_trial_and_its_chassis_precedes_its_current_side(candidate_case):
    """B1 一道铣削 09-09 08:00-09:00 在 M1 报完，随 v2（09-10 起只排 B2）结案退出在用底盘。之后从 09-09 起只勾 B2 排产：
    B1 不是这次来源的成员，也不在底盘里，它的完工只因伸进来源窗口而进了建稿准入的执行范围，建稿时绑定的现场捕获里没有它的
    工序行。首屏建稿、重读草稿、保存返回、重开方案与正式采用后同窗历史的当前侧都把它当作 B2 车削的前序计一次切换。"""
    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.conn.execute("UPDATE BatchOperations SET op_type_id='T2', op_type_name='Milling' WHERE id=?", (case.op_id,))
    case.batch("B2", due_date="2026-09-20")
    b2_id = case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    _, v1_refs = run(case, "outside-actual-v1", case.settings("B1", "B2"))
    v1 = adopt(case, v1_refs[0], "outside-actual-v1-adopt")
    reported = case.command("create", case.task(v1["version"], case.op_id), case.values(
        3, actual_start=DAY + "T08:00:00", actual_end=DAY + "T09:00:00", effective_processing_hours=1))
    assert reported["result"] == "committed", reported
    _, v2_refs = run(case, "outside-actual-v2", case.settings("B2", start_date="2026-09-10"))
    adopt(case, v2_refs[0], "outside-actual-v2-adopt")
    _, refs = run(case, "outside-actual-run", case.settings("B2", start_date=DAY))
    b1_ref, b2_ref = operation_ref(case, case.op_id), operation_ref(case, b2_id)
    window = {"range_start": DAY + "T00:00:00", "range_end": "2026-09-20T00:00:00"}

    draft = create(case, {"base": {"candidate_ref": refs[0]}}, key="outside-actual-create")
    [task] = draft["tasks"]
    assert task["operation_ref"] == b2_ref and draft["validation"]["issues"] == [], draft["validation"]
    _milling_then_turning(draft["comparison"]["changeover_common"]["after"], b1_ref, b2_ref, task["row_ref"])
    assert draft["comparison"]["changeovers"] == 1
    saved = written_scenario(trial_service(case.conn), trial_service(case.conn).save(draft["draft_ref"], {"name": "Outside actual"},
                                          draft["write_context"]["write_token"], "outside-actual-save"))
    _milling_then_turning(saved["comparison"]["changeover_common"]["after"], b1_ref, b2_ref,
                          saved["tasks"][0]["row_ref"])
    assert saved["comparison"]["changeovers"] == 1
    count = _trial_history_changeovers(case, saved["scenario_ref"], "outside-actual-adopt-scenario", window)
    assert (count["value"], count["state"], count["source"]["path"]) == (1, "complete", "head.admission.execution")


def test_official_seed_published_after_its_reports_shows_its_frozen_machine_names_on_the_original_side(trial_case):
    """正式计划来源：B1 车削 09-09 先在 M1 报 08-09、再在 M2 报 09-11 后完工，之后发布的 v2 才把它作执行种子行保留，冻结分段
    取这两段真实报工与发布时的设备名；同版 B2 铣削排在 M2 的 08-09。发布后把 M2 改名再建试调：两侧都只有 M2 上铣削→车削第 2
    段这一次切换，原安排侧显示 v2 冻结分段记下的名称，当前试调侧显示建稿准入时的新名称。"""
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T2')")
    case.batch("B2")
    milling = case.operation("B2", op_type_id="T2", op_type_name="Milling", unit_us=HOUR_US // 3)
    case.plan(1, [case.op_id], start=DAY + "T08:00:00", end=DAY + "T11:00:00")
    m2 = case.ref("machine", "M2")
    for quantity, start, end, resources in (
            (1, "08:00:00", "09:00:00", {}),
            (2, "09:00:00", "11:00:00", {"actual_machine_ref": m2, "actual_operator_ref": case.ref("operator", "O2")})):
        reported = case.command("create", case.task(1, case.op_id), case.values(
            quantity, actual_start=DAY + "T" + start, actual_end=DAY + "T" + end, effective_processing_hours=quantity,
            **resources))
        assert reported["result"] == "committed", reported
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "basis_kind": "execution_seed",
         "start_time": DAY + "T08:00:00", "end_time": DAY + "T11:00:00"},
        {"op_id": milling, "machine_id": "M2", "operator_id": "O2",
         "start_time": DAY + "T08:00:00", "end_time": DAY + "T09:00:00"},
    ])
    case.conn.execute("UPDATE Machines SET name='Lathe 2 at draft' WHERE machine_id='M2'")
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(2)}}, key="frozen-seed-names-create")
    seed_ref, milling_ref = operation_ref(case, case.op_id), operation_ref(case, milling)
    common = draft["comparison"]["changeover_common"]
    for side, name in (("before", "Lathe 2"), ("after", "Lathe 2 at draft")):
        assert [(event["machine_ref"], event["previous_operation_ref"], event["next_operation_ref"],
                 event["next_segment_index"], event["machine_label"]) for event in common[side]["events"]] == [
            (m2, milling_ref, seed_ref, 1, name)], side


def test_strategy_cards_persist_independent_per_candidate_operation_effort(candidate_case):
    """B5-C6 + R4 A4：老批 B1、B2 各 4 小时，插特急 R1 4 小时 -> C 复用 B 时三卡 A/B/C 新安排加工工时为 4/8/8 小时，
    A 卡 B2 保持 (baseline_fill, retained)，C←B 的 B1 保持 (baseline_fill, retained)、B2 为 (none, new_schedule)。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1, due_date='2026-09-20' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=14400000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1, due_date="2026-09-20")
    op_b2 = case.operation("B2", setup_us=0, unit_us=4 * HOUR_US)
    case.conn.commit()
    _, v1_refs = run(case, "effort-per-card-v1", case.settings("B1", "B2"))
    adopt(case, v1_refs[0], "effort-per-card-adopt-v1")

    # 插入特急 R1（4 小时，交期紧迫，必须挤掉 B2 让位，B1 仍可保留）
    case.batch("R1", quantity=1, priority="critical", due_date=DAY)
    case.operation("R1", setup_us=0, unit_us=4 * HOUR_US)
    case.conn.commit()
    run_ref, refs = run(case, "effort-per-card-v2", case.settings("B1", "B2", "R1"))
    client = api(case)
    overview = decision(client, run_ref, selected_candidate_ref=refs[0], comparison_mode="admission_official")["data"]
    by_role = {row["strategy_role"]: row for row in overview["candidates"]}
    assert set(by_role) == {"insert_only", "rush_minimal_shift", "global_reoptimize"}
    assert overview["selection_basis"]["strategy_cards"]["global_reoptimize"]["reused_from_role"] == "rush_minimal_shift"
    assert by_role["insert_only"]["metrics"]["scheduled_processing_hours"]["value"] == 4.0
    assert by_role["rush_minimal_shift"]["metrics"]["scheduled_processing_hours"]["value"] == 8.0
    assert by_role["global_reoptimize"]["metrics"]["scheduled_processing_hours"]["value"] == 8.0

    # A 卡的 B2 与 C←B 的 B1/B2 在候选工作区和准备明细里各自保持一致的保留与分配状态
    b1_ref, b2_ref = operation_ref(case, case.op_id), operation_ref(case, op_b2)
    ws_a = {t["operation_ref"]: t for t in client.get(BASE + "/candidates/" + by_role["insert_only"]["candidate_ref"] + "/workspace").get_json()["data"]["tasks"]}
    ws_c = {t["operation_ref"]: t for t in client.get(BASE + "/candidates/" + by_role["global_reoptimize"]["candidate_ref"] + "/workspace").get_json()["data"]["tasks"]}
    assert (ws_a[b2_ref]["retention_reason"], ws_a[b2_ref]["operation_effort"]["allocation_state"]) == ("baseline_fill", "retained")
    assert (ws_c[b1_ref]["retention_reason"], ws_c[b1_ref]["operation_effort"]["allocation_state"]) == ("baseline_fill", "retained")
    assert (ws_c[b2_ref]["retention_reason"], ws_c[b2_ref]["operation_effort"]["allocation_state"]) == ("none", "new_schedule")

    # 决策明细按 selected_ref / reference_ref 各读自己的逐卡账
    prep_a_vs_c = by_operation(detail(
        client, run_ref, "preparation",
        selected_candidate_ref=by_role["insert_only"]["candidate_ref"],
        reference_candidate_ref=by_role["global_reoptimize"]["candidate_ref"],
    ))
    assert prep_a_vs_c[b2_ref]["after"]["allocation_state"] == "retained"
    assert prep_a_vs_c[b2_ref]["before"]["allocation_state"] == "new_schedule"
    assert prep_a_vs_c[b1_ref]["before"]["allocation_state"] == "retained"


def test_changeover_export_includes_same_type_overlap_diagnostics_with_zero_events(candidate_case, monkeypatch):
    """同工种历史重叠产生 0 条工种切换事件时，换型专项 CSV/XLSX 与整份 all XLSX 均通过“记录类型=安排重叠诊断”完整导出双端重叠证据，并严格服从 event_side 与 machine_ref 筛选。
    单侧筛选的换型专项导出只扫筛选的那一侧：换型帧只交一侧的安排。"""
    from core.infrastructure.kernel_session import KernelSession
    from core.infrastructure.wire_codec import BIT_CHANGEOVERS

    case = candidate_case
    add_pair(case)
    case.conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET op_type_name='车削',setup_us=3600000000,unit_us=0 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1)
    b2_op = case.operation("B2", seq=1, op_type_id="T1", op_type_name="车削", machine_id="M1", operator_id="O1", setup_us=HOUR_US, unit_us=0)
    case.batch("B3", quantity=1)
    case.operation("B3", seq=1, op_type_id="T1", op_type_name="车削", machine_id="M2", operator_id="O2", setup_us=HOUR_US, unit_us=0)
    case.conn.commit()
    _, v1_refs = run(case, "same-type-overlap-v1", case.settings("B1", "B2", "B3"))
    v1 = adopt(case, v1_refs[0], "same-type-overlap-adopt")
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1_ref = case.ref("operator", "O1")
    for op_id, start, end in (
        (case.op_id, DAY + "T08:00:00", DAY + "T09:30:00"),
        (b2_op, DAY + "T09:00:15", DAY + "T10:30:00"),
    ):
        reported = case.command(
            "create",
            case.task(v1["version"], op_id),
            case.values(
                1,
                actual_start=start,
                actual_end=end,
                effective_processing_hours=1,
                actual_machine_ref=m1_ref,
                actual_operator_ref=o1_ref,
            ),
        )
        assert reported["result"] == "committed", reported
    run_ref, refs = run(case, "same-type-overlap-v2", case.settings("B1", "B2", "B3"))
    client = api(case)
    b1_op_ref, b2_op_ref = operation_ref(case, case.op_id), operation_ref(case, b2_op)
    query = {
        "selected_candidate_ref": refs[0],
        "comparison_mode": "admission_official",
        "event_side": "selected",
        "range_start": DAY + "T08:00:00",
        "range_end": DAY + "T16:00:00",
    }
    doc = detail(client, run_ref, "changeovers", **query)
    assert doc["data"]["items"] == []
    assert doc["data"]["summary"]["after"]["conflict_count"] == 1
    assert doc["data"]["summary"]["before"]["conflict_count"] == 0
    changeover_sources = []
    project = KernelSession.project

    def observed(session, request):
        if request.output_mask == BIT_CHANGEOVERS:
            changeover_sources.append(len(request.chg_sources))
        return project(session, request)

    monkeypatch.setattr(KernelSession, "project", observed)

    export_path = BASE + "/runs/" + run_ref + "/decision/export"
    for fmt in ("csv", "xlsx"):
        changeover_sources.clear()
        resp = client.get(
            export_path,
            query_string=dict(query, snapshot_ref=doc["meta"]["snapshot_ref"], section="changeovers", format=fmt),
        )
        assert resp.status_code == 200, resp.get_json()
        assert changeover_sources == [1], fmt
        assert int(resp.headers["X-Workbench-Row-Count"]) == 1
        if fmt == "csv":
            rows = list(csv.DictReader(io.StringIO(resp.data.decode("utf-8-sig"))))
        else:
            book = load_workbook(io.BytesIO(resp.data), read_only=True, data_only=True)
            try:
                assert book.sheetnames == ["工种切换", "指标计算方式", "比较范围"]
                iterator = book["工种切换"].iter_rows(values_only=True)
                headers = next(iterator)
                rows = [dict(zip(headers, r)) for r in iterator]
            finally:
                book.close()
        assert len(rows) == 1
        diag = rows[0]
        empty = "" if fmt == "csv" else None
        assert diag["记录类型"] == "安排重叠诊断"
        assert diag["事件编号"] == empty and diag["设备序列位置"] == empty
        assert diag["事件侧"] == CHANGEOVER_SIDE_LABELS["selected"]
        assert diag["设备永久编号"] == m1_ref
        assert (diag["前序工序永久编号"], diag["后序工序永久编号"]) == (b1_op_ref, b2_op_ref)
        assert (diag["前序批次编号"], diag["后序批次编号"]) == ("B1", "B2")
        assert (diag["前序工序名称"], diag["后序工序名称"]) == ("车削", "车削")
        assert (diag["前序工种名称"], diag["后序工种名称"]) == ("Turning", "Turning")
        assert (diag["前序开始"], diag["前序结束"], diag["后序开始"], diag["后序结束"]) == (
            DAY + " 08:00:00", DAY + " 09:30:00", DAY + " 09:00:15", DAY + " 10:30:00")
        assert diag["前后安排重叠"] == "是" and diag["设备安排冲突"] == "是" and diag["事件状态"] == "部分"

    # 整份 all XLSX 保持原有工作表集合不变，且“工种切换”工作表带出同工种重叠诊断行。
    all_resp = client.get(
        export_path,
        query_string=dict(query, snapshot_ref=doc["meta"]["snapshot_ref"], section="all", filter_section="changeovers", format="xlsx"),
    )
    assert all_resp.status_code == 200, all_resp.get_json()
    book = load_workbook(io.BytesIO(all_resp.data), read_only=True, data_only=True)
    try:
        assert book.sheetnames == ["方案总览", "批次影响", "工序变化", "资源影响", "覆盖工序", "准备需求", "工种切换",
                                   "推荐说明", "工序安排", "剩余需求", "共同计算", "目标预算", "进步事件", "搜索阶段",
                                   "评价范围", "范围成员", "指标计算方式", "比较范围"]
        iterator = book["工种切换"].iter_rows(values_only=True)
        headers = next(iterator)
        all_co_rows = [dict(zip(headers, r)) for r in iterator]
        assert len(all_co_rows) == 1 and all_co_rows[0]["记录类型"] == "安排重叠诊断"
    finally:
        book.close()

    # 筛选另一台无重叠的设备 M2，或筛选无重叠的基准侧（reference），均严格导出 0 行。
    for extra in ({"machine_ref": m2_ref}, {"event_side": "reference"}):
        sub_query = dict(query, **extra)
        sub_doc = detail(client, run_ref, "changeovers", **sub_query)
        changeover_sources.clear()
        sub_resp = client.get(
            export_path,
            query_string=dict(sub_query, snapshot_ref=sub_doc["meta"]["snapshot_ref"], section="changeovers", format="csv"),
        )
        assert sub_resp.status_code == 200, sub_resp.get_json()
        assert changeover_sources == [1], extra
        assert int(sub_resp.headers["X-Workbench-Row-Count"]) == 0
        assert list(csv.DictReader(io.StringIO(sub_resp.data.decode("utf-8-sig")))) == []


def test_preparation_and_changeovers_expose_resource_business_codes_for_same_name_machines(candidate_case):
    """Wave 2：同名设备在 /decision/preparation 与 /decision/changeovers 顶层均交出 resource_business_codes 且不触碰 saved_run。"""
    from core.services.workbench.run.decision_preparation_queries import (
        admit_preparation_filters,
        normalize_preparation_filters,
        preparation_details,
        read_preparation_page,
    )

    case = candidate_case
    add_pair(case, "M2", "O2")
    case.conn.execute("UPDATE Machines SET name='立式加工中心' WHERE machine_id IN ('M1','M2')")
    case.batch("B2", due_date="2026-09-25")
    case.operation("B2", unit_us=HOUR_US, machine_id="M2", operator_id="O2")
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2"))
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    client = api(case)

    for section in ("preparation", "changeovers"):
        doc = detail(
            client,
            run_ref,
            section,
            selected_candidate_ref=refs[0],
            reference_candidate_ref=refs[0],
        )["data"]
        assert doc["resource_business_codes"][m1_ref] == "M1"
        assert doc["resource_business_codes"][m2_ref] == "M2"

    with CandidateStore(case.conn).snapshot():
        src = DecisionSource(
            CandidateStore(case.conn),
            run_ref,
            admitted_query=admit_decision_query(selected_candidate_ref=refs[0], reference_candidate_ref=refs[0]),
        )
        prep_filters = normalize_preparation_filters("preparation")
        prep_data = preparation_details(src, prep_filters, read_preparation_page(
            src, prep_filters, selected_machine=admit_preparation_filters(src, prep_filters)
        ))
        assert prep_data["resource_business_codes"][m1_ref] == "M1"
        assert prep_data["resource_business_codes"][m2_ref] == "M2"
        assert src._archive is None
