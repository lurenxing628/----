"""Shared due and whole-chain contracts, including adopted and staged results."""

import csv
import json
from contextlib import nullcontext
from datetime import date, datetime
from io import BytesIO, StringIO
from typing import Any, Optional

import pytest
from openpyxl import load_workbook

from core.infrastructure.transaction import TransactionManager
from core.models.batch import parse_stored_due_date
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_plan_scope import PlanReadScope
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.services.workbench.facts.delivery_projection import (
    DeliveryBatch,
    DeliveryTask,
    delivery_batch_comparison,
    delivery_pair_comparable,
    delivery_summary,
    known_delivery_batch_refs,
    project_delivery_batch,
)
from core.services.workbench.plan.export import HEADERS, write_plan_export
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.run.candidate_analysis import read_candidate_analysis
from core.services.workbench.run.candidates import WorkbenchRunCandidateQueryService
from tests.workbench.dashboard_support import dashboard_case as _dashboard_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_decision_support import FIRST_READ
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from tests.workbench.trial_support import written_scenario


def batch_delivery(due: Any = "2026-10-13", *, finish="2026-10-13T12:00:00", missing=False,
                   deferred=False, part_name: Optional[str] = "零件"):
    batch = {"batch_id": "B1", "part_no": "P1", "part_name": part_name, "due_date": due,
             "quantity": 3, "priority": "urgent"}
    item = DeliveryBatch(batch, parse_stored_due_date(due), "batch-ref", frozenset({"op-1", "op-2"} if missing else {"op-1"}),
                         (DeliveryTask("op-1", datetime.fromisoformat(finish)),), False, ())
    return project_delivery_batch(item, deferred_operation_refs=frozenset({"op-2"} if deferred else ()))


@pytest.mark.parametrize("due,state,risk,issue", [
    ("2026-10-13", "specified", "on_time", None),
    ("9999-12-31", "unspecified", "not_applicable", None),
    (None, "invalid", "unknown", "due_date_missing"),
    ("", "invalid", "unknown", "due_date_missing"),
    ("   ", "invalid", "unknown", "due_date_invalid"),
    ("2026-10-13 12:30:00", "invalid", "unknown", "due_date_invalid"),
    ("2026-02-30", "invalid", "unknown", "due_date_invalid"),
    (b"2026-10-13", "invalid", "unknown", "due_date_invalid"),
    (b"\xff\xfe", "invalid", "unknown", "due_date_invalid"),
])
def test_due_state_is_independent_of_whole_chain_completion(due, state, risk, issue):
    row = batch_delivery(due, part_name=None)
    assert row["due_state"] == state and row["risk"] == risk and row["due_issue"] == issue
    assert row["schedule_complete"] and row["completion_state"] == row["completeness"] == "complete"
    assert row["planned_finish"] == "2026-10-13T12:00:00"
    assert row["delay_hours"] == (0 if state == "specified" else None)
    assert "part_label_missing" in row["issues"]
    if issue:
        assert issue in row["issues"]


def test_due_coverage_excludes_unspecified_and_keeps_invalid_in_unknown():
    rows = [batch_delivery(), batch_delivery(finish="2026-10-14T00:00:00.000001"),
            batch_delivery(missing=True, deferred=True), batch_delivery(None), batch_delivery("9999-12-31")]
    for index, row in enumerate(rows):
        row["batch_ref"] = str(index)
    summary = delivery_summary(rows)
    assert summary["state"] == "partial"
    assert (summary["due_eligible_count"], summary["excluded_due_count"], summary["invalid_due_count"]) == (3, 1, 1)
    assert (summary["due_evaluation_count"], summary["known_due_count"], summary["unknown_due_count"]) == (4, 2, 2)
    assert summary["overdue_count"] is summary["total_tardiness_hours"] is None
    assert summary["known_overdue_count"] == 1 and summary["known_tardiness_hours"] > 0
    assert summary["deferred_batch_count"] == 1
    assert not {"complete_batch_refs", "deferred_batch_refs", "known_batch_refs", "unknown_batch_refs"}.intersection(summary)
    assert known_delivery_batch_refs(rows) == ["0", "1"]
    not_applicable = delivery_summary([rows[-1]])
    assert not_applicable["state"] == "not_applicable"
    assert not_applicable["overdue_count"] is not_applicable["total_tardiness_hours"] is not_applicable["known_tardiness_hours"] is None
    assert delivery_summary([rows[3]])["state"] == "unavailable"


