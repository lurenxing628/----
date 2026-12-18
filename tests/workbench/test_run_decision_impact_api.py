"""Delivery details keep archived identities, filters and downloads aligned."""

import csv
import io
from contextlib import nullcontext
from datetime import datetime

import pytest
from openpyxl import load_workbook

from core.models.duration import DAY_US, HOUR_US
from core.models.workbench_run_baseline import baseline_reason
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_metrics import project_official_core_metrics
from core.services.workbench.facts.delivery_projection import delivery_summary
from core.services.workbench.run.decision_queries import (
    admit_detail_filters,
    decision_details,
    load_decision_details,
    normalize_filters,
    read_detail_page,
)
from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.plan_catalog_support import update_schedule_rows
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import BASE, api, compute
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import add_pair, operation_ref, read_view, reassigned_cards
from tests.workbench.test_material_stage_release import add_requirement
from tests.workbench.test_run_decision_api import _assert_summary_matches_full, decision, decision_summary


def detail(client, run_ref, section, **query):
    response = client.get(BASE + "/runs/" + run_ref + "/decision/" + section, query_string=query)
    assert response.status_code == 200, response.get_json()
    assert response.headers["Cache-Control"] == "no-store"
    return response.get_json()


def many_batches(case):
    codes = ["B1", "000001"] + [f"B{index:02d}" for index in range(3, 28)]
    for code in codes[1:]:
        due = "9999-12-31" if code == "B25" else None if code in ("B26", "B27") else "2026-09-25"
        # 批次 000001 的零件名称是数字样式文本：导出按文本写（CSV 加撇），不按表头猜。
        case.batch(code, due_date=due, part_name="0012" if code == "000001" else r"零件'甲\N")
        case.operation(code, unit_us=HOUR_US // 20)
    case.conn.execute("UPDATE Batches SET part_name=? WHERE batch_id='B1'", (r"零件'甲\N",))
    case.conn.execute("UPDATE Parts SET part_name=? WHERE part_no='P1'", (r"零件'甲\N",))
    case.conn.execute("UPDATE BatchOperations SET unit_us=180000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    run_ref, refs = compute(case, case.settings(*codes))
    return run_ref, refs, codes


def test_mixed_due_values_keep_nulls_last_and_permanent_ties_across_pages(candidate_case):
    case = candidate_case
    run_ref, refs, codes = many_batches(case)
    client = api(case)
    query = {"selected_candidate_ref": refs[-1], "reference_candidate_ref": refs[-1],
             "sort": "after_delay_hours", "order": "desc"}
    with CandidateStore(case.conn).snapshot():
        batch_source = DecisionSource(
            CandidateStore(case.conn),
            run_ref,
            admitted_query=admit_decision_query(
                selected_candidate_ref=refs[-1],
                reference_candidate_ref=refs[-1],
            ),
        )
        for section in ("batches", "operations"):
            decision_details(batch_source, read_detail_page(
                batch_source, admit_detail_filters(batch_source, section, normalize_filters(section))))
        # Both detail tabs page the saved comparison rows; neither reloads the archive or the candidate tasks.
        assert batch_source._archive is None
    first = detail(client, run_ref, "batches", **query)
    assert first["data"]["candidate"]["candidate_ref"] == refs[-1]
    page = first["data"]["page"]
    assert (page["number"], page["size"], page["total"], page["has_more"]) == (1, 20, 27, True)
    second = detail(client, run_ref, "batches", **dict(query, page=2, snapshot_ref=first["meta"]["snapshot_ref"]))
    wide = detail(client, run_ref, "batches", **dict(query, size=50, snapshot_ref=first["meta"]["snapshot_ref"]))
    rows = first["data"]["items"] + second["data"]["items"]
    assert rows == wide["data"]["items"]
    assert len(rows) == len({row["batch_ref"] for row in rows}) == len(codes)
    assert wide["data"]["page"]["has_more"] is False
    values = [row["after"]["delay_hours"] for row in rows]
    assert values == [0] * 24 + [None] * 3
    for cohort in (rows[:24], rows[24:]):
        assert [row["batch_ref"] for row in cohort] == sorted(row["batch_ref"] for row in cohort)
    by_id = {row["batch_id"]: row for row in rows}
    attention = detail(client, run_ref, "batches", selected_candidate_ref=refs[-1], reference_candidate_ref=refs[-1],
        delivery_filter="attention", selected_batch_ref=case.ref("batch", "B1"), sort="current_priority")["data"]
    assert attention["items"] == [] and attention["page"]["total"] == 0
    assert attention["selected_batch"] == by_id["B1"]
    assert attention["selected_batch"]["after"]["is_overdue"] is False
    overview = decision(client, run_ref, selected_candidate_ref=refs[-1], reference_candidate_ref=refs[-1])["data"]
    candidate = next(row for row in overview["candidates"] if row["candidate_ref"] == refs[-1])
    changes = {key: candidate["metrics"][key] for key in ("changed_operation_count", "machine_change_count")}
    assert all(data["summary"]["operation_changes"] == changes for data in
               (first["data"], second["data"], wide["data"], attention))
    assert all(value["total_count"] == 27 and value["scope"] == "full_admission" for value in changes.values())
    assert by_id["B25"]["due_state"] == "unspecified" and by_id["B25"]["due_issue"] is None
    assert by_id["B26"]["due_state"] == "invalid" and by_id["B26"]["due_issue"] == "due_date_missing"
    assert by_id["B27"]["due_state"] == "invalid" and by_id["B27"]["due_issue"] == "due_date_missing"
    summary = wide["data"]["summary"]["after"]
    assert wide["data"]["summary"]["common_completed_batch_count"] == 27
    assert "common_completed_batch_refs" not in wide["data"]["summary"]
    assert (summary["due_eligible_count"], summary["excluded_due_count"], summary["invalid_due_count"]) == (24, 1, 2)
    assert summary["known_due_count"] == 24 and summary["unknown_due_count"] == 2
    assert summary["total_tardiness_hours"] is None and summary["known_tardiness_hours"] == 0
    operations = detail(client, run_ref, "operations", selected_candidate_ref=refs[-1],
                        reference_candidate_ref=refs[-1], sort="sequence", order="desc", size=50)["data"]
    operation_refs = [row["operation_ref"] for row in operations["items"]]
    assert operation_refs == sorted(operation_refs) and len(operation_refs) == 27
    assert operations["summary"]["operation_changes"] == changes
    path = BASE + "/runs/" + run_ref + "/decision/batches"
    for invalid in ({"page": 0}, {"size": 30}):
        rejected = client.get(path, query_string=dict(query, **invalid))
        assert rejected.status_code == 422, rejected.get_json()


@pytest.mark.parametrize("mode", ["stage", "ordinary_missing"])
def test_operation_filters_preserve_identity_and_distinguish_material_deferral(candidate_case, mode):
    case = candidate_case
    if mode == "stage":
        second_id = case.operation(seq=2)
        add_requirement(case, second_id, [])
        run_ref, refs = compute(case, case.settings(material_strategy="stage"))
        batch = "B1"
    else:
        # Eleven hours of real work in one eight-hour shift: the candidate leaves B2 unplanned.
        case.conn.execute("UPDATE Batches SET quantity=1,due_date='2026-09-09' WHERE batch_id='B1'")
        case.conn.execute("UPDATE BatchOperations SET unit_us=18000000000 WHERE id=?", (case.op_id,))
        case.batch("B2", quantity=1, due_date="2026-09-10")
        second_id = case.operation("B2", unit_us=6 * HOUR_US)
        case.config(dispatch_mode="batch_order", sort_strategy="due_date_first")
        run_ref, refs = compute(case, case.settings("B1", "B2", end_date="2026-09-09"))
        batch = "B2"
    selected = reference = refs[0]
    client = api(case)
    query = {"selected_candidate_ref": selected, "reference_candidate_ref": reference}
    batch_ref, second_ref = case.ref("batch", batch), operation_ref(case, second_id)
    batches_doc = detail(client, run_ref, "batches", **dict(query, batch_ref=batch_ref))
    batches = batches_doc["data"]
    assert len(batches["items"]) == 1
    item = batches["items"][0]
    assert item["after"]["schedule_complete"] is False and item["after"]["planned_finish"] is None
    expected_state = "deferred" if mode == "stage" else "incomplete"
    assert item["after"]["completion_state"] == expected_state
    assert "deferred_operation_refs" not in item and "unplanned_operation_refs" not in item
    assert item["after"]["deferred_operation_count"] == (1 if mode == "stage" else 0)
    assert item["after"]["ordinary_unscheduled_operation_count"] == (0 if mode == "stage" else 1)
    batch_export = client.get(
        BASE + "/runs/" + run_ref + "/decision/export",
        query_string=dict(query, batch_ref=batch_ref, snapshot_ref=batches_doc["meta"]["snapshot_ref"],
                          section="batches", format="csv"),
    )
    assert batch_export.status_code == 200, batch_export.get_json()
    exported_batch = list(csv.DictReader(io.StringIO(batch_export.data.decode("utf-8-sig"))))[0]
    expected_ref_cell = ("'" if second_ref.isdecimal() else "") + second_ref
    assert exported_batch["所选缺料未安排工序编号"] == (expected_ref_cell if mode == "stage" else "")
    assert exported_batch["所选其他未安排工序编号"] == ("" if mode == "stage" else expected_ref_cell)
    from core.services.workbench.facts import candidate_read_source

    workspace = client.get(BASE + "/candidates/" + selected).get_json()["data"]
    unplanned = {row["operation_ref"]: row for row in workspace["unplanned_operations"]}
    assert set(unplanned) == {second_ref}
    assert unplanned[second_ref]["status"] == ("skipped" if mode == "stage" else "unscheduled")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            candidate_read_source,
            "unplanned_projection",
            lambda *_: pytest.fail("decision details must not project unplanned operations"),
        )
        operations = detail(client, run_ref, "operations", **dict(query, batch_ref=batch_ref))["data"]
    missing = next(row for row in operations["items"] if row["operation_ref"] == second_ref)
    assert missing["after"] is None
    assert missing["after_state"]["status"] == ("deferred" if mode == "stage" else "missing")
    assert missing["after_state"]["reason"] == missing["before_state"]["reason"] == unplanned[second_ref]["reason"]
    assert missing["status_changed"] is False
    assert missing["drill"]["selected"]["operation_ref"] == second_ref
    assert missing["drill"]["selected"]["candidate_ref"] == selected
    assert missing["effort"]["target_quantity"] == (3 if mode == "stage" else 1)
    machine_ref = case.ref("machine", "M1")
    filtered = detail(client, run_ref, "operations", **dict(query, resource_ref=machine_ref))["data"]
    overview = decision(client, run_ref, **query)["data"]
    candidate = next(row for row in overview["candidates"] if row["candidate_ref"] == selected)
    changes = {key: candidate["metrics"][key] for key in ("changed_operation_count", "machine_change_count")}
    assert batches["summary"]["operation_changes"] == operations["summary"]["operation_changes"] == filtered["summary"]["operation_changes"] == changes
    assert all(value["total_count"] == 2 and value["scope"] == "full_admission" for value in changes.values())
    if mode == "stage":
        assert {row["operation_ref"] for row in filtered["items"]} == {operation_ref(case, case.op_id)}
        # 两侧都缺料待排是已知的同一状态：持平，不算差值待确认，也不进调整工序的未知计数。
        unknown = detail(client, run_ref, "operations", **dict(query, batch_ref=batch_ref, change_kind="unknown"))["data"]
        assert unknown["items"] == []
        assert missing["before_state"]["status"] == "deferred"
        assert missing["changed_fields"] == [] and missing["change_kinds"] == ["unchanged"]
        current, _ = read_view(load_decision_details,
            case.conn,
            run_ref,
            "batches",
            bind_snapshot=lambda scope, state: state,
            filters=normalize_filters("batches", delivery_filter="attention", sort="current_priority"),
            admitted_query=admit_decision_query(**query),
        )
        assert [row["batch_ref"] for row in current["items"]] == [batch_ref]
        assert current["items"][0]["attention_kinds"] == ["deferred"]
        assert current["items"][0]["operation_unknown_count"] == 0
        assert missing["after_state"]["reason"]["code"] == "input_operation_skipped"
        assert missing["after_state"]["reason"]["message"].startswith("缺料未安排")
        for seq in range(3, 24):
            case.operation(seq=seq)
        case.conn.commit()
        accepted = case.accept(key="impact-stage-paged-run", settings=case.settings(material_strategy="stage"))
        paged_result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
        paged_run_ref, paged_selected = paged_result["run_ref"], paged_result["candidates"][0]["candidate_ref"]
        paged_workspace = client.get(BASE + "/candidates/" + paged_selected).get_json()["data"]
        paged_unplanned = {row["operation_ref"]: row["reason"] for row in paged_workspace["unplanned_operations"]}
        assert len(paged_unplanned) == 22
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                candidate_read_source,
                "unplanned_projection",
                lambda *_: pytest.fail("decision details must not project unplanned operations"),
            )
            official_page = detail(
                client,
                paged_run_ref,
                "operations",
                comparison_mode="admission_official",
                selected_candidate_ref=paged_selected,
            )
            first_page = detail(
                client,
                paged_run_ref,
                "operations",
                selected_candidate_ref=paged_selected,
                reference_candidate_ref=paged_selected,
                change_kind="unchanged",
            )
            token = first_page["meta"]["snapshot_ref"]
            second_page = detail(
                client,
                paged_run_ref,
                "operations",
                selected_candidate_ref=paged_selected,
                reference_candidate_ref=paged_selected,
                change_kind="unchanged",
                page=2,
                snapshot_ref=token,
            )
        arranged_ref = operation_ref(case, case.op_id)
        for row in official_page["data"]["items"]:
            assert row["before_state"] == {
                "status": "unavailable",
                "reason": {"code": "arrangement_source_unavailable", "message": "该来源没有产出可查看的任务安排。"},
            }
            if row["operation_ref"] == arranged_ref:
                assert row["after_state"] == {"status": "arranged", "reason": None}
            else:
                assert row["after_state"]["reason"] == paged_unplanned[row["operation_ref"]]
        # 候选自比：已排工序与 22 道两侧都缺料待排的工序都持平，两页按同一快照接续。
        all_paged_items = first_page["data"]["items"] + second_page["data"]["items"]
        assert len(all_paged_items) == 23
        deferred_items = [row for row in all_paged_items if row["operation_ref"] != arranged_ref]
        assert len(deferred_items) == 22
        for row in deferred_items:
            assert row["after_state"]["reason"] == row["before_state"]["reason"] == paged_unplanned[row["operation_ref"]]
        export_resp = client.get(
            BASE + "/runs/" + paged_run_ref + "/decision/export",
            query_string={
                "selected_candidate_ref": paged_selected,
                "reference_candidate_ref": paged_selected,
                "snapshot_ref": token,
                "section": "operations",
                "change_kind": "unchanged",
                "format": "csv",
            },
        )
        assert export_resp.status_code == 200, export_resp.get_json()
        assert int(export_resp.headers["X-Workbench-Row-Count"]) == 23
        exported = list(csv.DictReader(io.StringIO(export_resp.data.decode("utf-8-sig"))))
        assert [row["工序永久编号"] for row in exported] == [row["operation_ref"] for row in all_paged_items]
        exported_deferred = [row for row in exported if row["工序永久编号"] != arranged_ref]
        assert all(
            row["基准未排说明"] == row["所选未排说明"] == paged_unplanned[row["工序永久编号"]]["message"]
            for row in exported_deferred
        )
    else:
        # The unplanned operation has no machine in either saved arrangement.
        assert {row["operation_ref"] for row in filtered["items"]} == {operation_ref(case, case.op_id)}
        assert missing["before_state"]["status"] == "missing" and missing["changed_fields"] == []
        assert missing["after_state"]["reason"]["code"] == "schedule_window_exceeded"
        assert "2026-09-09" in missing["after_state"]["reason"]["message"]
        assert "B2" in missing["after_state"]["reason"]["message"]
        changed = detail(client, run_ref, "operations", **dict(query, change_kind="changed"))["data"]
        assert changed["items"] == []


