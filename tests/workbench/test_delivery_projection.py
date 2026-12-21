"""Shared due and whole-chain contracts, including adopted and staged results."""

import csv
import json
from contextlib import nullcontext
from datetime import date, datetime
from io import BytesIO, StringIO

from openpyxl import load_workbook

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_plan_scope import PlanReadScope
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.plan.export import CSV_HEADERS, HEADERS, write_plan_export
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.run.candidate_analysis import read_candidate_analysis
from core.services.workbench.run.candidates import (
    WorkbenchRunCandidateQueryService,
    build_candidate_workspace_base,
    project_candidate_workspace_from_base,
)
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.dashboard_support import dashboard_case as _dashboard_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_decision_support import FIRST_READ
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from tests.workbench.trial_support import written_scenario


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


def test_unspecified_candidate_analysis_and_adopted_plan_share_projection(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='9999-12-31',part_name='零件'")
    case.conn.commit()
    _, refs = compute(case)
    candidate = refs[0]
    saved = case.conn.execute("SELECT artifact_json FROM WorkbenchRunCandidates WHERE candidate_ref=?", (candidate,)).fetchone()[0]
    with candidate_read_snapshot(case.conn):
        source, candidate_dto = WorkbenchRunCandidateQueryService(case.conn).load_workspace_source(candidate)
    base, _ = build_candidate_workspace_base(source, candidate_dto=candidate_dto)
    workspace = project_candidate_workspace_from_base(base, RunCandidateReadScope(candidate))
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
        loaded = reader.workspace(context, PlanReadScope(plan_ref))
    plan = loaded.project()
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
    assert tuple(rows[0]) == CSV_HEADERS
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
    with candidate_read_snapshot(case.conn):
        source, candidate_dto = WorkbenchRunCandidateQueryService(case.conn).load_workspace_source(refs[0])
    base, _ = build_candidate_workspace_base(source, candidate_dto=candidate_dto)
    workspace = project_candidate_workspace_from_base(base, RunCandidateReadScope(refs[0]))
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
        loaded = reader.workspace(context, PlanReadScope(plan["plan_ref"]))
    data = loaded.project()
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
        loaded = reader.workspace(context, PlanReadScope(plan_ref))
    published = loaded.project()
    expected = published["projections"]["delivery_risks"]
    assert expected["items"][0]["due_date"] == "2026-10-13" and expected["items"][0]["due_state"] == "specified"
    case.conn.execute("UPDATE Batches SET due_date='2026-12-31' WHERE batch_id='B1'")
    case.conn.commit()
    with reader.read_snapshot() as context:
        loaded = reader.workspace(context, PlanReadScope(plan_ref))
    plan = loaded.project()
    assert plan["projections"]["delivery_risks"] == expected


def test_plan_delivery_of_a_range_without_tasks_admits_nothing(candidate_case):
    """时间范围里没有任务时，交付准入为空：没有批次、待料工序、计划行与交付条目。"""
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
    with reader.read_snapshot() as context:
        entry, _ = context.selected(plan_ref)
        rows = context.scoped_rows(entry, scope)
        admission = admit_plan_delivery(context, entry, scope, scoped_rows=rows)
    assert rows == []
    assert (admission.batches, admission.deferred_operation_refs, list(admission.rows), admission.project().items) == (
        (), frozenset(), [], [])


def test_official_plan_delivery_and_export_mark_completed_actual_execution_seed(candidate_case):
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import preview

    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08',part_name='零件' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20", part_name="零件二")
    case.operation("B2", unit_us=3_600_000_000)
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
    cands = [row["candidate_ref"] for row in WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))["candidates"]]
    v2 = adopter.adopt(cands[0], preview(case, cands[0]), "plan-actual-adopt-v2", INTENT)["data"]["official_plan"]

    reader = WorkbenchPlanQueryService(case.conn)
    with reader.read_snapshot() as context:
        loaded = reader.workspace(context, PlanReadScope(v2["plan_ref"]))
    plan = loaded.project()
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
    """A10：三笔同交期订单次日 08:06、08:12、08:18 完工（延误 8.1/8.2/8.3h），草稿 GET、保存回执、方案重开的
    total_delay_hours / before_delivery_summary 均位级恒等于 24.6（任意排列的汇总见 ``test_delivery_kernel_contract``）。"""
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.trial_support import create, read_draft
    from tests.workbench.trial_support import service as trial_service

    # 端到端试调：三笔同交期订单分别于次日 08:06、08:12、08:18 完工，草稿 GET / 保存 / 重开位级恒等于 24.6。
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-09', quantity=1 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=360000000 WHERE id=?", (case.op_id,))
    case.batch("B2", due_date="2026-09-09", quantity=1)
    case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=720_000_000)
    case.batch("B3", due_date="2026-09-09", quantity=1)
    case.operation("B3", machine_id="M3", operator_id="O3", setup_us=0, unit_us=1_080_000_000)
    case.conn.commit()

    accepted = case.accept(key="a10-fsum-run-0001", settings=case.settings("B1", "B2", "B3", start_date="2026-09-10"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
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
        assert comp["delivery_summary"]["total_tardiness_us"] == 88_560_000_000, (label, comp)
        assert comp["before_delivery_summary"]["total_tardiness_us"] == 88_560_000_000, (label, comp)