def test_dashboard_unspecified_due_is_excluded_from_evaluation_gaps(dashboard_case):
    case = dashboard_case
    case.conn.execute("UPDATE Batches SET due_date='9999-12-31' WHERE batch_id='DB1'")
    # 交期改动随下一版正式计划发布进入版本批头；值班台按当前正式版的批头判定。
    case.plan(2)
    case.conn.commit()
    _, data = case.read()
    summary = data["categories"]["delivery"]
    assert summary["state"] == "not_applicable" and summary["risk_count"] is None
    assert summary["unknown_count"] == summary["assessed_count"] == summary["due_eligible_count"] == 0
    assert summary["excluded_due_count"] == 1 and summary["evaluation_gaps"] == []


def test_legal_material_deferral_is_distinct_from_ordinary_omission():
    deferred = batch_delivery(missing=True, deferred=True)
    omitted = batch_delivery(missing=True)
    assert deferred["completion_state"] == "deferred"
    assert (deferred["deferred_operation_count"], deferred["ordinary_unscheduled_operation_count"]) == (1, 0)
    assert omitted["completion_state"] == "incomplete"
    assert (omitted["deferred_operation_count"], omitted["ordinary_unscheduled_operation_count"]) == (0, 1)
    for row in (deferred, omitted):
        assert not row["schedule_complete"] and row["planned_finish"] is row["delay_hours"] is None
        assert row["partial_planned_finish"] == "2026-10-13T12:00:00"
        assert row["risk"] == "unknown"


def test_delivery_difference_uses_only_whole_batch_finishes_and_unrounded_tardiness():
    before = batch_delivery(finish="2026-10-14T00:00:00.000001")
    after = batch_delivery()
    comparable, change = delivery_batch_comparison(before, after)
    assert comparable is True
    assert change["delay_delta_hours"] < 0 and change["finish_delta_hours"] < 0
    assert change["change_kinds"] == ["earlier", "relieved_overdue"]
    comparable_partial, partial = delivery_batch_comparison(after, batch_delivery(missing=True))
    assert comparable_partial is True
    assert partial["finish_delta_hours"] is partial["delay_delta_hours"] is None
    assert partial["change_kinds"] == ["completion_worsened"]