def test_admission_official_details_and_gantt_keep_archived_facts_after_live_changes(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET part_name='Archived batch part' WHERE batch_id='B1'")
    case.conn.commit()
    _, old_refs = compute(case)
    adopter = service(case.conn)
    preview = adopter.preview(old_refs[0])
    assert preview["validation"]["can_adopt"] is True, preview
    adopted = adopter.adopt(old_refs[0], preview["write_context"]["write_token"], "impact-first-real-adopt", INTENT)
    official = adopted["data"]["official_plan"]
    old = case.conn.execute("SELECT start_time,end_time FROM Schedule WHERE version=? AND op_id=?",
                            (official["version"], case.op_id)).fetchone()
    case.conn.execute("UPDATE BatchOperations SET unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.conn.execute("UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
                     ('[{"start":"07:15","end":"16:00","day_offset":0}]',))
    case.conn.commit()
    accepted = case.accept(key="impact-second-real-run")
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, selected = result["run_ref"], result["candidates"][0]["candidate_ref"]
    client = api(case)
    query = {"comparison_mode": "admission_official", "selected_candidate_ref": selected}
    before = detail(client, run_ref, "operations", **query)
    batches = detail(client, run_ref, "batches", **query)
    workspace = detail(client, run_ref, "reference-workspace", **query)
    row = before["data"]["items"][0]
    assert row["before"]["start"] == datetime.fromisoformat(old[0]).isoformat()
    assert row["before"]["end"] == datetime.fromisoformat(old[1]).isoformat()
    assert row["start_delta_hours"] == -0.75 and row["end_delta_hours"] == 0
    assert row["changed_fields"] == ["start"]
    batch = batches["data"]["items"][0]
    assert batch["finish_delta_hours"] == 0 and batch["delay_delta_hours"] == 0
    assert batch["operation_change_count"] == 1 and batch["change_kinds"] == ["operation_changed"]
    changed = detail(client, run_ref, "batches", **dict(query, change_kind="changed"))["data"]
    assert [item["batch_ref"] for item in changed["items"]] == [batch["batch_ref"]]
    assert before["data"]["baseline"]["baseline_ref"] == official["plan_ref"]
    assert before["data"]["baseline"]["source_candidate_ref"] == old_refs[0]
    reference_drill = row["drill"]["reference"]
    assert reference_drill["plan_ref"] == official["plan_ref"] and reference_drill["candidate_ref"] == selected
    assert reference_drill["reference_view"] is True
    assert workspace["data"]["tasks"][0]["end"] == row["before"]["end"]
    update_schedule_rows(
        case.conn, official["version"], start_time="2026-09-12T08:00:00", end_time="2026-09-12T10:00:00"
    )
    case.conn.execute("UPDATE Batches SET due_date='2026-09-01',quantity=9,part_name='Current batch part' WHERE batch_id='B1'")
    case.conn.execute("UPDATE Parts SET part_name='Current part' WHERE part_no='P1'")
    case.conn.execute("UPDATE Machines SET name='Current lathe' WHERE machine_id='M1'")
    case.batch("B-LATE")
    late_id = case.operation("B-LATE")
    case.conn.commit()
    for section, original in (("operations", before), ("batches", batches), ("reference-workspace", workspace)):
        reread = detail(client, run_ref, section, **dict(query, snapshot_ref=original["meta"]["snapshot_ref"]))
        assert reread["data"] == original["data"]
        assert reread["meta"]["snapshot_ref"] == original["meta"]["snapshot_ref"]
    assert operation_ref(case, late_id) not in {item["operation_ref"] for item in before["data"]["items"]}
    assert before["data"]["scope"]["operation_count"] == 1 and before["data"]["scope"]["batch_count"] == 1
    assert not {"operation_refs", "batch_refs"}.intersection(before["data"]["scope"])
    invalid_anchor = client.get(BASE + "/runs/" + run_ref + "/decision/batches", query_string=dict(query, selected_batch_ref=case.ref("batch", "B-LATE")))
    assert invalid_anchor.status_code == 404 and invalid_anchor.get_json()["error"]["code"] == "entity_not_found"


def test_absent_official_reference_preserves_selected_facts_and_null_differences(candidate_case):
    candidate_case.conn.execute("UPDATE Batches SET part_name='Original part' WHERE batch_id='B1'")
    candidate_case.conn.commit()
    run_ref, refs = compute(candidate_case)
    client = api(candidate_case)
    query = {"comparison_mode": "admission_official", "selected_candidate_ref": refs[0]}
    overview = decision(client, run_ref, **query)["data"]
    _assert_summary_matches_full(decision_summary(client, run_ref, **query)["data"], overview)
    candidate = next(row for row in overview["candidates"] if row["candidate_ref"] == refs[0])
    # 排产时没有正式计划：基准一侧不知道的工序数、安排总时长与计算指标都写同一个原因，差值沿用缺值一侧的这条原因。
    for key in ("scheduled_operation_count", "makespan_hours", "weighted_tardiness_hours"):
        assert overview["baseline"]["metrics"][key]["reason"] == candidate["deltas"][key]["reason"] == baseline_reason("no_admission_baseline")
    changes = {key: candidate["metrics"][key] for key in ("changed_operation_count", "machine_change_count")}
    for section in ("batches", "operations"):
        data = detail(client, run_ref, section, **query)["data"]
        assert data["scope"]["reference_state"] == data["baseline"]["state"] == "absent"
        assert data["baseline"]["baseline_ref"] is None
        assert data["summary"]["operation_changes"] == changes
        assert all(value["state"] == "unavailable" and value["value"] is value["known_subtotal"] is None
                   and value["reason"]["code"] == "no_admission_baseline" for value in changes.values())
        # 首次排产没有两份都已排齐的批次：共同区写“没有可对照批次”，不是“未指定交期”；当前方案整侧照常。
        common = data["summary"]["common_delivery"]
        assert data["summary"]["common_completed_batch_count"] == common["batch_count"] == 0
        assert common["state"] == common["before"]["state"] == common["after"]["state"] == "unavailable"
        assert common["reason"]["code"] == "common_completed_set_empty"
        assert data["summary"]["after"]["state"] == "complete"
        assert len(data["items"]) == 1
        row = data["items"][0]
        assert row["drill"]["reference"] is None and row["drill"]["selected"]["candidate_ref"] == refs[0]
        assert row["change_kinds"] == ["unknown"]
        if section == "batches":
            assert row["after"]["schedule_complete"] is True
            before = row["before"]
            # 没有正式基准的一侧只交知道的事实：干净批次的原因只有这一条，准入工序数照实；安排、完工与拖期都未知。
            assert before["issues"] == ["no_admission_baseline"] and before["operation_count"] == 1
            assert before["schedule_complete"] is False
            assert before["completion_state"] == before["risk"] == "unknown"
            assert all(before[key] is None for key in (
                "scheduled_operation_count", "unscheduled_operation_count", "deferred_operation_count",
                "ordinary_unscheduled_operation_count", "planned_finish", "partial_planned_finish", "delay_hours"))
            assert row["finish_delta_hours"] is row["delay_delta_hours"] is None
        else:
            assert row["after"]["end"] is not None and row["before"] is None
            assert row["start_delta_hours"] is row["end_delta_hours"] is None


def test_official_reference_uses_only_the_current_admission_scope(candidate_case):
    case = candidate_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Other lathe')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Other operator')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.batch("B2", quantity=1)
    second_id = case.operation("B2", unit_us=6 * HOUR_US, machine_id="M2", operator_id="O2")
    case.conn.commit()
    _, first_refs = compute(case, case.settings("B1", "B2"))
    adopter = service(case.conn)
    preview = adopter.preview(first_refs[0])
    assert preview["validation"]["can_adopt"] is True, preview
    adopted = adopter.adopt(first_refs[0], preview["write_context"]["write_token"], "impact-scope-first-adopt", INTENT)
    official = adopted["data"]["official_plan"]
    saved = list(case.conn.execute(
        "SELECT op_id,machine_id,operator_id,start_time,end_time FROM Schedule WHERE version=? ORDER BY op_id",
        (official["version"],),
    ))
    assert len(saved) == 2
    other = next(row for row in saved if row["op_id"] == second_id)
    assert (other["machine_id"], other["operator_id"]) == ("M2", "O2")
    assert (datetime.fromisoformat(other["end_time"]) - datetime.fromisoformat(other["start_time"])).total_seconds() == 6 * 3600
    from tests.workbench.batch_support import withdraw_batch

    withdraw_batch(case.conn, "B2")
    accepted = case.accept(key="impact-scope-b1-only-run", settings=case.settings("B1"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, selected = result["run_ref"], result["candidates"][0]["candidate_ref"]
    client = api(case)
    query = {"comparison_mode": "admission_official", "selected_candidate_ref": selected}
    overview = decision(client, run_ref, **query)["data"]
    _assert_summary_matches_full(decision_summary(client, run_ref, **query)["data"], overview)
    expected_refs = {operation_ref(case, case.op_id)}
    assert overview["scope"]["operation_count"] == 1 and overview["scope"]["batch_count"] == 1
    assert not {"operation_refs", "batch_refs"}.intersection(overview["scope"])
    assert overview["baseline"]["metrics"]["makespan_hours"]["value"] == 0.75
    candidate = next(row for row in overview["candidates"] if row["candidate_ref"] == selected)
    assert candidate["deltas"]["makespan_hours"]["value"] == 0
    assert candidate["deltas"]["makespan_hours"]["direction"] == "equal"
    top = {item["key"]: item for item in overview["difference_summary"]["items"]}
    assert list(top) == ["overdue_count", "total_tardiness_hours", "makespan_hours"]
    for key, item in top.items():
        assert {field: item[field] for field in ("value", "state", "direction", "reference_value", "selected_value",
                                                 "reference_state", "selected_state")} == candidate["deltas"][key]
        assert item["value"] == 0 and item["direction"] == "equal"
        assert item["selected_coverage"]["unknown_count"] == item["reference_coverage"]["unknown_count"] == 0
    workspace = detail(client, run_ref, "reference-workspace", **query)["data"]
    assert workspace["task_count"] == workspace["candidate_task_count"] == 1
    assert {row["operation_ref"] for row in workspace["tasks"]} == expected_refs
    assert {row["batch_ref"] for row in workspace["tasks"]} == {case.ref("batch", "B1")}
    assert all(row["machine"]["ref"] == case.ref("machine", "M1") for row in workspace["tasks"])
    assert workspace["gantt_graph"]["state"] == "available"
    assert workspace["gantt_graph"]["scope"] == "admission_official"
    operations = detail(client, run_ref, "operations", **query)["data"]
    assert {row["operation_ref"] for row in operations["items"] if row["before"] is not None} == expected_refs
    assert {row["ref"] for row in operations["filter_options"]["resources"]} == {
        case.ref("machine", "M1"), case.ref("operator", "O1"),
    }
    source = DecisionSource(
        CandidateStore(case.conn),
        run_ref,
        admitted_query=admit_decision_query(comparison_mode="admission_official", selected_candidate_ref=selected),
    )
    # Calling project_official_core_metrics with the admitted-scope tasks reproduces the saved baseline makespan.
    tasks = [dict(row) for row in source.analysis_tasks("reference") if row["operation_ref"] in expected_refs]
    values, coverage = project_official_core_metrics(
        tasks,
        expected_refs,
        source.reference_deferred_refs,
        True,
        source.delivery("reference"),
        delivery_summary(source.delivery("reference")),
        task_intervals=source.task_intervals("reference"),
        closed_out_refs=frozenset(),
    )
    assert values["makespan_hours"] == overview["baseline"]["metrics"]["makespan_hours"]
    assert values["makespan_hours"]["value"] == 0.75
    assert coverage == {key: overview["baseline"]["coverage"][key] for key in ("schedulable", "delivery")}


def test_detail_snapshot_downloads_all_filtered_pages_and_preserves_cell_types(candidate_case):
    run_ref, refs, _ = many_batches(candidate_case)
    client = api(candidate_case)
    query = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[0],
             "change_kind": "unchanged", "sort": "batch_id", "order": "asc",
             "delivery_filter": "all", "selected_batch_ref": candidate_case.ref("batch", "B27")}
    first = detail(client, run_ref, "batches", **query)
    token = first["meta"]["snapshot_ref"]
    second = detail(client, run_ref, "batches", **dict(query, page=2, snapshot_ref=token))
    rows = first["data"]["items"] + second["data"]["items"]
    assert len(rows) == 25 and first["data"]["page"]["has_more"] is True
    assert first["data"]["selected_batch"]["batch_id"] == "B27"
    assert all(row["batch_id"] != "B27" for row in rows)
    assert second["meta"]["snapshot_ref"] == token
    path = BASE + "/runs/" + run_ref + "/decision/export"
    downloads = {}
    for fmt in ("csv", "xlsx"):
        response = client.get(path, query_string=dict(query, snapshot_ref=token, section="batches", format=fmt))
        assert response.status_code == 200, response.get_json()
        assert response.headers["X-Workbench-Snapshot-Ref"] == token
        assert int(response.headers["X-Workbench-Row-Count"]) == len(rows)
        if fmt == "csv":
            downloads[fmt] = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
        else:
            book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=False)
            try:
                iterator = book["批次影响"].iter_rows()
                headers = [cell.value for cell in next(iterator)]
                downloads[fmt] = [dict(zip(headers, cells)) for cells in iterator]
            finally:
                book.close()
    for fmt, exported in downloads.items():
        values = (lambda item: {key: cell.value for key, cell in item.items()}) if fmt == "xlsx" else (lambda item: item)
        actual = [values(item) for item in exported]
        assert [item["批次永久编号"] for item in actual] == [item["batch_ref"] for item in rows]
        assert actual[0]["批次编号"] == ("'000001" if fmt == "csv" else "000001")
        assert actual[0]["零件名称"] == ("'0012" if fmt == "csv" else "0012")
        assert all(item["零件名称"] == r"零件'甲\N" for item in actual[1:])
        # 代号写页面的词，缺项与时刻写中文与空格写法。
        assert (actual[0]["优先级"], actual[0]["交期状态"], actual[0]["交期缺项"], actual[0]["变化类型"],
                actual[0]["基准工序安排"], actual[0]["所选缺项"]) == ("普通", "明确交期", "无", "持平", "工序已排齐", "无")
        assert actual[0]["所选预计完工"] == rows[0]["after"]["planned_finish"].replace("T", " ")
        assert all(item["已确认变化工序数"] == ("0" if fmt == "csv" else 0)
                   and item["变化待确认工序数"] == ("0" if fmt == "csv" else 0)
                   and item["工序变化覆盖状态"] == "完整" for item in actual)
        missing = next(item for item in actual if item["批次编号"] == "B25")
        assert missing["所选拖期（小时）"] == ("" if fmt == "csv" else None)
        assert missing["交期状态"] == "未指定交期"
        if fmt == "xlsx":
            assert exported[0]["批次编号"].data_type == "s" and exported[0]["零件名称"].data_type == "s"
            assert exported[0]["数量"].data_type == "n" and exported[0]["数量"].value == 3
    task_calls = []
    original_tasks = DecisionSource.analysis_tasks

    def count_tasks(self, key):
        task_calls.append(self.computation_key(key))
        return original_tasks(self, key)

    operation_query = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[0],
                       "resource_ref": candidate_case.ref("machine", "M1"), "sort": "sequence", "order": "asc"}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(DecisionSource, "analysis_tasks", count_tasks)
        first_operations = detail(client, run_ref, "operations", **operation_query)
    assert set(task_calls) <= {refs[0], "reference"}
    operation_token = first_operations["meta"]["snapshot_ref"]
    next_operations = detail(client, run_ref, "operations", **dict(operation_query, page=2, snapshot_ref=operation_token))
    operation_rows = first_operations["data"]["items"] + next_operations["data"]["items"]
    assert len(operation_rows) == 27 and first_operations["data"]["page"]["has_more"] is True
    for fmt in ("csv", "xlsx"):
        response = client.get(path, query_string=dict(operation_query, snapshot_ref=operation_token, section="operations", format=fmt))
        assert response.status_code == 200, response.get_json()
        assert int(response.headers["X-Workbench-Row-Count"]) == len(operation_rows)
        if fmt == "csv":
            exported = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
        else:
            book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=True)
            try:
                iterator = book["工序变化"].iter_rows(values_only=True)
                headers = next(iterator)
                exported = [dict(zip(headers, row)) for row in iterator]
                # 「比较范围」附页筛选条件里所选资源写页面下拉显示的名称，不写永久编号。
                notes = {row[0]: row[1] if len(row) > 1 else None for row in book["比较范围"].iter_rows(values_only=True)}
                resource = next(row for row in first_operations["data"]["filter_options"]["resources"]
                                if row["ref"] == operation_query["resource_ref"])
                assert "资源：" + resource["label"] in notes["筛选条件"].split(" · ")
            finally:
                book.close()
        assert [row["工序永久编号"] for row in exported] == [row["operation_ref"] for row in operation_rows]
        assert all(row["基准排产状态"] == row["所选排产状态"] == "已安排"
                   and row["排产状态变化"] == "否"
                   and row["已确认变化字段"] == ("" if fmt == "csv" else None) for row in exported)
        assert [row["所选结束"] for row in exported] == [row["after"]["end"].replace("T", " ") for row in operation_rows]
        assert [(row["基准来源"], row["所选来源"], row["排产时执行状态"], row["变化类型"], row["基准缺项"]) for row in exported] == [
            ("自制", "自制", "待报工", "持平", "；".join(gap["message"] for gap in row["before"]["data_gaps"]) or "无")
            for row in operation_rows]
        assert {row["基准缺项"] for row in exported} == {"无", "排产时没有记下这一项。"}
        assert all(row["零件名称"] == r"零件'甲\N" for row in exported)
        assert all(row["单件编号"] == ("" if fmt == "csv" else None) for row in exported)
    all_book = client.get(path, query_string=dict(query, snapshot_ref=token, section="all", filter_section="batches", format="xlsx"))
    assert all_book.status_code == 200, all_book.get_json()
    book = load_workbook(io.BytesIO(all_book.data), read_only=True, data_only=True)
    try:
        assert book.sheetnames == ["方案总览", "批次影响", "工序变化", "资源影响", "覆盖工序", "准备需求", "工种切换",
                                  "推荐说明", "工序安排", "剩余需求", "共同计算", "目标预算", "进步事件", "搜索阶段",
                                  "评价范围", "范围成员", "指标计算方式", "比较范围"]
        assert len(list(book["批次影响"].iter_rows(values_only=True))) - 1 == 25
        assert len(list(book["工序变化"].iter_rows(values_only=True))) - 1 == 27
        # 「比较范围」附页：所选页签写工作表名，筛选条件逐项写“项目：值”，所选批次写页面上显示的批次号（它不在导出的
        # 行里）；时刻写空格。
        notes = {row[0]: row[1] if len(row) > 1 else None for row in book["比较范围"].iter_rows(values_only=True)}
        assert notes["筛选页签"] == "批次影响"
        assert notes["筛选条件"] == ("当前状态：全部批次 · 变化：持平 · 排序：批次编号 · 顺序：升序 · 当前查看："
                                     + first["data"]["selected_batch"]["batch_id"])
        assert (notes["比较模式"], notes["资源视角"]) == ("同次候选", "本次选中批次")
        assert notes["范围起点（含）"] == first["data"]["scope"]["range_start"].replace("T", " ")
        assert notes["读取时间"] == first["meta"]["as_of"].replace("T", " ")
        definitions = {row[0]: row for row in book["指标计算方式"].iter_rows(values_only=True)}
        assert (definitions["超期批次"][1], definitions["超期批次"][7]) == ("批次交付", "是")
    finally:
        book.close()
    stale = client.get(path, query_string=dict(query, snapshot_ref=token, section="batches", format="csv", change_kind="unknown"))
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"


def test_unselected_point_operation_resources_stay_in_filter_options_without_task_decode(candidate_case):
    """零时长点事件在 A 卡留在 M1/O1、在 C 卡改派到 M2/O2（``reassigned_cards``）：只读所选候选时，筛选项仍列出
    未选候选用到的 M2/O2，且不为它解码安排。"""
    case = candidate_case
    add_pair(case)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0,unit_us=0 WHERE id=?", (case.op_id,))
    case.conn.commit()
    run_ref, refs = reassigned_cards(case, "point-filter-options")
    client = api(case)
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1_ref, o2_ref = case.ref("operator", "O1"), case.ref("operator", "O2")
    expected_resources = {m1_ref, m2_ref, o1_ref, o2_ref}
    query = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[0]}

    task_calls = []
    original_tasks = DecisionSource.analysis_tasks

    def count_tasks(self, key):
        task_calls.append(self.computation_key(key))
        return original_tasks(self, key)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(DecisionSource, "analysis_tasks", count_tasks)
        unfiltered = detail(client, run_ref, "operations", **query)["data"]
        filtered_empty = detail(client, run_ref, "operations", **dict(query, resource_ref=m2_ref))["data"]
    assert set(task_calls) <= {refs[0], "reference"}
    assert {row["ref"] for row in unfiltered["filter_options"]["resources"]} == expected_resources
    assert filtered_empty["items"] == []

    filtered_match = detail(
        client,
        run_ref,
        "operations",
        selected_candidate_ref=refs[0],
        reference_candidate_ref=refs[-1],
        resource_ref=m2_ref,
    )["data"]
    assert [row["operation_ref"] for row in filtered_match["items"]] == [operation_ref(case, case.op_id)]