def test_unspecified_candidate_analysis_and_adopted_plan_share_projection(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='9999-12-31',part_name='零件'")
    case.conn.commit()
    _, refs = compute(case)
    candidate = refs[0]
    saved = case.conn.execute("SELECT artifact_json FROM WorkbenchRunCandidates WHERE candidate_ref=?", (candidate,)).fetchone()[0]
    workspace, _ = WorkbenchRunCandidateQueryService(case.conn).workspace(
        RunCandidateReadScope(candidate), bind_snapshot=lambda scope, state: state, continuation=False
    )
    assert workspace["delivery_risks"]["items"][0]["risk"] == "not_applicable"
    assert workspace["delivery_risks"]["summary"]["state"] == "not_applicable"
    analysis, _ = read_candidate_analysis(case.conn, candidate, **FIRST_READ)
    for key in ("overdue_count", "total_tardiness_hours"):
        assert analysis["metrics"][key]["state"] == "not_applicable" and analysis["metrics"][key]["value"] is None
    assert json.loads(saved) == json.loads(case.conn.execute("SELECT artifact_json FROM WorkbenchRunCandidates WHERE candidate_ref=?", (candidate,)).fetchone()[0])
    adopter = service(case.conn)
    preview = adopter.preview(candidate)
    assert preview["validation"]["can_adopt"]
    result = adopter.adopt(candidate, preview["write_context"]["write_token"], "delivery-unspecified-adopt", INTENT)
    plan_ref = result["data"]["official_plan"]["plan_ref"]
    reader = WorkbenchPlanQueryService(case.conn)
    with reader.read_snapshot() as context:
        plan, _ = reader.workspace(context, PlanReadScope(plan_ref))
    projection = plan["projections"]["delivery_risks"]
    assert projection["state"] == projection["summary"]["state"] == "not_applicable"
    assert projection["items"][0]["due_state"] == "unspecified"
    assert projection["items"][0]["schedule_complete"]
    assert projection["summary"]["due_eligible_count"] == 0 and projection["summary"]["excluded_due_count"] == 1
    item = projection["items"][0]
    snapshot = {"snapshot_ref": "unspecified-plan-export", "as_of": "2026-09-10T12:00:00"}
    exported = write_plan_export(plan, snapshot, "csv")
    rows = list(csv.DictReader(StringIO(exported.content.decode("utf-8-sig"))))
    assert len(rows) == exported.row_count == plan["task_count"]
    assert tuple(rows[0]) == HEADERS
    for row in rows:
        assert row["交付风险"] == "'未指定交期"
        assert row["预计完工"] == "'" + item["planned_finish"].replace("T", " ")
        assert row["交期"] == "'9999-12-31"
        assert all(row[key] == r"'\N" for key in ("交期截止（不含）", "超期小时", "超期天数"))
    workbook = load_workbook(BytesIO(write_plan_export(plan, snapshot, "xlsx").content), read_only=True)
    try:
        values = list(workbook.worksheets[0].iter_rows(values_only=True))
        assert values[0] == HEADERS and len(values) == plan["task_count"] + 1
        for value in values[1:]:
            row = dict(zip(HEADERS, value))
            assert row["交付风险"] == "未指定交期"
            assert row["预计完工"] == item["planned_finish"].replace("T", " ")
            assert row["交期"] == "9999-12-31"
            assert all(row[key] == r"\N" for key in ("交期截止（不含）", "超期小时", "超期天数"))
    finally:
        workbook.close()


def test_stage_adoption_keeps_deferred_operation_evidence(candidate_case):
    case = candidate_case
    second = case.operation(seq=2)
    case.batch("B2")
    third = case.operation(batch_id="B2", op_code="B2-1")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        for batch_id, operation_id in (("B1", second), ("B2", third)):
            operation_ref = case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(operation_id),)).fetchone()[0]
            batch_ref = case.ref("batch", batch_id)
            scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True, mode="single_instance", target_ref=batch_ref)
            WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({"removed_keys": [], "rows": [{
                "row_key": None, "material_ref": case.ref("material", "STEEL"), "required_quantity": 3,
                "available_quantity": 0, "operation_ref": operation_ref, "arrivals": []}]}))
    _, refs = compute(case, case.settings(material_strategy="stage", batch_refs=[case.ref("batch", "B1"), case.ref("batch", "B2")]))
    assert refs
    workspace, _ = WorkbenchRunCandidateQueryService(case.conn).workspace(
        RunCandidateReadScope(refs[0]), bind_snapshot=lambda scope, state: state, continuation=False
    )
    assert len(workspace["delivery_risks"]["items"]) == 2
    assert all(batch["completion_state"] == "deferred" and batch["ordinary_unscheduled_operation_count"] == 0
               for batch in workspace["delivery_risks"]["items"])
    adopter = service(case.conn)
    preview = adopter.preview(refs[0])
    assert preview["validation"]["can_adopt"], preview
    result = adopter.adopt(refs[0], preview["write_context"]["write_token"], "delivery-stage-adoption", INTENT)
    plan = result["data"]["official_plan"]
    deferred = case.conn.execute(
        "SELECT d.operation_ref, d.batch_id, d.reason FROM ScheduleDeferredOperations d"
        " WHERE d.version=? ORDER BY d.batch_id", (plan["version"],)
    ).fetchall()
    live_ref = {operation_id: case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(operation_id),)
    ).fetchone()[0] for operation_id in (second, third)}
    assert [tuple(row) for row in deferred] == [
        (live_ref[second], "B1", "material_not_ready"), (live_ref[third], "B2", "material_not_ready"),
    ]
    reader = WorkbenchPlanQueryService(case.conn)
    with reader.read_snapshot() as context:
        data, _ = reader.workspace(context, PlanReadScope(plan["plan_ref"]))
    items = data["projections"]["delivery_risks"]["items"]
    assert {batch["batch_id"] for batch in items} == {"B1", "B2"}
    assert all(batch["completion_state"] == "deferred" and batch["risk"] == "unknown" for batch in items)
    assert all(batch["planned_finish"] is batch["delay_hours"] is None for batch in items)
    b2_delivery = next(batch for batch in items if batch["batch_id"] == "B2")
    assert b2_delivery["scheduled_operation_count"] == 0 and "task_count" not in b2_delivery
    # 导出的交付风险、工序安排与计划详情同一格同词：待料批次写“因缺料暂未安排”，不并成“有工序未安排”。
    snapshot = {"snapshot_ref": "stage-plan-export", "as_of": "2026-09-10T12:00:00"}
    rows = list(csv.DictReader(StringIO(write_plan_export(data, snapshot, "csv").content.decode("utf-8-sig"))))
    assert {(row["批次编号"], row["交付风险"], row["工序安排"]) for row in rows} == {("'B1", "'交付待确认", "'因缺料暂未安排")}
    dashboard = WorkbenchDashboardService(case.conn)
    with dashboard.read_snapshot():
        sources = dashboard.load(datetime(2026, 9, 10, 12))
    data = dashboard.project(sources)
    assert data["categories"]["delivery"]["unknown_count"] == 2
    assert {row["source_ref"] for row in data["categories"]["delivery"]["evaluation_gaps"]} == {
        batch["batch_ref"] for batch in items}