def test_multisegment_actuals_share_one_resource_identity_across_details_filters_counts_and_exports(candidate_case):
    """原安排 M1/O1 单段，候选按两段实绩 M1/O1、M2/O2 固定：工序明细、资源筛选、调整计数、推荐依据与导出同用全段资源。"""
    case, day = candidate_case, "2026-09-09"
    add_pair(case, "M2", "O2")
    case.operation("B1", seq=2, unit_us=HOUR_US, machine_id="M1", operator_id="O1")
    case.conn.commit()
    adopter = service(case.conn)
    _, v1_refs = compute(case, case.settings("B1", start_date=day))
    v1_preview = adopter.preview(v1_refs[0])
    v1 = adopter.adopt(v1_refs[0], v1_preview["write_context"]["write_token"], "decision-multi-seg-v1", INTENT)["data"]["official_plan"]
    added_id = case.operation("B1", seq=3, unit_us=HOUR_US, machine_id="M1", operator_id="O1")
    case.conn.commit()
    m1, m2, o1, o2 = case.ref("machine", "M1"), case.ref("machine", "M2"), case.ref("operator", "O1"), case.ref("operator", "O2")
    for quantity, (start, end, machine, operator) in ((1, ("08", "09", m1, o1)), (2, ("09", "10", m2, o2))):
        case.command("create", case.task(v1["version"], case.op_id), case.values(
            quantity, actual_start=f"{day}T{start}:00:00", actual_end=f"{day}T{end}:00:00", effective_processing_hours=1.0,
            actual_machine_ref=machine, actual_operator_ref=operator))
    accepted = case.accept(key="decision-multi-seg-run-02", settings=case.settings("B1", start_date=day, completed_policy="preserve_actuals"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, cand_ref = result["run_ref"], result["candidates"][0]["candidate_ref"]
    client = api(case)
    labels = {ref: case.conn.execute(f"SELECT name FROM {table} WHERE {key}=?", (code,)).fetchone()[0]
              for ref, table, key, code in ((m1, "Machines", "machine_id", "M1"), (m2, "Machines", "machine_id", "M2"),
                                            (o1, "Operators", "operator_id", "O1"), (o2, "Operators", "operator_id", "O2"))}
    segments = [{"role": "actual", "start": f"{day}T{start}:00:00", "end": f"{day}T{end}:00:00",
                 "machine": {"ref": machine, "label": labels[machine]}, "operator": {"ref": operator, "label": labels[operator]}}
                for start, end, machine, operator in (("08", "09", m1, o1), ("09", "10", m2, o2))]
    op_ref = operation_ref(case, case.op_id)
    query = {"selected_candidate_ref": cand_ref, "comparison_mode": "admission_official"}
    operations_doc = detail(client, run_ref, "operations", **query)
    operations = operations_doc["data"]
    row = next(item for item in operations["items"] if item["operation_ref"] == op_ref)
    assert row["after"]["occupied_segments"] == segments and row["before"]["occupied_segments"] == []
    assert {"machine_changed", "operator_changed"} <= set(row["change_kinds"])
    assert row["machine_changed"] is row["operator_changed"] is True and row["supplier_changed"] is False
    assert {"machine", "operator"} <= set(row["changed_fields"]) and "supplier" not in row["changed_fields"]
    # An arrangement that appears names its time, source and resources as changed; machine changes are pairs only.
    added = next(item for item in operations["items"] if item["operation_ref"] == operation_ref(case, added_id))
    assert added["change_kinds"] == ["added", "status_changed"] and added["machine_changed"] is None
    assert added["changed_fields"] == ["status", "start", "end", "machine", "operator", "source"]
    assert {m2, o2} <= {item["ref"] for item in operations["filter_options"]["resources"]}
    second_machine = detail(client, run_ref, "operations", **dict(query, resource_ref=m2))["data"]
    assert op_ref in {item["operation_ref"] for item in second_machine["items"]}
    machine_changes = operations["summary"]["operation_changes"]["machine_change_count"]
    assert machine_changes["value"] == machine_changes["known_subtotal"] == 1
    overview = decision(client, run_ref, **query)["data"]
    supports = [support["ref"] for entry in overview["recommendation"]["current_comparison"]["all_differences"]
                if entry["metric_key"] == "machine_change_count" for support in entry["supporting_refs"]]
    assert overview["recommendation"]["candidate_ref"] == cand_ref and op_ref in supports
    exported = client.get(BASE + "/runs/" + run_ref + "/decision/export",
                          query_string=dict(query, section="operations", format="csv",
                                            snapshot_ref=operations_doc["meta"]["snapshot_ref"]))
    assert exported.status_code == 200, exported.get_json()
    cells = next(item for item in csv.DictReader(io.StringIO(exported.data.decode("utf-8-sig"))) if item["工序永久编号"] == op_ref)
    assert cells["所选设备编号"] == m1 + "、" + m2 and cells["所选设备"] == labels[m1] + "、" + labels[m2]
    assert cells["所选人员"] == labels[o1] + "、" + labels[o2] and cells["基准设备"] == labels[m1] and cells["设备变化"] == "是"
    preparation_doc = detail(client, run_ref, "preparation", **dict(query, machine_ref=m2))
    preparation = preparation_doc["data"]
    prepared = next(item for item in preparation["items"] if item["operation_ref"] == op_ref)
    assert prepared["after"]["arrangement"]["occupied_segments"] == segments
    assert m2 in {item["ref"] for item in preparation["filter_options"]["machines"]}
    prepared_export = client.get(BASE + "/runs/" + run_ref + "/decision/export", query_string=dict(
        query, section="preparation", format="csv", machine_ref=m2, snapshot_ref=preparation_doc["meta"]["snapshot_ref"]))
    assert prepared_export.status_code == 200, prepared_export.get_json()
    prepared_cells = next(item for item in csv.DictReader(io.StringIO(prepared_export.data.decode("utf-8-sig")))
                          if item["工序永久编号"] == op_ref)
    assert prepared_cells["所选设备编号"] == m1 + "、" + m2 and prepared_cells["所选设备"] == labels[m1] + "、" + labels[m2]
    assert prepared_cells["基准设备编号"] == m1 and prepared_cells["基准设备"] == labels[m1]
    workspace = client.get(BASE + "/candidates/" + cand_ref + "/workspace")
    assert workspace.status_code == 200, workspace.get_json()
    candidate_export = client.get(BASE + "/candidates/" + cand_ref + "/export", query_string={
        "format": "csv", "snapshot_ref": workspace.get_json()["meta"]["snapshot_ref"]})
    assert candidate_export.status_code == 200, candidate_export.get_json()
    candidate_cells = next(item for item in csv.DictReader(io.StringIO(candidate_export.data.decode("utf-8-sig")))
                           if item["工序编号"] == "'" + op_ref)
    assert candidate_cells["设备名称"] == "'" + labels[m1] + "、" + labels[m2]
    assert candidate_cells["人员名称"] == "'" + labels[o1] + "、" + labels[o2]
    # 没有这类资源的一侧照常是空单元格。
    assert candidate_cells["供应商名称"] == "'\\N"
    # 换型序列按实占段各自的设备排：第二实占段设备进入切换页的设备选项；它上面只有这一段，没有切换，
    # 按它导出整份 XLSX（section="all"）或直查换型明细时返回 200（换型 0 行并带回 selected_machine），非归档外部设备仍返 404。
    assert preparation["selected_machine"] == {"ref": m2, "label": labels[m2], "kind": "machine"}
    changeovers = detail(client, run_ref, "changeovers", **query)["data"]
    assert m2 in {item["ref"] for item in changeovers["filter_options"]["machines"]}
    assert changeovers["selected_machine"] is None
    changeovers_m2 = detail(client, run_ref, "changeovers", **dict(query, machine_ref=m2))["data"]
    assert changeovers_m2["items"] == [] and changeovers_m2["page"]["total"] == 0
    assert changeovers_m2["selected_machine"] == {"ref": m2, "label": labels[m2], "kind": "machine"}
    from data.repositories.workbench_run_repo import WorkbenchRunRepository

    catalog_calls = []
    original_catalog_machines = WorkbenchRunRepository.saved_catalog_machines

    def tracked_catalog_machines(self, ref):
        catalog_calls.append(ref)
        return original_catalog_machines(self, ref)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(WorkbenchRunRepository, "saved_catalog_machines", tracked_catalog_machines)
        all_export = client.get(
            BASE + "/runs/" + run_ref + "/decision/export",
            query_string=dict(
                query,
                section="all",
                filter_section="preparation",
                format="xlsx",
                machine_ref=m2,
                snapshot_ref=preparation_doc["meta"]["snapshot_ref"],
            ),
        )
    assert all_export.status_code == 200, all_export.get_json()
    assert catalog_calls == [run_ref]
    book = load_workbook(io.BytesIO(all_export.data), read_only=True, data_only=True)
    try:
        prep_rows = list(book["准备需求"].iter_rows(values_only=True))
        prep_headers = prep_rows[0]
        assert [dict(zip(prep_headers, r))["工序永久编号"] for r in prep_rows[1:]] == [op_ref]
        changeover_rows = list(book["工种切换"].iter_rows(values_only=True))
        assert len(changeover_rows) == 1
    finally:
        book.close()
    unknown_machine = "f" * 48
    for section_name in ("preparation", "changeovers"):
        missing_machine = client.get(
            BASE + "/runs/" + run_ref + "/decision/" + section_name,
            query_string=dict(query, machine_ref=unknown_machine),
        )
        assert missing_machine.status_code == 404 and missing_machine.get_json()["error"]["code"] == "entity_not_found"


@pytest.mark.parametrize("reports, machines, changed", [
    ((("08", "09", "M1", "O1", 1), ("09", "10", "M1", "O1", 2)), ("M1",), False),
    ((("08", "09", "M1", "O1", 1), ("09", "10", "M2", "O2", 1), ("10", "11", "M1", "O1", 1)), ("M1", "M2", "M1"), True),
], ids=["adjacent_same_machine", "switch_back"])
def test_actual_segments_merge_adjacent_same_machine_and_keep_switch_back_order(candidate_case, reports, machines,
                                                                                changed):
    """原安排 B1 第 1 道在 M1，同起日保留实绩重排。在 M1 分两次报 1+2 件：两段实占，设备只列一次，设备没变；
    在 M1、M2、M1 各报 1 件：三段实占，设备按时间顺序列 M1、M2、M1（换回不并入前面），设备变了。"""
    case, day = candidate_case, "2026-09-09"
    add_pair(case, "M2", "O2")
    case.operation("B1", seq=2, unit_us=HOUR_US, machine_id="M1", operator_id="O1")
    case.conn.commit()
    adopter = service(case.conn)
    _, v1_refs = compute(case, case.settings("B1", start_date=day))
    v1_preview = adopter.preview(v1_refs[0])
    v1 = adopter.adopt(v1_refs[0], v1_preview["write_context"]["write_token"], "decision-merged-seg-v1",
                       INTENT)["data"]["official_plan"]
    for start, end, machine, operator, quantity in reports:
        case.command("create", case.task(v1["version"], case.op_id), case.values(
            quantity, actual_start=f"{day}T{start}:00:00", actual_end=f"{day}T{end}:00:00", effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", machine), actual_operator_ref=case.ref("operator", operator)))
    accepted = case.accept(key="decision-merged-seg-run-01",
                           settings=case.settings("B1", start_date=day, completed_policy="preserve_actuals"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, cand_ref = result["run_ref"], result["candidates"][0]["candidate_ref"]
    client = api(case)
    labels = [case.conn.execute("SELECT name FROM Machines WHERE machine_id=?", (code,)).fetchone()[0] for code in machines]
    op_ref = operation_ref(case, case.op_id)
    query = {"selected_candidate_ref": cand_ref, "comparison_mode": "admission_official"}
    operations_doc = detail(client, run_ref, "operations", **query)
    row = next(item for item in operations_doc["data"]["items"] if item["operation_ref"] == op_ref)
    assert [segment["machine"]["ref"] for segment in row["after"]["occupied_segments"]] == [
        case.ref("machine", machine) for _, _, machine, _, _ in reports]
    assert row["machine_changed"] is changed
    exported = client.get(BASE + "/runs/" + run_ref + "/decision/export",
                          query_string=dict(query, section="operations", format="csv",
                                            snapshot_ref=operations_doc["meta"]["snapshot_ref"]))
    assert exported.status_code == 200, exported.get_json()
    cells = next(item for item in csv.DictReader(io.StringIO(exported.data.decode("utf-8-sig"))) if item["工序永久编号"] == op_ref)
    assert cells["所选设备编号"] == "、".join(case.ref("machine", code) for code in machines)
    assert cells["所选设备"] == "、".join(labels) and cells["基准设备"] == labels[0]
    assert cells["设备变化"] == ("是" if changed else "否")
    # 准备需求两侧的安排记录：安排本身一条，其后每个实占段按报工顺序各一条；时刻写空格，来源写中文。每个设备、人员
    # 写“名称（编号：永久编号）”，编号按报工时登记的设备、人员核。两侧安排本身都在 M1、O1；基准是排产时的正式计划，
    # 没有实占段。
    from core.models.enums import SOURCE_TYPE_LABELS
    from core.services.workbench.facts.export_cells import local_time_text

    def resource(kind, code):
        table, key = ("Machines", "machine_id") if kind == "machine" else ("Operators", "operator_id")
        name = case.conn.execute(f"SELECT name FROM {table} WHERE {key}=?", (code,)).fetchone()[0]
        return f"{name}（编号：{case.ref(kind, code)}）"

    def record(arrangement, segments):
        return "；".join(
            [f"安排永久编号：{arrangement['row_ref']} · 开始：{local_time_text(arrangement['start'])} · "
             f"结束：{local_time_text(arrangement['end'])} · 设备：{resource('machine', 'M1')} · "
             f"人员：{resource('operator', 'O1')} · 来源：{SOURCE_TYPE_LABELS[arrangement['source']]}"]
            + [f"实占开始：{day} {start}:00:00 · 实占结束：{day} {end}:00:00 · "
               f"设备：{resource('machine', machine)} · 人员：{resource('operator', operator)}"
               for start, end, machine, operator, _quantity in segments])

    prep_doc = detail(client, run_ref, "preparation", **query)
    prep = next(item for item in prep_doc["data"]["items"] if item["operation_ref"] == op_ref)
    assert len(prep["after"]["arrangement"]["occupied_segments"]) == len(reports)
    prep_export = client.get(BASE + "/runs/" + run_ref + "/decision/export", query_string=dict(
        query, section="preparation", format="csv", snapshot_ref=prep_doc["meta"]["snapshot_ref"]))
    assert prep_export.status_code == 200, prep_export.get_json()
    prep_cells = next(item for item in csv.DictReader(io.StringIO(prep_export.data.decode("utf-8-sig"))) if item["工序永久编号"] == op_ref)
    assert (prep_cells["基准安排记录"], prep_cells["所选安排记录"]) == (
        record(prep["before"]["arrangement"], ()), record(prep["after"]["arrangement"], reports))
    workspace = client.get(BASE + "/candidates/" + cand_ref + "/workspace")
    assert workspace.status_code == 200, workspace.get_json()
    candidate_export = client.get(BASE + "/candidates/" + cand_ref + "/export", query_string={
        "format": "csv", "snapshot_ref": workspace.get_json()["meta"]["snapshot_ref"]})
    assert candidate_export.status_code == 200, candidate_export.get_json()
    candidate_cells = next(item for item in csv.DictReader(io.StringIO(candidate_export.data.decode("utf-8-sig")))
                           if item["工序编号"] == "'" + op_ref)
    assert candidate_cells["设备名称"] == "'" + "、".join(labels)


def test_official_stability_metrics_and_changed_filter_count_only_active_operations_after_closeout(candidate_case):
    """B1 在第二轮排产起日前整批完工结案退出，B2 被候选挪到 9 月 10 日。正式基准对比下，调整工序与换设备工序两侧都只数
    仍在计划里的工序：差值可比，分别为 +1 与 0；工序明细筛“有调整”只列 B2，筛“移除”仍能查到结案退出的 B1。"""
    case = candidate_case
    case.batch("B2", due_date="2026-09-20")
    op_b2 = case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    adopter = service(case.conn)
    _, v1_cands = compute(case, case.settings("B1", "B2", start_date="2026-09-09"))
    checked = adopter.preview(v1_cands[0])
    assert checked["validation"]["can_adopt"] is True, checked
    v1 = adopter.adopt(v1_cands[0], checked["write_context"]["write_token"], "active-scope-closeout-v1", INTENT)
    reported = case.command("create", case.task(v1["data"]["official_plan"]["version"], case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2.0))
    assert reported["result"] == "committed", reported
    accepted = case.accept(key="active-scope-closeout-run-02", settings=case.settings("B1", "B2", start_date="2026-09-10"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, selected = result["run_ref"], result["candidates"][0]["candidate_ref"]
    client = api(case)
    query = {"comparison_mode": "admission_official", "selected_candidate_ref": selected}
    overview = decision(client, run_ref, **query)["data"]
    candidate = next(row for row in overview["candidates"] if row["candidate_ref"] == selected)
    for key, delta in (("changed_operation_count", 1), ("machine_change_count", 0)):
        assert overview["baseline"]["metrics"][key]["total_count"] == candidate["metrics"][key]["total_count"] == 1
        assert candidate["deltas"][key]["state"] == "comparable", candidate["deltas"][key]
        assert candidate["deltas"][key]["value"] == delta
    batch_rows_official = {row["batch_id"]: row for row in detail(client, run_ref, "batches", **query)["data"]["items"]}
    assert batch_rows_official["B1"]["operation_changes_state"] == "complete"
    assert batch_rows_official["B1"]["machine_change_count"] == 0
    assert batch_rows_official["B2"]["operation_changes_state"] == "complete"
    assert batch_rows_official["B2"]["machine_change_count"] == 0
    closed_op_ref, active_op_ref = operation_ref(case, case.op_id), operation_ref(case, op_b2)
    changed = detail(client, run_ref, "operations", **query, change_kind="changed")["data"]
    assert [row["operation_ref"] for row in changed["items"]] == [active_op_ref]
    assert changed["items"][0]["drill"]["selected"]["operation_ref"] == active_op_ref
    removed = detail(client, run_ref, "operations", **query, change_kind="removed")["data"]
    assert [row["operation_ref"] for row in removed["items"]] == [closed_op_ref]
    assert removed["items"][0]["drill"]["selected"] is None
    assert removed["items"][0]["drill"]["reference"]["operation_ref"] == closed_op_ref
    assert removed["items"][0]["drill"]["reference"]["reference_view"] is True
    prep_official = {row["operation_ref"]: row for row in detail(client, run_ref, "preparation", **query)["data"]["items"]}
    assert prep_official[closed_op_ref]["drill"]["selected"] is None
    assert prep_official[closed_op_ref]["drill"]["reference"]["operation_ref"] == closed_op_ref
    assert prep_official[closed_op_ref]["drill"]["reference"]["reference_view"] is True
    assert prep_official[active_op_ref]["drill"]["selected"]["operation_ref"] == active_op_ref
    cand_query = {"comparison_mode": "candidates", "selected_candidate_ref": selected, "reference_candidate_ref": selected}
    for section_name in ("operations", "preparation"):
        cand_rows = {row["operation_ref"]: row for row in detail(client, run_ref, section_name, **cand_query)["data"]["items"]}
        assert cand_rows[closed_op_ref]["drill"] == {"selected": None, "reference": None}
        assert cand_rows[active_op_ref]["drill"]["selected"]["operation_ref"] == active_op_ref


def test_official_changeover_out_of_scope_predecessor_drills_into_full_reference_workspace(candidate_case):
    """正式计划同一设备先后排 B1（T1）、B2（T2），下一轮仅受理 B2（默认 resource_view=selected_batches）：
    正式侧工种切换的前序钻取自动切到 full_candidate 并带 selected_row_ref，请求 reference-workspace 返回 200 且含 B1 安排。"""
    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','精车')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.conn.execute("UPDATE Batches SET quantity=1,due_date='2026-09-09' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1, due_date="2026-09-10")
    op_b2 = case.operation("B2", op_type_id="T2", op_type_name="精车", unit_us=HOUR_US, machine_id="M1", operator_id="O1")
    case.config(dispatch_mode="batch_order", sort_strategy="due_date_first")
    case.conn.commit()
    _, first_refs = compute(case, case.settings("B1", "B2", start_date="2026-09-09"))
    adopter = service(case.conn)
    preview = adopter.preview(first_refs[0])
    assert preview["validation"]["can_adopt"] is True, preview
    adopted = adopter.adopt(first_refs[0], preview["write_context"]["write_token"], "changeover-pred-v1", INTENT)
    official = adopted["data"]["official_plan"]
    saved = {
        row["op_id"]: row
        for row in case.conn.execute(
            "SELECT op_id,machine_id,start_time,end_time FROM Schedule WHERE version=?",
            (official["version"],),
        )
    }
    assert saved[case.op_id]["machine_id"] == saved[op_b2]["machine_id"] == "M1"
    assert saved[case.op_id]["end_time"] <= saved[op_b2]["start_time"]
    from tests.workbench.batch_support import withdraw_batch

    withdraw_batch(case.conn, "B1")
    accepted = case.accept(key="changeover-pred-b2-only", settings=case.settings("B2", start_date="2026-09-09"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, selected = result["run_ref"], result["candidates"][0]["candidate_ref"]
    client = api(case)
    op_b1_ref, op_b2_ref = operation_ref(case, case.op_id), operation_ref(case, op_b2)
    changeovers = detail(
        client,
        run_ref,
        "changeovers",
        comparison_mode="admission_official",
        selected_candidate_ref=selected,
    )["data"]
    assert changeovers["scope"]["resource_view"] == "selected_batches"
    ref_events = [row for row in changeovers["items"] if row["event_side"] == "reference"]
    assert len(ref_events) == 1
    event = ref_events[0]
    assert (event["previous_operation_ref"], event["next_operation_ref"]) == (op_b1_ref, op_b2_ref)
    prev_drill, next_drill = event["drill"]["previous"], event["drill"]["next"]
    assert prev_drill["reference_view"] is True
    assert prev_drill["resource_view"] == "full_candidate"
    assert prev_drill["selected_row_ref"] == event["previous_row_ref"]
    assert prev_drill["batch_ref"] == case.ref("batch", "B1")
    assert next_drill["resource_view"] == "selected_batches"
    assert next_drill["selected_row_ref"] == event["next_row_ref"]
    workspace = detail(
        client,
        run_ref,
        "reference-workspace",
        selected_candidate_ref=prev_drill["candidate_ref"],
        comparison_mode=prev_drill["comparison_mode"],
        resource_view=prev_drill["resource_view"],
        batch_ref=prev_drill["batch_ref"],
        range_start=prev_drill["range_start"],
        range_end=prev_drill["range_end"],
    )["data"]
    assert workspace["workspace_scope"]["resource_view"] == "full_candidate"
    assert any(
        task["operation_ref"] == op_b1_ref and task["row_ref"] == event["previous_row_ref"]
        for task in workspace["tasks"]
    )


def test_one_operation_pair_changing_over_on_two_machines_keeps_one_event_per_machine(candidate_case):
    """B1.op1（T1）与 B2.op1（T2）都分两段完工：B1 在 M1 08-09、M2 09-10，B2 在 M1 09-10、M2 10-11。
    候选按实占段分设备排换型序列：同一对父任务在 M1、M2 上各切换一次，两个事件的永久编号带设备与两端段序号互不撞号，
    M2 上的切换来自两道工序的第二段；钻取定位到各自的设备与段。"""
    case, day = candidate_case, "2026-09-09"
    add_pair(case, "M2", "O2")
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','精车')")
    case.conn.executemany("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T2')", (("M1",), ("M2",)))
    case.batch("B2")
    op_b2 = case.operation("B2", op_type_id="T2", op_type_name="精车")
    # B1 第 2 道（T2，未报工）让下一轮仍有可排工序；它排在 M1 上 B2 之后且同工种，不新增切换。
    case.operation("B1", seq=2, op_type_id="T2", op_type_name="精车")
    case.conn.commit()
    adopter = service(case.conn)
    _, v1_refs = compute(case, case.settings("B1", "B2", start_date=day))
    v1_preview = adopter.preview(v1_refs[0])
    assert v1_preview["validation"]["can_adopt"] is True, v1_preview
    v1 = adopter.adopt(v1_refs[0], v1_preview["write_context"]["write_token"], "pair-two-machines-v1", INTENT)
    version = v1["data"]["official_plan"]["version"]
    m1, m2 = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1, o2 = case.ref("operator", "O1"), case.ref("operator", "O2")
    for op_id, first_hour in ((case.op_id, 8), (op_b2, 9)):
        for quantity, hour, machine, operator in ((1, first_hour, m1, o1), (2, first_hour + 1, m2, o2)):
            outcome = case.command("create", case.task(version, op_id), case.values(
                quantity, actual_start=f"{day}T{hour:02d}:00:00", actual_end=f"{day}T{hour + 1:02d}:00:00",
                effective_processing_hours=1.0, actual_machine_ref=machine, actual_operator_ref=operator))
            assert outcome["result"] == "committed", outcome
    accepted = case.accept(key="pair-two-machines-run-2",
                           settings=case.settings("B1", "B2", start_date=day, completed_policy="preserve_actuals"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "complete", result
    run_ref, selected = result["run_ref"], result["candidates"][0]["candidate_ref"]
    client = api(case)
    query = {"selected_candidate_ref": selected, "reference_candidate_ref": selected}
    changeovers = detail(client, run_ref, "changeovers", **dict(query, event_side="selected"))["data"]
    previous_ref, next_ref = operation_ref(case, case.op_id), operation_ref(case, op_b2)
    events = {item["machine_ref"]: item for item in changeovers["items"]}
    assert set(events) == {m1, m2} and changeovers["page"]["total"] == 2
    assert len({item["event_ref"] for item in changeovers["items"]}) == 2
    previous_row, next_row = events[m1]["previous_row_ref"], events[m1]["next_row_ref"]
    for machine, segment in ((m1, 0), (m2, 1)):
        event = events[machine]
        assert (event["previous_operation_ref"], event["next_operation_ref"]) == (previous_ref, next_ref)
        # 同一对父任务行；第 2 台设备上的切换是两道工序各自第二段之间的切换。
        assert (event["previous_row_ref"], event["next_row_ref"]) == (previous_row, next_row)
        assert (event["previous_segment_index"], event["next_segment_index"]) == (segment, segment)
        assert event["event_ref"] == ":".join(("selected", machine, previous_row, str(segment), next_row, str(segment)))
        for name in ("previous", "next"):
            drill = event["drill"][name]
            assert (drill["resource_ref"], drill["selected_segment_index"]) == (machine, segment)
    assert {m1, m2} <= {item["ref"] for item in changeovers["filter_options"]["machines"]}
    on_m2 = detail(client, run_ref, "changeovers", **dict(query, event_side="selected", machine_ref=m2))["data"]
    assert [item["event_ref"] for item in on_m2["items"]] == [events[m2]["event_ref"]]
    summary = changeovers["summary"]["after"]["type_changeover_count"]
    assert summary["value"] == 2

    # 同一对工序跨两台设备产生 2 条换型（4 个端点）：分页钻取的包络读保存占用里两道安排各自的边界，导出不带钻取。
    # 读快照里只登记两侧的换型扫描，扫描与投影在快照外。
    with CandidateStore(case.conn).snapshot():
        src = DecisionSource(
            CandidateStore(case.conn),
            run_ref,
            admitted_query=admit_decision_query(selected_candidate_ref=selected, reference_candidate_ref=selected),
        )
        for key in ("reference", selected):
            src.materialize_changeovers(key)
    co_filters = {"event_side": "all", "machine_ref": None, "sort": "next_start", "order": "asc"}
    exported = src.changeovers.impacts(co_filters)
    assert len(exported) == 4 and all("drill" not in row for row in exported)
    paged, total = src.changeovers.paged_impacts(co_filters, offset=0, size=20)
    assert total == 4 and [row["event_ref"] for row in paged] == [row["event_ref"] for row in exported]
    assert all(row["drill"][name] is not None for row in paged for name in ("previous", "next"))
    # 每道安排的包络跨它在两台设备上的两段实绩。
    saved = src.side_occupancy(selected)
    assert [saved.row(ref)["bounds"] for ref in (previous_ref, next_ref)] == [
        (datetime.fromisoformat(f"{day}T{low:02d}:00:00"), datetime.fromisoformat(f"{day}T{low + 2:02d}:00:00"))
        for low in (8, 9)]


def test_batches_anchor_free_snapshot_cache_isolation_paged_delivery_and_operation_resource_codes(
    candidate_case, monkeypatch
):
    """Wave 2：/decision/batches 按页点查 side_deliveries、响应缓存区分不同阅读锚、交付汇总保真 not_applicable、
    /decision/operations 顶层交出设备/人员/供应商业务编码且不触碰 saved_run。"""
    from core.services.workbench.facts.decision_metrics import delivery_summary_from_coverage
    from data.repositories.workbench_run_repo import WorkbenchRunRepository

    # 1. delivery_summary_from_coverage 显式还原 state='not_applicable' 且不泄露 delivery_state
    cov = {
        "batch_count": 2,
        "complete_batch_count": 2,
        "incomplete_batch_count": 0,
        "deferred_batch_count": 0,
        "closed_out_batch_count": 0,
        "known_due_count": 0,
        "missing_due_count": 0,
        "unspecified_due_count": 2,
        "known_overdue_count": 0,
        "known_tardiness_hours": 0.0,
        "overdue_count": None,
        "total_tardiness_hours": None,
        "delivery_state": "not_applicable",
        "actual_delivery_batch_count": 0,
        "planned_delivery_batch_count": 2,
        "mixed_delivery_batch_count": 0,
    }
    restored = delivery_summary_from_coverage(cov)
    assert restored["state"] == "not_applicable"
    assert "delivery_state" not in restored

    # 2. 构造含同名设备/人员与外协供应商的排产轮次
    case = candidate_case
    add_pair(case, "M2", "O2")
    case.conn.execute("UPDATE Machines SET name='立式车床' WHERE machine_id IN ('M1','M2')")
    case.conn.execute("UPDATE Operators SET name='张工' WHERE operator_id IN ('O1','O2')")
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_EXT','电镀','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('SUP1','华东外协')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('SUP1','T_EXT')")
    case.conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P_EXT','外协零件')")
    case.conn.execute(
        "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
        "VALUES ('EG-SUP1','P_EXT',2,2,'separate',86400000000,'SUP1')"
    )
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,unit_us) "
        "VALUES ('P_EXT',1,'T1','Turning','internal',3600000000)"
    )
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,ext_us) "
        "VALUES ('P_EXT',2,'T_EXT','电镀','external','SUP1','EG-SUP1',86400000000)"
    )
    case.batch("B2", part_no="P_EXT", due_date="2026-09-25")
    case.operation("B2", seq=1, unit_us=HOUR_US, machine_id="M2", operator_id="O2")
    case.operation(
        "B2",
        seq=2,
        source="external",
        supplier_id="SUP1",
        ext_us=DAY_US,
        machine_id=None,
        operator_id=None,
        op_type_id="T_EXT",
        op_type_name="电镀",
        unit_us=None,
        setup_us=None,
    )
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2"))
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1_ref, o2_ref = case.ref("operator", "O1"), case.ref("operator", "O2")
    sup1_ref = case.ref("supplier", "SUP1")
    client = api(case)

    # 3. /decision/batches 响应缓存区分不同 selected_batch_ref，且共享去锚 snapshot_ref 翻页
    doc_b1 = detail(
        client,
        run_ref,
        "batches",
        selected_candidate_ref=refs[0],
        reference_candidate_ref=refs[0],
        size=20,
        selected_batch_ref=b1_ref,
    )
    doc_b2 = detail(
        client,
        run_ref,
        "batches",
        selected_candidate_ref=refs[0],
        reference_candidate_ref=refs[0],
        size=20,
        selected_batch_ref=b2_ref,
    )
    assert doc_b1["data"]["selected_batch"]["batch_ref"] == b1_ref
    assert doc_b2["data"]["selected_batch"]["batch_ref"] == b2_ref
    page2 = detail(
        client,
        run_ref,
        "batches",
        selected_candidate_ref=refs[0],
        reference_candidate_ref=refs[0],
        page=2,
        size=20,
        snapshot_ref=doc_b1["meta"]["snapshot_ref"],
    )
    assert page2["data"]["page"]["number"] == 2 and page2["data"]["items"] == []

    # 4. decision_details('batches') 不全侧解码 side_batch_details，且 decision_details('operations') 输出设备/人员/供应商编码而不读 saved_run
    def _forbid_full_batches(*args, **kwargs):
        raise AssertionError("side_batch_details should not be called on paged /decision/batches")

    monkeypatch.setattr(WorkbenchRunRepository, "side_batch_details", _forbid_full_batches)
    with CandidateStore(case.conn).snapshot():
        src = DecisionSource(
            CandidateStore(case.conn),
            run_ref,
            admitted_query=admit_decision_query(selected_candidate_ref=refs[0], reference_candidate_ref=refs[0]),
        )
        batch_data = decision_details(src, read_detail_page(
            src, admit_detail_filters(src, "batches", normalize_filters("batches", selected_batch_ref=b2_ref)), page=1, size=1
        ))
        assert len(batch_data["items"]) == 1 and batch_data["selected_batch"]["batch_ref"] == b2_ref
        op_data = decision_details(src, read_detail_page(
            src, admit_detail_filters(src, "operations", normalize_filters("operations", batch_ref=b2_ref)), page=1, size=20
        ))
        codes = op_data["resource_business_codes"]
        assert codes[m1_ref] == "M1" and codes[m2_ref] == "M2"
        assert codes[o1_ref] == "O1" and codes[o2_ref] == "O2"
        assert codes[sup1_ref] == "SUP1"
        assert src._archive is None