def test_plan_workspace_delivery_reads_the_due_date_the_version_published(candidate_case):
    """已发布版本的交付风险按发布时冻结的版本批头交期判定：发布后批次改了交期，回看这一版仍是发布时的交期与风险。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='2026-10-13',part_name='零件' WHERE batch_id='B1'")
    case.conn.commit()
    _, refs = compute(case)
    adopter = service(case.conn)
    preview = adopter.preview(refs[0])
    assert preview["validation"]["can_adopt"]
    adopted = adopter.adopt(refs[0], preview["write_context"]["write_token"], "delivery-due-change-adopt", INTENT)
    plan_ref = adopted["data"]["official_plan"]["plan_ref"]
    reader = WorkbenchPlanQueryService(case.conn)
    with reader.read_snapshot() as context:
        published, _ = reader.workspace(context, PlanReadScope(plan_ref))
    expected = published["projections"]["delivery_risks"]
    assert expected["items"][0]["due_date"] == "2026-10-13" and expected["items"][0]["due_state"] == "specified"
    case.conn.execute("UPDATE Batches SET due_date='2026-12-31' WHERE batch_id='B1'")
    case.conn.commit()
    with reader.read_snapshot() as context:
        plan, _ = reader.workspace(context, PlanReadScope(plan_ref))
    assert plan["projections"]["delivery_risks"] == expected


def test_plan_delivery_of_a_range_without_tasks_reads_nothing_more(candidate_case):
    """时间范围里没有任务时，交付不取任何批次，也不再查这一版的批次头、计划行和待料工序。"""
    from core.services.workbench.plan.delivery import admit_plan_delivery

    case = candidate_case
    _, refs = compute(case)
    adopter = service(case.conn)
    preview = adopter.preview(refs[0])
    assert preview["validation"]["can_adopt"]
    adopted = adopter.adopt(refs[0], preview["write_context"]["write_token"], "delivery-empty-range-adopt", INTENT)
    plan_ref = adopted["data"]["official_plan"]["plan_ref"]
    reader = WorkbenchPlanQueryService(case.conn)
    scope = PlanReadScope(plan_ref, range_start="2027-01-04T00:00:00", range_end="2027-01-05T00:00:00")
    statements = []
    with reader.read_snapshot() as context:
        entry, _ = context.selected(plan_ref)
        rows = context.scoped_rows(entry, scope)
        case.conn.set_trace_callback(statements.append)
        try:
            admission = admit_plan_delivery(context, entry, scope, scoped_rows=rows)
        finally:
            case.conn.set_trace_callback(None)
    assert rows == []
    assert (admission.batches, admission.deferred_operation_refs, list(admission.rows), admission.items()) == (
        (), frozenset(), [], [])
    assert statements == []


def test_delivery_source_tri_state_comparability():
    batch = {"batch_id": "B1", "part_no": "P1", "part_name": "零件", "due_date": "2026-10-13",
             "quantity": 3, "priority": "normal"}
    t1 = (DeliveryTask("op-1", datetime(2026, 10, 14, 10, 0)),)
    t2 = (DeliveryTask("op-1", datetime(2026, 10, 14, 12, 0)),)
    due = parse_stored_due_date(batch["due_date"])
    planned = project_delivery_batch(DeliveryBatch(batch, due, "b1", frozenset({"op-1"}), t1, False, ()),
                                     deferred_operation_refs=frozenset())
    completed = project_delivery_batch(
        DeliveryBatch(batch, due, "b1", frozenset({"op-1"}), t1, False, (), actual_operation_refs=frozenset({"op-1"})),
        deferred_operation_refs=frozenset(),
    )
    completed_changed = project_delivery_batch(
        DeliveryBatch(batch, due, "b1", frozenset({"op-1"}), t2, False, (), actual_operation_refs=frozenset({"op-1"})),
        deferred_operation_refs=frozenset(),
    )
    closed_out = project_delivery_batch(
        DeliveryBatch(batch, due, "b2", frozenset({"op-1"}), t1, False, (), closed_out_operation_refs=frozenset({"op-1"})),
        deferred_operation_refs=frozenset(),
    )
    assert planned["delivery_source"] == "planned"
    assert completed["delivery_source"] == "completed_actual"
    assert closed_out["delivery_source"] == "closed_out_actual"
    summary = delivery_summary([planned, completed, closed_out])
    assert summary["complete_batch_count"] == 2
    assert summary["completed_actual_batch_count"] == 1
    assert summary["closed_out_batch_count"] == 1
    assert delivery_pair_comparable(planned, completed) is False
    assert delivery_batch_comparison(planned, completed) == (
        False,
        {"finish_delta_hours": None, "delay_delta_hours": None, "change_kinds": ["unknown"]},
    )
    assert delivery_pair_comparable(completed, completed) is True
    assert delivery_pair_comparable(completed, completed_changed) is False


def test_official_plan_delivery_and_export_mark_completed_actual_execution_seed(candidate_case):
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import preview

    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08',part_name='零件' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20", part_name="零件二")
    case.operation("B2", unit_hours=1.0)
    case.conn.commit()
    adopter = service(case.conn)
    _, v1_cands = compute(case, case.settings("B1", "B2", start_date="2026-09-09"))
    v1 = adopter.adopt(v1_cands[0], preview(case, v1_cands[0]), "plan-actual-adopt-v1", INTENT)["data"]["official_plan"]
    # B1 在窗口内（09-09 14:00）完工，重排仍留在计划内作为 execution_seed（非结案退出）。
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T14:00:00", effective_processing_hours=6.0),
    )
    accepted = case.accept(key="plan-actual-run-02", settings=case.settings("B1", "B2", start_date="2026-09-09"))
    cands = [row["candidate_ref"] for row in WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))["candidates"]]
    v2 = adopter.adopt(cands[0], preview(case, cands[0]), "plan-actual-adopt-v2", INTENT)["data"]["official_plan"]

    reader = WorkbenchPlanQueryService(case.conn)
    with reader.read_snapshot() as context:
        plan, _ = reader.workspace(context, PlanReadScope(v2["plan_ref"]))
    delivery = plan["projections"]["delivery_risks"]
    assert delivery["summary"]["completed_actual_batch_count"] == 1
    assert delivery["summary"]["closed_out_batch_count"] == 0
    assert delivery["summary"]["complete_batch_count"] == 2
    assert delivery["basis"]["actual_completion"] == "completed_actual_batches"
    assert delivery["basis"]["actual_delivery"] == "completed_actual_batches"
    by_batch = {row["batch_id"]: row for row in delivery["items"]}
    assert by_batch["B1"]["delivery_source"] == "completed_actual"
    assert by_batch["B2"]["delivery_source"] == "planned"

    snapshot = {"snapshot_ref": "completed-actual-plan-export", "as_of": "2026-09-09T15:00:00"}
    csv_rows = {
        row["批次编号"]: row
        for row in csv.DictReader(StringIO(write_plan_export(plan, snapshot, "csv").content.decode("utf-8-sig")))
    }
    assert csv_rows["'B1"]["交付风险"] == "'实际超期"
    assert csv_rows["'B1"]["预计完工"] == "'报工确认完工：2026-09-09 14:00:00"
    assert csv_rows["'B1"]["工序安排"] == "'已完工固定"
    assert csv_rows["'B2"]["交付风险"] == "'预计按期"
    assert csv_rows["'B2"]["工序安排"] == "'工序已排齐"
    workbook = load_workbook(BytesIO(write_plan_export(plan, snapshot, "xlsx").content), read_only=True)
    try:
        values = list(workbook.worksheets[0].iter_rows(values_only=True))
        xlsx_rows = {dict(zip(HEADERS, row))["批次编号"]: dict(zip(HEADERS, row)) for row in values[1:]}
        assert xlsx_rows["B1"]["交付风险"] == "实际超期"
        assert xlsx_rows["B1"]["预计完工"] == "报工确认完工：2026-09-09 14:00:00"
        assert xlsx_rows["B1"]["工序安排"] == "已完工固定"
        assert xlsx_rows["B2"]["交付风险"] == "预计按期"
    finally:
        workbook.close()


def test_a10_delivery_summary_and_trial_comparison_use_order_invariant_fsum(trial_case):
    """A10：三笔同交期订单次日 08:06、08:12、08:18 完工（延误 8.1/8.2/8.3h），
    任意排列的 delivery_summary 与草稿 GET、保存回执、方案重开的 total_delay_hours / before_delivery_summary 均位级恒等于 24.6。"""
    import itertools

    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.trial_support import create, read_draft
    from tests.workbench.trial_support import service as trial_service

    # 1. 纯函数任意排列位级稳定为 24.6。
    sample_rows = [
        batch_delivery("2026-09-09", finish="2026-09-10T08:06:00"),
        batch_delivery("2026-09-09", finish="2026-09-10T08:12:00"),
        batch_delivery("2026-09-09", finish="2026-09-10T08:18:00"),
    ]
    for perm in itertools.permutations(sample_rows):
        summary = delivery_summary(list(perm))
        assert summary["total_tardiness_hours"] == 24.6
        assert summary["known_tardiness_hours"] == 24.6

    # 2. 端到端试调：三笔同交期订单分别于次日 08:06、08:12、08:18 完工，草稿 GET / 保存 / 重开位级恒等于 24.6。
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-09', quantity=1 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=0.1 WHERE id=?", (case.op_id,))
    case.batch("B2", due_date="2026-09-09", quantity=1)
    case.operation("B2", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=0.2)
    case.batch("B3", due_date="2026-09-09", quantity=1)
    case.operation("B3", machine_id="M3", operator_id="O3", setup_hours=0, unit_hours=0.3)
    case.conn.commit()

    accepted = case.accept(key="a10-fsum-run-0001", settings=case.settings("B1", "B2", "B3", start_date="2026-09-10"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    cand_ref = run["candidates"][0]["candidate_ref"]
    adopter = service(case.conn)
    checked = adopter.preview(cand_ref)
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    v1 = adopter.adopt(cand_ref, checked["write_context"]["write_token"], "a10-fsum-adopt-0001", INTENT)["data"]["official_plan"]

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="a10-fsum-trial-create")
    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(trial_service(case.conn), trial_service(case.conn).save(
        reread["draft_ref"], {"name": "A10 fsum"}, reread["write_context"]["write_token"], "a10-fsum-trial-save"
    ))

    for label, view in (("draft_get", reread), ("scenario_get", saved)):
        comp = view["comparison"]
        assert comp["total_delay_hours"] == 24.6, (label, comp)
        assert comp["delivery_summary"]["total_tardiness_hours"] == 24.6, (label, comp)
        assert comp["before_delivery_summary"]["total_tardiness_hours"] == 24.6, (label, comp)
