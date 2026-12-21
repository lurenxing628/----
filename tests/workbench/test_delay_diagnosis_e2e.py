"""超期诊断端到端与内核契约测试：覆盖五大业务载体、全套后端导出、K>1 饱和、障碍前工时不足、
日历越界/历史缺口、临界超期（delay_us==0 与 <60s）、值班台防 409 隔离及全部 24 组导航白名单校验。"""

import csv
import io
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Mapping, Optional

from flask import Blueprint, Flask, g
from openpyxl import load_workbook
from werkzeug.datastructures import MultiDict

from core.infrastructure.transaction import TransactionManager
from core.infrastructure.wire_codec import (
    DELAY_EVIDENCE_MACHINE_BUSY,
    DELAY_GATE_READY,
    DELAY_PHASE_GAP,
    DELAY_PHASE_PLANNED_WORKING,
    DELAY_ROLE_EXTERNAL,
    DELAY_ROLE_EXTERNAL_ACTUAL,
    DELAY_ROLE_PAUSED,
    DELAY_ROLE_PLANNED,
    DelayBucketRow,
    DelayResultRow,
)
from core.models.batch import parse_stored_due_date
from core.models.calendar_periods import PeriodFactsCache
from core.models.duration import HOUR_US
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_plan_scope import PlanReadScope
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.models.workbench_terms import DELAY_DIAGNOSIS_EXPORT_HEADERS, DELAY_DIAGNOSIS_SECTION_LABELS
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.calendar_inputs import CalendarContextEncoder, CalendarRows
from core.services.workbench.facts.candidate_delivery import last_operations
from core.services.workbench.facts.delay_diagnosis import (
    DelayDiagnosisRequest,
    DelayNodeSegmentSpec,
    DelayNodeSpec,
    DelaySegmentResources,
    DelaySourceMember,
)
from core.services.workbench.facts.delay_diagnosis_copy import (
    admit_public_delay_diagnosis,
    attach_check_targets,
    build_actual_overdue_diagnosis,
    build_due_changed_planned_overdue_diagnosis,
    build_non_kernel_diagnosis,
    build_unscheduled_overdue_diagnosis,
    format_kernel_planned_diagnosis,
)
from core.services.workbench.facts.delay_diagnosis_sources import (
    register_run_candidate_delay,
    run_delivery_and_diagnosis_frame,
    run_process_relations,
)
from core.services.workbench.facts.delivery_projection import DeliveryBatch, DeliveryRequest, DeliveryTask
from core.services.workbench.facts.preflight_dependencies import material_deferred_reasons
from core.services.workbench.plan.export import CSV_HEADERS as PLAN_CSV_HEADERS
from core.services.workbench.plan.export import HEADERS as PLAN_XLSX_HEADERS
from core.services.workbench.plan.export import write_plan_export
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.run.candidate_export import CSV_HEADERS as CANDIDATE_CSV_HEADERS
from core.services.workbench.run.candidate_export import HEADERS as CANDIDATE_XLSX_HEADERS
from core.services.workbench.run.candidate_export import write_run_candidate_export
from core.services.workbench.run.candidates import (
    WorkbenchRunCandidateQueryService,
    build_candidate_workspace_base,
    project_candidate_workspace_from_base,
)
from core.services.workbench.run.decision_export import BATCH_HEADERS as DECISION_BATCH_HEADERS
from core.services.workbench.run.decision_export import write_run_decision_export
from core.services.workbench.run.decision_queries import load_decision_details, normalize_filters
from core.services.workbench.run.decision_source import admit_decision_query
from core.shared.local_datetime import datetime_to_us
from tests.workbench.dashboard_support import dashboard_case as _dashboard_case  # noqa: F401
from tests.workbench.dashboard_support import follow
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_decision_support import FIRST_READ, read_view
from tests.workbench.trial_adoption_support import service as trial_adoption_service
from tests.workbench.trial_support import batch_command, changed, create, scenario_view, written_scenario
from tests.workbench.trial_support import service as trial_service
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from web.routes.workbench.navigation_boot import read_navigation
from web.routes.workbench.navigation_metadata import NAVIGATION_RULES
from web.routes.workbench.reports import register_report_routes
from web.runtime_host import install_wall_clock

_HEX48_RE = re.compile(r"[0-9a-f]{48}")
_REQUIRED_DIAG_KEYS = {
    "kind",
    "basis",
    "summary",
    "explanation",
    "gap_text",
    "suggestion",
    "confirmed_items",
    "possible_clues",
    "ledger_items",
    "data_gaps",
    "check_targets",
}
_VALID_KINDS = {
    "planned_overdue",
    "actual_overdue",
    "unscheduled_overdue",
    "incomplete",
    "invalid_due",
    "unresolved",
    "legacy_unrecorded",
}
_VALID_BASES = {"run_admission", "trial_live", "trial_saved", "official_archive", "report_live"}


def _assert_public_diagnosis(
    diag: Optional[Mapping[str, Any]],
    *,
    expected_kind: Optional[str] = None,
    expected_basis: Optional[str] = None,
) -> Mapping[str, Any]:
    assert isinstance(diag, Mapping), f"Expected delay_diagnosis dict, got {diag!r}"
    assert set(diag.keys()) == _REQUIRED_DIAG_KEYS
    assert "nav_facts" not in diag
    assert diag["kind"] in _VALID_KINDS
    assert diag["basis"] in _VALID_BASES
    if expected_kind is not None:
        assert diag["kind"] == expected_kind, diag
    if expected_basis is not None:
        assert diag["basis"] == expected_basis, diag

    # 可见正文严禁泄露 48 位十六进制内部编号，编号只允许放在 references 列表中。
    visible_texts = [diag["summary"], diag["explanation"], diag["gap_text"], diag["suggestion"]]
    for item in diag["confirmed_items"] + diag["possible_clues"]:
        assert set(item.keys()) == {"code", "label", "detail", "duration_hours", "duration_text", "references"}
        if item["duration_hours"] is not None:
            assert isinstance(item["duration_text"], str) and item["duration_text"]
            if item["duration_hours"] > 0:
                assert item["duration_text"] != "0.0 小时"
                assert not re.search(r"(?<!\d)0\.0 小时", item["detail"]), item["detail"]
        else:
            assert item["duration_text"] is None
        visible_texts.extend((item["label"], item["detail"]))
        for ref in item["references"]:
            assert set(ref.keys()) == {"label", "value"}
    for ledger_item in diag["ledger_items"]:
        assert set(ledger_item.keys()) == {"phase", "label", "duration_hours", "duration_text"}
        assert isinstance(ledger_item["duration_text"], str) and ledger_item["duration_text"]
        if ledger_item["duration_hours"] > 0:
            assert ledger_item["duration_text"] != "0.0 小时"
    for gap in diag["data_gaps"]:
        assert set(gap.keys()) == {"code", "message"}
        visible_texts.append(gap["message"])
    for text in visible_texts:
        assert isinstance(text, str) and text.strip(), f"Empty text in {diag!r}"
        assert not _HEX48_RE.search(text), f"48-hex ref leaked into visible text: {text!r}"

    # 每条定位目标必为 enabled=True 且 reason=None，通过后端唯一 read_navigation 准入器，且同一 check_targets 绝不出现重名按钮。
    target_labels = [target["label"] for target in diag["check_targets"]]
    assert len(target_labels) == len(set(target_labels)), f"Duplicate check_target labels: {diag['check_targets']!r}"
    for target in diag["check_targets"]:
        assert set(target.keys()) == {"label", "view", "context", "locate_board", "enabled", "reason"}
        assert not _HEX48_RE.search(target["label"])
        assert target["enabled"] is True and target["reason"] is None, target
        rule = NAVIGATION_RULES[target["view"]]
        if rule["url"]:
            payload = json.dumps({"version": 1, "view": target["view"], "context": target["context"]}, ensure_ascii=False)
            admitted = read_navigation(target["view"], MultiDict([("nav", payload)]))
            assert admitted is not None, f"Navigation target rejected by read_navigation: {target!r}"
            assert admitted["view"] == target["view"]
        else:
            envelope = {
                "version": 1,
                "view": "batches",
                "context": {"return_to": {"view": target["view"], "context": target["context"]}},
            }
            admitted = read_navigation("batches", MultiDict([("nav", json.dumps(envelope, ensure_ascii=False))]))
            assert admitted is not None, f"In-app navigation target rejected by read_navigation(return_to): {target!r}"
            assert admitted["context"]["return_to"]["view"] == target["view"]
        if target["view"] == "process":
            assert "downtime_ref" not in target["context"]
        if target["view"] == "batches":
            assert target["context"].get("focus") != "due"
        if target["view"] == "outsourcing":
            assert "outsourcing_ref" in target["context"] or not (
                "batch_ref" in target["context"] and "operation_ref" in target["context"]
            )
    return diag


_FORBIDDEN_OFFICIAL_ARCHIVE_TABLES = frozenset({
    "WorkbenchRunJobs",
    "WorkbenchRunCandidates",
    "WorkbenchRunSideBatches",
    "WorkbenchTrialDrafts",
    "WorkbenchTrialScenarios",
    "WorkbenchPlanImpacts",
    "OperationExecutionPauses",
})


@contextmanager
def _observed_read_tables(conn: sqlite3.Connection):
    tables = set()

    def _authorize(action, table, _column, _database, _trigger):
        if action == sqlite3.SQLITE_READ and table and not table.startswith("sqlite_"):
            tables.add(table)
        return sqlite3.SQLITE_OK

    conn.set_authorizer(_authorize)
    try:
        yield tables
    finally:
        conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)


def _make_report_client(conn, *, now: datetime):
    app = Flask("delay-diagnosis-report-e2e")
    install_wall_clock(app, lambda: now)
    app.config.update(TESTING=True, SECRET_KEY="delay-diagnosis-report-e2e-key")
    bp = Blueprint("delay_diag_reports", __name__)
    register_report_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind_db():
        g.db = conn

    return app.test_client()


def test_terms_and_headers_match_frozen_contract():
    assert DELAY_DIAGNOSIS_EXPORT_HEADERS == ("超期概况", "已确认情况与可能线索", "资料缺项", "建议先核对")
    assert DELAY_DIAGNOSIS_SECTION_LABELS == {
        "title": "超期核对",
        "summary": "超期概况",
        "confirmed": "已确认情况",
        "clues": "可能线索",
        "ledger": "时间明细",
        "gaps": "资料缺项",
        "suggestion": "建议先核对",
        "overlap_note": "同一时段可能有多种情况，各项时长不能相加。",
    }
    assert PLAN_CSV_HEADERS[-4:] == DELAY_DIAGNOSIS_EXPORT_HEADERS
    assert CANDIDATE_CSV_HEADERS[-4:] == DELAY_DIAGNOSIS_EXPORT_HEADERS
    assert DECISION_BATCH_HEADERS[-4:] == DELAY_DIAGNOSIS_EXPORT_HEADERS


def test_five_carriers_and_backend_exports_end_to_end(candidate_case):
    """端到端跑通候选、排产决策（含旧记录缺键回退）、正式计划（含窄窗重读）、报表超期清单及全套 CSV/XLSX 导出。"""
    case = candidate_case
    # B1 交期设在排产起点前一天，确保计划超期（planned_overdue）；B1 加 2 道工序以验证 CSV 仅首行写诊断 4 列。
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08', part_name='主体轴' WHERE batch_id='B1'")
    case.operation("B1", seq=2, op_code="OP-2", unit_us=HOUR_US)
    # B2 按期排齐 -> delay_diagnosis 必须为 None。
    case.batch("B2", due_date="2026-09-25")
    case.operation("B2", op_code="B2-1", unit_us=HOUR_US)
    # B3 按工序齐套缺料暂缓（material_strategy='stage'）-> 0 任务暂缓批（deferred），可正常采用且验证 XLSX「批次超期核对」不漏无任务批。
    case.batch("B3", due_date="2026-09-08")
    b3_op_id = case.operation("B3", op_code="B3-1", unit_us=HOUR_US)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        b3_op_ref = case.conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(b3_op_id),)
        ).fetchone()[0]
        b3_batch_ref = case.ref("batch", "B3")
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day="2026-09-09"), command=True, mode="single_instance", target_ref=b3_batch_ref
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            b3_batch_ref,
            normalize_material_changes({
                "removed_keys": [],
                "rows": [{
                    "row_key": None,
                    "material_ref": case.ref("material", "STEEL"),
                    "required_quantity": 3,
                    "available_quantity": 0,
                    "operation_ref": b3_op_ref,
                    "arrivals": [],
                }],
            }),
        )

    run_ref, refs = compute(
        case, case.settings("B1", "B2", "B3", start_date="2026-09-09", material_strategy="stage")
    )
    assert refs
    cand_ref = refs[0]
    b1_ref, b2_ref, b3_ref = case.ref("batch", "B1"), case.ref("batch", "B2"), case.ref("batch", "B3")

    # 1. 候选工作区 + 候选 CSV/XLSX 导出
    cand_reader = WorkbenchRunCandidateQueryService(case.conn)
    with cand_reader.store.snapshot():
        source, cand_dto = cand_reader.load_workspace_source(cand_ref)
    base, _ = build_candidate_workspace_base(source, candidate_dto=cand_dto)
    cand_ws = project_candidate_workspace_from_base(base, RunCandidateReadScope(cand_ref))
    cand_by_ref = {row["batch_ref"]: row for row in cand_ws["delivery_risks"]["items"]}
    assert cand_by_ref[b2_ref]["delay_diagnosis"] is None
    cand_b1_diag = _assert_public_diagnosis(
        cand_by_ref[b1_ref]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
    )
    assert cand_b1_diag["ledger_items"]
    _assert_public_diagnosis(
        cand_by_ref[b3_ref]["delay_diagnosis"], expected_kind="incomplete", expected_basis="run_admission"
    )

    cand_export_data, _ = cand_reader.export_workspace(
        RunCandidateReadScope(cand_ref), bind_snapshot=FIRST_READ["bind_snapshot"]
    )
    cand_snap = {"snapshot_ref": "e2e-cand-snap", "as_of": "2026-09-10T12:00:00"}
    cand_csv = write_run_candidate_export(cand_export_data, cand_snap, "csv")
    cand_csv_rows = list(csv.DictReader(io.StringIO(cand_csv.content.decode("utf-8-sig"))))
    b1_csv_rows = [r for r in cand_csv_rows if r["批次名称"] == "'B1"]
    assert len(b1_csv_rows) == 2
    assert tuple(cand_csv_rows[0].keys()) == CANDIDATE_CSV_HEADERS
    expected_cand_b1_cells = (
        cand_b1_diag["summary"],
        cand_b1_diag["explanation"],
        cand_b1_diag["gap_text"],
        cand_b1_diag["suggestion"],
    )
    assert tuple(b1_csv_rows[0][h].lstrip("'") for h in DELAY_DIAGNOSIS_EXPORT_HEADERS) == expected_cand_b1_cells
    assert all(b1_csv_rows[1][h].lstrip("'") == "" for h in DELAY_DIAGNOSIS_EXPORT_HEADERS)
    cand_xlsx = write_run_candidate_export(cand_export_data, cand_snap, "xlsx")
    wb = load_workbook(io.BytesIO(cand_xlsx.content), read_only=True)
    try:
        assert wb.sheetnames == ["候选任务", "批次超期核对"]
        assert tuple(next(wb["候选任务"].iter_rows(values_only=True))) == CANDIDATE_XLSX_HEADERS
        diag_sheet_rows = list(wb["批次超期核对"].iter_rows(values_only=True))
        diag_by_batch_id = {row[1]: row for row in diag_sheet_rows[1:]}
        assert set(diag_by_batch_id) == {"B1", "B2", "B3"}
        assert tuple(diag_by_batch_id["B1"][-4:]) == expected_cand_b1_cells
        assert all(v in ("", None) for v in diag_by_batch_id["B2"][-4:])
        assert diag_by_batch_id["B3"][-4] == cand_by_ref[b3_ref]["delay_diagnosis"]["summary"]
    finally:
        wb.close()

    # 2. 排产决策 API + 落库不含 check_targets + 决策 batches CSV/XLSX + 推荐 CSV/XLSX 全量四列逐格核对
    raw_b1_json = case.conn.execute(
        "SELECT detail_json FROM WorkbenchRunSideBatches WHERE run_ref=? AND side_key=? AND batch_ref=?",
        (run_ref, cand_ref, b1_ref),
    ).fetchone()[0]
    raw_b1_stored = json.loads(raw_b1_json)
    assert "check_targets" not in raw_b1_stored["delivery"]["delay_diagnosis"]

    dec_query = admit_decision_query(selected_candidate_ref=cand_ref, comparison_mode="admission_official")
    dec_batches, _dec_loaded = read_view(
        load_decision_details,
        case.conn,
        run_ref,
        "batches",
        bind_snapshot=FIRST_READ["bind_snapshot"],
        filters=normalize_filters("batches"),
        admitted_query=dec_query,
    )
    dec_by_ref = {row["batch_ref"]: row for row in dec_batches["items"]}
    assert dec_by_ref[b2_ref]["after"]["delay_diagnosis"] is None
    dec_b1_diag = _assert_public_diagnosis(
        dec_by_ref[b1_ref]["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
    )
    expected_dec_b1_cells = (
        dec_b1_diag["summary"],
        dec_b1_diag["explanation"],
        dec_b1_diag["gap_text"],
        dec_b1_diag["suggestion"],
    )
    from core.services.workbench.run.decision_export import read_decision_export

    dec_export_payload, _ = read_decision_export(
        case.conn,
        run_ref,
        "batches",
        selected_candidate_ref=cand_ref,
        comparison_mode="admission_official",
        **FIRST_READ,
    )
    dec_snap = {"snapshot_ref": "e2e-dec-snap", "as_of": "2026-09-10T12:00:00"}
    export_dec_csv = write_run_decision_export(dec_export_payload, dec_snap, "csv", section="batches")
    dec_csv_rows = list(csv.DictReader(io.StringIO(export_dec_csv.content.decode("utf-8-sig"))))
    assert tuple(dec_csv_rows[0].keys()) == DECISION_BATCH_HEADERS
    dec_b1_row = next(r for r in dec_csv_rows if r["批次编号"].lstrip("'") == "B1")
    assert tuple(dec_b1_row[h].lstrip("'") for h in DELAY_DIAGNOSIS_EXPORT_HEADERS) == expected_dec_b1_cells

    export_dec_xlsx = write_run_decision_export(dec_export_payload, dec_snap, "xlsx", section="batches")
    wb = load_workbook(io.BytesIO(export_dec_xlsx.content), read_only=True)
    try:
        batch_sheet = wb[wb.sheetnames[0]]
        dec_xlsx_rows = list(batch_sheet.iter_rows(values_only=True))
        assert tuple(dec_xlsx_rows[0]) == DECISION_BATCH_HEADERS
        dec_xlsx_b1 = next(r for r in dec_xlsx_rows[1:] if r[4] == "B1")
        assert tuple(dec_xlsx_b1[-4:]) == expected_dec_b1_cells
    finally:
        wb.close()

    rec_data, _ = read_decision_export(
        case.conn,
        run_ref,
        "recommendation",
        selected_candidate_ref=cand_ref,
        comparison_mode="admission_official",
        **FIRST_READ,
    )
    rec_snap = {"snapshot_ref": "e2e-rec-snap", "as_of": "2026-09-10T12:00:00"}
    rec_csv = write_run_decision_export(rec_data, rec_snap, "csv", section="recommendation")
    rec_csv_rows = [
        r for r in csv.DictReader(io.StringIO(rec_csv.content.decode("utf-8-sig")))
        if r["record_kind"] == "completion_set" and r["候选永久编号"] == cand_ref and r["批次编号"].lstrip("'") == "B1"
    ]
    assert len(rec_csv_rows) == 1
    assert tuple(rec_csv_rows[0][h].lstrip("'") for h in DELAY_DIAGNOSIS_EXPORT_HEADERS) == expected_dec_b1_cells
    rec_xlsx = write_run_decision_export(rec_data, rec_snap, "xlsx", section="recommendation")
    wb = load_workbook(io.BytesIO(rec_xlsx.content), read_only=True)
    try:
        comp_rows = list(wb["工序安排"].iter_rows(values_only=True))
        comp_headers = tuple(comp_rows[0])
        assert comp_headers[-4:] == DELAY_DIAGNOSIS_EXPORT_HEADERS
        cand_col = comp_headers.index("候选永久编号")
        batch_col = comp_headers.index("批次编号")
        rec_b1_rows = [r for r in comp_rows[1:] if r[cand_col] == cand_ref and r[batch_col] == "B1"]
        assert len(rec_b1_rows) == 1
        assert tuple(rec_b1_rows[0][-4:]) == expected_dec_b1_cells
    finally:
        wb.close()

    # 3. 采用为正式计划（candidate_adoption）+ 窄窗查看 + 正式计划 CSV/XLSX 导出
    adopter = adoption_service(case.conn)
    preview = adopter.preview(cand_ref)
    assert preview["validation"]["can_adopt"], preview
    adopted = adopter.adopt(cand_ref, preview["write_context"]["write_token"], "diag-e2e-adopt-01", INTENT)
    plan_ref = adopted["data"]["official_plan"]["plan_ref"]
    plan_reader = WorkbenchPlanQueryService(case.conn)
    with _observed_read_tables(case.conn) as read_tables:
        with plan_reader.read_snapshot() as ctx:
            full_loaded = plan_reader.workspace(ctx, PlanReadScope(plan_ref))
    assert "Schedule" in read_tables, read_tables
    assert read_tables.isdisjoint(_FORBIDDEN_OFFICIAL_ARCHIVE_TABLES), read_tables & _FORBIDDEN_OFFICIAL_ARCHIVE_TABLES
    full_plan = full_loaded.project()
    full_by_ref = {row["batch_ref"]: row for row in full_plan["projections"]["delivery_risks"]["items"]}
    assert full_by_ref[b2_ref]["delay_diagnosis"] is None
    off_b1_diag = _assert_public_diagnosis(
        full_by_ref[b1_ref]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="official_archive"
    )
    assert off_b1_diag["ledger_items"]
    assert {"missing_calendar", "missing_downtime", "missing_capacity", "missing_release"} <= {
        gap["code"] for gap in off_b1_diag["data_gaps"]
    }
    assert off_b1_diag["gap_text"] != "无"
    off_b3_diag = _assert_public_diagnosis(
        full_by_ref[b3_ref]["delay_diagnosis"], expected_kind="incomplete", expected_basis="official_archive"
    )
    assert any(item["code"] == "material_not_ready" for item in off_b3_diag["confirmed_items"]), off_b3_diag

    # 窄窗查看（仅覆盖 2026-09-09 08:00-09:00）仍一次补齐版本级预约并产出同源完整诊断，不丢 B1 末道工序。
    with plan_reader.read_snapshot() as ctx:
        narrow_loaded = plan_reader.workspace(
            ctx, PlanReadScope(plan_ref, range_start="2026-09-09T08:00:00", range_end="2026-09-09T09:00:00")
        )
    narrow_plan = narrow_loaded.project()
    narrow_by_ref = {row["batch_ref"]: row for row in narrow_plan["projections"]["delivery_risks"]["items"]}
    narrow_b1_diag = _assert_public_diagnosis(
        narrow_by_ref[b1_ref]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="official_archive"
    )
    assert narrow_b1_diag["summary"] == off_b1_diag["summary"]
    assert narrow_b1_diag["ledger_items"] == off_b1_diag["ledger_items"]

    # 正式计划 CSV/XLSX 导出：逐批四列原文与页面诊断一致
    plan_snap = {"snapshot_ref": "e2e-plan-export", "as_of": "2026-09-10T12:00:00"}
    expected_plan_b1_cells = (
        off_b1_diag["summary"],
        off_b1_diag["explanation"],
        off_b1_diag["gap_text"],
        off_b1_diag["suggestion"],
    )
    plan_csv = write_plan_export(full_plan, plan_snap, "csv")
    plan_csv_rows = list(csv.DictReader(io.StringIO(plan_csv.content.decode("utf-8-sig"))))
    assert tuple(plan_csv_rows[0].keys()) == PLAN_CSV_HEADERS
    plan_b1_rows = [r for r in plan_csv_rows if r["批次编号"] == "'B1"]
    assert len(plan_b1_rows) == 2
    assert tuple(plan_b1_rows[0][h].lstrip("'") for h in DELAY_DIAGNOSIS_EXPORT_HEADERS) == expected_plan_b1_cells
    assert all(plan_b1_rows[1][h].lstrip("'") == "" for h in DELAY_DIAGNOSIS_EXPORT_HEADERS)
    plan_xlsx = write_plan_export(full_plan, plan_snap, "xlsx")
    wb = load_workbook(io.BytesIO(plan_xlsx.content), read_only=True)
    try:
        assert wb.sheetnames == ["计划任务", "批次超期核对"]
        assert tuple(next(wb["计划任务"].iter_rows(values_only=True))) == PLAN_XLSX_HEADERS
        sheet_rows = list(wb["批次超期核对"].iter_rows(values_only=True))
        plan_xlsx_by_id = {r[1]: r for r in sheet_rows[1:]}
        assert set(plan_xlsx_by_id) >= {"B1", "B2", "B3"}
        assert tuple(plan_xlsx_by_id["B1"][-4:]) == expected_plan_b1_cells
        assert all(v in ("", None) for v in plan_xlsx_by_id["B2"][-4:])
        assert plan_xlsx_by_id["B3"][-4] == off_b3_diag["summary"]
    finally:
        wb.close()

    # 4. 报表中心超期清单 JSON + CSV + XLSX（校验逐批四列原文一致且空值不落为“未知”）
    report_client = _make_report_client(case.conn, now=datetime(2026, 9, 10, 12, 0))
    rep_json = report_client.get("/api/workbench/v1/reports/overdue")
    assert rep_json.status_code == 200, rep_json.get_data(as_text=True)
    rep_payload = rep_json.get_json()
    rep_rows = rep_payload["data"]["rows"]
    rep_snapshot = rep_payload["meta"]["snapshot_ref"]
    rep_by_id = {r["batch_label"]: r for r in rep_rows}
    assert "B1" in rep_by_id and "B3" in rep_by_id and "B2" not in rep_by_id
    rep_b1_diag = _assert_public_diagnosis(rep_by_id["B1"]["delay_diagnosis"], expected_kind="planned_overdue")
    rep_b3_diag = _assert_public_diagnosis(
        rep_by_id["B3"]["delay_diagnosis"], expected_kind="unscheduled_overdue", expected_basis="report_live"
    )
    # N3：超期报表待料批继承正式版待料明细与带 focus="unready" 的批次管理导航目标。
    assert any(
        t["view"] == "batches"
        and t["context"].get("entity_ref") == b3_ref
        and t["context"].get("focus") == "unready"
        for t in rep_b3_diag["check_targets"]
    ), rep_b3_diag["check_targets"]
    assert rep_by_id["B1"]["delay_summary"] == rep_b1_diag["summary"]
    assert rep_by_id["B1"]["delay_gap_text"] != "无"

    rep_csv = report_client.get("/api/workbench/v1/reports/overdue/export", query_string={"format": "csv", "snapshot_ref": rep_snapshot})
    assert rep_csv.status_code == 200, rep_csv.get_data(as_text=True)
    rep_csv_rows = list(csv.DictReader(io.StringIO(rep_csv.data.decode("utf-8-sig"))))
    assert len(rep_csv_rows) == 2
    assert tuple(rep_csv_rows[0].keys())[-9:-5] == DELAY_DIAGNOSIS_EXPORT_HEADERS
    rep_csv_by_id = {r["批次"].lstrip("'"): r for r in rep_csv_rows}
    for bid, diag in (("B1", rep_b1_diag), ("B3", rep_b3_diag)):
        expected_cells = (diag["summary"], diag["explanation"], diag["gap_text"], diag["suggestion"])
        assert tuple(rep_csv_by_id[bid][h].lstrip("'") for h in DELAY_DIAGNOSIS_EXPORT_HEADERS) == expected_cells
        for hdr in DELAY_DIAGNOSIS_EXPORT_HEADERS:
            assert rep_csv_by_id[bid][hdr] not in ("未知", "'未知")
    rep_xlsx = report_client.get("/api/workbench/v1/reports/overdue/export", query_string={"format": "xlsx", "snapshot_ref": rep_snapshot})
    assert rep_xlsx.status_code == 200, rep_xlsx.get_data(as_text=True)
    wb = load_workbook(io.BytesIO(rep_xlsx.data), read_only=True)
    try:
        xlsx_rows = list(wb["超期清单"].iter_rows(values_only=True))
        assert tuple(xlsx_rows[0])[-4:] == DELAY_DIAGNOSIS_EXPORT_HEADERS
        rep_xlsx_by_id = {r[1]: r for r in xlsx_rows[1:]}
        for bid, diag in (("B1", rep_b1_diag), ("B3", rep_b3_diag)):
            expected_cells = (diag["summary"], diag["explanation"], diag["gap_text"], diag["suggestion"])
            assert tuple(rep_xlsx_by_id[bid][-4:]) == expected_cells
    finally:
        wb.close()

    # 5. M7②：插入真实旧格式（无 delay_diagnosis 键）WorkbenchRunSideBatches 记录，不破坏永久触发器 ->
    # 候选工作区、候选 CSV、候选 XLSX 与决策四处一致降级为 legacy_unrecorded。
    legacy_run_ref = "e" * 48
    legacy_cand_ref = "f" * 48
    legacy_req_key = "diag-e2e-legacy-run-001"
    job_cols = [r[1] for r in case.conn.execute("PRAGMA table_info(WorkbenchRunJobs)")]
    job_row = dict(zip(job_cols, case.conn.execute("SELECT * FROM WorkbenchRunJobs WHERE run_ref=?", (run_ref,)).fetchone()))
    orig_req_key = job_row["request_key"]
    rcpt_cols = [r[1] for r in case.conn.execute("PRAGMA table_info(WorkbenchCommandReceipts)")]
    rcpt_row = dict(
        zip(rcpt_cols, case.conn.execute("SELECT * FROM WorkbenchCommandReceipts WHERE request_key=?", (orig_req_key,)).fetchone())
    )
    rcpt_row["request_key"] = legacy_req_key
    rcpt_row["receipt_ref"] = "c" * 32
    case.conn.execute(
        f"INSERT INTO WorkbenchCommandReceipts({','.join(rcpt_cols)}) VALUES ({','.join('?' * len(rcpt_cols))})",
        [rcpt_row[c] for c in rcpt_cols],
    )
    job_row["run_ref"] = legacy_run_ref
    job_row["request_key"] = legacy_req_key
    job_row["input_ref"] = "legacy-input-ref-001"
    case.conn.execute(
        f"INSERT INTO WorkbenchRunJobs({','.join(job_cols)}) VALUES ({','.join('?' * len(job_cols))})",
        [job_row[c] for c in job_cols],
    )
    cand_cols = [r[1] for r in case.conn.execute("PRAGMA table_info(WorkbenchRunCandidates)")]
    cand_ref_map = {}
    for c_idx, raw_cand in enumerate(
        case.conn.execute("SELECT * FROM WorkbenchRunCandidates WHERE run_ref=?", (run_ref,)).fetchall(), 1
    ):
        cand_row = dict(zip(cand_cols, raw_cand))
        old_c_ref = cand_row["candidate_ref"]
        new_c_ref = legacy_cand_ref if old_c_ref == cand_ref else format(0xF1000000 + c_idx, "048x")
        cand_ref_map[old_c_ref] = new_c_ref
        cand_row["candidate_ref"] = new_c_ref
        cand_row["run_ref"] = legacy_run_ref
        case.conn.execute(
            f"INSERT INTO WorkbenchRunCandidates({','.join(cand_cols)}) VALUES ({','.join('?' * len(cand_cols))})",
            [cand_row[c] for c in cand_cols],
        )
    rr_cols = [r[1] for r in case.conn.execute("PRAGMA table_info(WorkbenchRunReceipts)")]
    for raw_rr in case.conn.execute("SELECT * FROM WorkbenchRunReceipts WHERE run_ref=?", (run_ref,)).fetchall():
        d = dict(zip(rr_cols, raw_rr))
        d["run_ref"] = legacy_run_ref
        d["receipt_ref"] = "c" * 48
        for col_name, val in list(d.items()):
            if col_name not in ("run_ref", "receipt_ref") and isinstance(val, str):
                text = val.replace(run_ref, legacy_run_ref)
                for old_c, new_c in cand_ref_map.items():
                    text = text.replace(old_c, new_c)
                d[col_name] = text
        case.conn.execute(
            f"INSERT INTO WorkbenchRunReceipts({','.join(rr_cols)}) VALUES ({','.join('?' * len(rr_cols))})",
            [d[c] for c in rr_cols],
        )
    ct_cols = [r[1] for r in case.conn.execute("PRAGMA table_info(WorkbenchRunCandidateTasks)")]
    row_ref_map = {}
    placeholders = ",".join("?" * len(cand_ref_map))
    for idx, raw_row in enumerate(
        case.conn.execute(
            f"SELECT * FROM WorkbenchRunCandidateTasks WHERE candidate_ref IN ({placeholders})",
            tuple(cand_ref_map),
        ).fetchall(),
        1,
    ):
        d = dict(zip(ct_cols, raw_row))
        new_row_ref = format(0xD1000000 + idx, "048x")
        row_ref_map[d["row_ref"]] = new_row_ref
        d["row_ref"] = new_row_ref
        d["candidate_ref"] = cand_ref_map[d["candidate_ref"]]
        case.conn.execute(
            f"INSERT INTO WorkbenchRunCandidateTasks({','.join(ct_cols)}) VALUES ({','.join('?' * len(ct_cols))})",
            [d[c] for c in ct_cols],
        )
    for tbl in ("WorkbenchRunDecisionReadModels", "WorkbenchRunCandidateReadModels", "WorkbenchRunOperationCatalog", "WorkbenchRunCatalogMachines"):
        cols = [r[1] for r in case.conn.execute(f"PRAGMA table_info({tbl})")]
        for raw_row in case.conn.execute(f"SELECT * FROM {tbl} WHERE run_ref=?", (run_ref,)).fetchall():
            d = dict(zip(cols, raw_row))
            d["run_ref"] = legacy_run_ref
            if "candidate_ref" in d and d["candidate_ref"] in cand_ref_map:
                d["candidate_ref"] = cand_ref_map[d["candidate_ref"]]
            for col_name, val in list(d.items()):
                if col_name not in ("run_ref", "candidate_ref") and isinstance(val, str):
                    text = val.replace(run_ref, legacy_run_ref)
                    for old_c, new_c in cand_ref_map.items():
                        text = text.replace(old_c, new_c)
                    for old_rr, new_rr in row_ref_map.items():
                        text = text.replace(old_rr, new_rr)
                    d[col_name] = text
            case.conn.execute(
                f"INSERT INTO {tbl}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [d[c] for c in cols],
            )
    so_cols = [r[1] for r in case.conn.execute("PRAGMA table_info(WorkbenchRunSideOperations)")]
    for raw_row in case.conn.execute("SELECT * FROM WorkbenchRunSideOperations WHERE run_ref=?", (run_ref,)).fetchall():
        d = dict(zip(so_cols, raw_row))
        d["run_ref"] = legacy_run_ref
        if d["side_key"] in cand_ref_map:
            d["side_key"] = cand_ref_map[d["side_key"]]
        if d.get("detail_json"):
            for old_rr, new_rr in row_ref_map.items():
                d["detail_json"] = d["detail_json"].replace(old_rr, new_rr)
        case.conn.execute(
            f"INSERT INTO WorkbenchRunSideOperations({','.join(so_cols)}) VALUES ({','.join('?' * len(so_cols))})",
            [d[c] for c in so_cols],
        )
    sb_cols = [r[1] for r in case.conn.execute("PRAGMA table_info(WorkbenchRunSideBatches)")]
    for raw_row in case.conn.execute("SELECT * FROM WorkbenchRunSideBatches WHERE run_ref=?", (run_ref,)).fetchall():
        d = dict(zip(sb_cols, raw_row))
        d["run_ref"] = legacy_run_ref
        if d["side_key"] in cand_ref_map:
            d["side_key"] = cand_ref_map[d["side_key"]]
        detail = json.loads(d["detail_json"])
        detail["delivery"].pop("delay_diagnosis", None)
        d["detail_json"] = json.dumps(detail, ensure_ascii=False)
        case.conn.execute(
            f"INSERT INTO WorkbenchRunSideBatches({','.join(sb_cols)}) VALUES ({','.join('?' * len(sb_cols))})",
            [d[c] for c in sb_cols],
        )
    imp_cols = [r[1] for r in case.conn.execute("PRAGMA table_info(WorkbenchPlanImpacts)")]
    for raw_row in case.conn.execute(
        f"SELECT * FROM WorkbenchPlanImpacts WHERE target_ref IN ({placeholders})",
        tuple(cand_ref_map),
    ).fetchall():
        d = dict(zip(imp_cols, raw_row))
        d["target_ref"] = cand_ref_map[d["target_ref"]]
        if d.get("reference_ref") in cand_ref_map:
            d["reference_ref"] = cand_ref_map[d["reference_ref"]]
        case.conn.execute(
            f"INSERT INTO WorkbenchPlanImpacts({','.join(imp_cols)}) VALUES ({','.join('?' * len(imp_cols))})",
            [d[c] for c in imp_cols],
        )
    case.conn.commit()
    with cand_reader.store.snapshot():
        legacy_source, legacy_cand_dto = cand_reader.load_workspace_source(legacy_cand_ref)
    legacy_base, _ = build_candidate_workspace_base(legacy_source, candidate_dto=legacy_cand_dto)
    legacy_cand_ws = project_candidate_workspace_from_base(legacy_base, RunCandidateReadScope(legacy_cand_ref))
    legacy_cand_b1 = next(r for r in legacy_cand_ws["delivery_risks"]["items"] if r["batch_ref"] == b1_ref)
    legacy_diag = _assert_public_diagnosis(
        legacy_cand_b1["delay_diagnosis"], expected_kind="legacy_unrecorded", expected_basis="run_admission"
    )
    assert legacy_diag["summary"] == "这次排产未保存超期分析。"

    legacy_exp_data, _ = cand_reader.export_workspace(
        RunCandidateReadScope(legacy_cand_ref), bind_snapshot=FIRST_READ["bind_snapshot"]
    )
    legacy_csv = write_run_candidate_export(legacy_exp_data, cand_snap, "csv")
    legacy_csv_b1 = [r for r in csv.DictReader(io.StringIO(legacy_csv.content.decode("utf-8-sig"))) if r["批次名称"] == "'B1"]
    assert legacy_csv_b1 and legacy_csv_b1[0]["超期概况"].lstrip("'") == "这次排产未保存超期分析。"
    legacy_xlsx = write_run_candidate_export(legacy_exp_data, cand_snap, "xlsx")
    wb = load_workbook(io.BytesIO(legacy_xlsx.content), read_only=True)
    try:
        legacy_sheet_by_id = {row[1]: row for row in list(wb["批次超期核对"].iter_rows(values_only=True))[1:]}
        assert legacy_sheet_by_id["B1"][-4] == "这次排产未保存超期分析。"
    finally:
        wb.close()
    legacy_dec_batches, _ = read_view(
        load_decision_details,
        case.conn,
        legacy_run_ref,
        "batches",
        bind_snapshot=FIRST_READ["bind_snapshot"],
        filters=normalize_filters("batches"),
        admitted_query=admit_decision_query(selected_candidate_ref=legacy_cand_ref, comparison_mode="admission_official"),
    )
    legacy_dec_b1 = next(r for r in legacy_dec_batches["items"] if r["batch_ref"] == b1_ref)
    _assert_public_diagnosis(
        legacy_dec_b1["after"]["delay_diagnosis"], expected_kind="legacy_unrecorded", expected_basis="run_admission"
    )


def test_dashboard_delay_diagnosis_stays_outside_source_and_never_triggers_409(dashboard_case):
    """值班台 BLOCKER 铁律：delay_diagnosis 只挂在 DashboardItem 公开顶层，绝不进入 source 或 _guard，处置提交零 409。"""
    case = dashboard_case
    workspace, raw_data = case.read()
    item = next(row for row in workspace["items"] if row["category"] == "delivery")
    internal_item = next(row for row in raw_data["items"] if row["item_ref"] == item["item_ref"])
    _assert_public_diagnosis(item["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="official_archive")
    assert "_guard" in internal_item
    assert "delay_diagnosis" not in internal_item["_guard"]
    assert "delay_diagnosis" not in internal_item["_guard"]["source"]
    assert "delay_diagnosis" not in internal_item["source"]
    assert "delay_diagnosis" not in item["source"]
    assert "delay_diagnosis" not in item["source"]["evaluation"]
    assert "_guard" not in item

    # 真实提交值班台处置命令：验证指纹与写守卫 100% 不受 delay_diagnosis 影响、不报 409。
    outcome = case.command(item, follow())
    assert outcome["result"] == "committed", outcome
    history = case.history(item["item_ref"])
    assert len(history) == 1 and history[0]["after"]["status"] == "following"
    assert "delay_diagnosis" not in history[0]["source_snapshot"]["source"]


def test_trial_saved_restores_k_and_official_archive_stays_self_contained(trial_case):
    """M2 + M7①：建稿后改现库 K 与停机在重核草稿与保存方案中即时反映；保存后再改现库不影响已存方案；
    旧格式无 delay_diagnosis 键的 WorkbenchPlanImpacts 原交付字段零丢失并降级为 legacy_unrecorded；
    采用为正式版后仅读本版自有归档即可产出代表链、跨批设备占用与诚实缺项说明。"""
    from tests.workbench.compute_business_support import downtime

    case = trial_case
    # 建稿时 O1 仅 K=1、M1 无停机；B2/B3 占满 O1（09-09 08:00-16:00），B4 占用 M1（09-09 11:00-16:00）。
    case.conn.execute("UPDATE Operators SET max_concurrent_machines=1 WHERE operator_id='O1'")
    case.conn.execute("INSERT OR IGNORE INTO Machines(machine_id,name) VALUES ('M3','Lathe 3')")
    case.conn.execute("INSERT OR IGNORE INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M3','T1')")
    case.conn.execute("INSERT OR IGNORE INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M3')")
    case.conn.execute("INSERT OR IGNORE INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.conn.execute("INSERT OR IGNORE INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M1')")
    batch_command(case, "B1", due_date="2026-09-09")
    case.batch("B2", quantity=1, due_date="2026-09-25")
    op2 = case.operation("B2", machine_id="M2", operator_id="O1", unit_us=8 * HOUR_US)
    case.batch("B3", quantity=1, due_date="2026-09-25")
    op3 = case.operation("B3", machine_id="M3", operator_id="O1", unit_us=8 * HOUR_US)
    case.batch("B4", quantity=1, due_date="2026-09-25")
    op4 = case.operation("B4", machine_id="M1", operator_id="O2", unit_us=3 * HOUR_US)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O2", "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": op2, "machine_id": "M2", "operator_id": "O1", "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T16:00:00"},
            {"op_id": op3, "machine_id": "M3", "operator_id": "O1", "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T16:00:00"},
            {"op_id": op4, "machine_id": "M1", "operator_id": "O2", "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T14:00:00"},
        ],
        adopted_at="2026-09-09T07:00:00",
    )
    case.conn.commit()

    base = {"base": {"plan_ref": case.plan_ref(1)}}
    draft = create(case, base, key="diag-trial-k-create-01")
    # M2：建稿后将 O1.K 从 1 改为 2，并新增 M1 停机（09-09 14:00-16:00），推迟 B1 到 09-10 08:00-11:00 改派 O1。
    case.conn.execute("UPDATE Operators SET max_concurrent_machines=2 WHERE operator_id='O1'")
    downtime(case, "M1", datetime(2026, 9, 9, 14, 0), datetime(2026, 9, 9, 16, 0))
    case.conn.commit()

    updated = changed(case, draft, start="2026-09-10T08:00:00", machine="M1", operator="O1", key="diag-trial-k-move-01")
    b1_live = next(row for row in updated["impacts"] if row["batch_id"] == "B1")
    assert b1_live["before"]["delay_diagnosis"] is None
    b1_live_diag = _assert_public_diagnosis(
        b1_live["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live"
    )
    assert any(item["code"] == "operator_saturated" for item in b1_live_diag["confirmed_items"]), b1_live_diag
    assert any("2/2" in item["detail"] for item in b1_live_diag["confirmed_items"]), b1_live_diag
    assert any(item["code"] == "machine_downtime" for item in b1_live_diag["confirmed_items"]), b1_live_diag

    svc = trial_service(case.conn)
    saved = written_scenario(
        svc,
        svc.save(updated["draft_ref"], {"name": "K=2 饱和方案"}, updated["write_context"]["write_token"], "diag-trial-k-save-01"),
    )
    scenario_ref = saved["scenario_ref"]
    b1_saved = next(row for row in saved["impacts"] if row["batch_id"] == "B1")
    b1_saved_diag = _assert_public_diagnosis(
        b1_saved["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_saved"
    )
    assert any("2/2" in item["detail"] for item in b1_saved_diag["confirmed_items"]), b1_saved_diag
    assert any(item["code"] == "machine_downtime" for item in b1_saved_diag["confirmed_items"]), b1_saved_diag

    # 保存方案（K=2）后再改现库 K=5：scenario_view 离线读回仍保持保存时冻结的 K=2 诊断！
    case.conn.execute("UPDATE Operators SET max_concurrent_machines=5 WHERE operator_id='O1'")
    case.conn.commit()

    reopened = scenario_view(trial_service(case.conn), scenario_ref)
    b1_reopened = next(row for row in reopened["impacts"] if row["batch_id"] == "B1")
    b1_reopened_diag = _assert_public_diagnosis(
        b1_reopened["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_saved"
    )
    assert any("2/2" in item["detail"] for item in b1_reopened_diag["confirmed_items"]), b1_reopened_diag
    assert b1_reopened_diag["summary"] == b1_saved_diag["summary"]

    # 采用试调方案为正式计划（在把 scenario_ref 改成旧格式前先采用）：仅读本版自有归档（零触碰运行/试调/暂停表）即可产出完整诊断。
    adopter = trial_adoption_service(case.conn)
    preview = adopter.preview(scenario_ref)
    assert preview["validation"]["can_adopt"], preview
    adopted = adopter.adopt(scenario_ref, preview["write_context"]["write_token"], "diag-trial-adopt-01", INTENT)
    plan_ref = adopted["data"]["official_plan"]["plan_ref"]
    plan_reader = WorkbenchPlanQueryService(case.conn)
    with _observed_read_tables(case.conn) as read_tables:
        with plan_reader.read_snapshot() as ctx:
            loaded_plan = plan_reader.workspace(ctx, PlanReadScope(plan_ref))
    assert "Schedule" in read_tables, read_tables
    assert read_tables.isdisjoint(_FORBIDDEN_OFFICIAL_ARCHIVE_TABLES), read_tables & _FORBIDDEN_OFFICIAL_ARCHIVE_TABLES
    plan_unchanged = loaded_plan.project()
    b1_plan_unchanged = next(r for r in plan_unchanged["projections"]["delivery_risks"]["items"] if r["batch_id"] == "B1")
    diag_unchanged = _assert_public_diagnosis(
        b1_plan_unchanged["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="official_archive"
    )
    assert diag_unchanged["ledger_items"]
    assert any(item["code"] == "machine_busy" for item in diag_unchanged["confirmed_items"]), diag_unchanged
    assert {"missing_calendar", "missing_downtime", "missing_capacity", "missing_release"} <= {
        gap["code"] for gap in diag_unchanged["data_gaps"]
    }
    cal_gap = next(gap for gap in diag_unchanged["data_gaps"] if gap["code"] == "missing_calendar")
    assert "该版本未保存" in cal_gap["message"], cal_gap
    assert "基础资料" not in diag_unchanged["suggestion"], diag_unchanged["suggestion"]
    assert all(
        not (t["view"] == "process" and t["context"].get("kind") == "calendar")
        for t in diag_unchanged["check_targets"]
    ), diag_unchanged["check_targets"]

    # 推进现库工作日历修订后重读同一正式版：纯版本自有归档读取不受现表改动影响，结果 100% 一致。
    case.conn.execute(
        "INSERT INTO WorkCalendar(date, day_type, efficiency_bp, allow_normal, allow_urgent, periods_json) "
        "VALUES ('2026-09-12', 'workday', 10000, 'yes', 'yes', '[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')"
    )
    case.conn.commit()
    with _observed_read_tables(case.conn) as read_tables_after:
        with plan_reader.read_snapshot() as ctx:
            loaded_plan_changed = plan_reader.workspace(ctx, PlanReadScope(plan_ref))
    assert "Schedule" in read_tables_after, read_tables_after
    assert read_tables_after.isdisjoint(_FORBIDDEN_OFFICIAL_ARCHIVE_TABLES), (
        read_tables_after & _FORBIDDEN_OFFICIAL_ARCHIVE_TABLES
    )
    plan_changed = loaded_plan_changed.project()
    b1_plan_changed = next(r for r in plan_changed["projections"]["delivery_risks"]["items"] if r["batch_id"] == "B1")
    diag_changed = _assert_public_diagnosis(
        b1_plan_changed["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="official_archive"
    )
    assert diag_changed == diag_unchanged

    # M7①：真实旧格式 WorkbenchPlanImpacts（仅从真实保存行剔除 delay_diagnosis 键，保持全部原交付字段自洽）：
    # scenario_view 保留全部原持久字段，按期 before 仍为 None，超期 after 降级为 legacy_unrecorded。
    legacy_impacts = case.conn.execute(
        "SELECT rowid, details_json FROM WorkbenchPlanImpacts WHERE target_ref=?", (scenario_ref,)
    ).fetchall()
    assert legacy_impacts
    orig_b1_after: Optional[dict] = None
    for row_id, details_raw in legacy_impacts:
        details = json.loads(details_raw)
        if details["before"]["batch_id"] == "B1":
            orig_b1_after = {k: v for k, v in details["after"].items() if k != "delay_diagnosis"}
            details["before"].pop("delay_diagnosis", None)
            details["after"].pop("delay_diagnosis", None)
            case.conn.execute(
                "UPDATE WorkbenchPlanImpacts SET details_json=? WHERE rowid=?",
                (json.dumps(details, ensure_ascii=False), row_id),
            )
    assert orig_b1_after is not None
    case.conn.commit()
    legacy_reopened = scenario_view(trial_service(case.conn), scenario_ref)
    b1_legacy = next(row for row in legacy_reopened["impacts"] if row["batch_id"] == "B1")
    assert b1_legacy["before"]["delay_diagnosis"] is None
    for key, val in orig_b1_after.items():
        assert b1_legacy["after"][key] == val
    _assert_public_diagnosis(
        b1_legacy["after"]["delay_diagnosis"], expected_kind="legacy_unrecorded", expected_basis="trial_saved"
    )


def test_kernel_edge_cases_k_saturation_downtime_proof_calendar_unknown_and_zero_delay():
    """直连真实 Go BitDelayDiagnosis 内核验证：K>1 饱和共占、障碍前停机工时不足证明、日历越界/缺失、
    delay_us==0 临界超期、<60s 正拖期、7 类 kind 及 24 组导航白名单边界。"""
    day = "2026-09-09"
    next_day = "2026-09-10"
    anchor_us = datetime_to_us(datetime(2026, 9, 9, 8, 0))
    periods = '[{"start":"08:00","end":"16:00","day_offset":0}]'
    cal_rows = CalendarRows(
        defaults=(),
        global_days=(
            {
                "date": day,
                "day_type": "workday",
                "efficiency_bp": 10000,
                "allow_normal": "yes",
                "allow_urgent": "yes",
                "periods_json": periods,
            },
            {
                "date": next_day,
                "day_type": "workday",
                "efficiency_bp": 10000,
                "allow_normal": "yes",
                "allow_urgent": "yes",
                "periods_json": periods,
            },
        ),
        personal_days=(
            # O3 绑定停用轮班档，仅 2026-09-10 有个人班次 -> 2026-09-09 间隔真实命中 CalendarUnknown
            {
                "operator_id": "O3",
                "date": next_day,
                "day_type": "workday",
                "efficiency_bp": 10000,
                "allow_normal": "yes",
                "allow_urgent": "yes",
                "periods_json": periods,
            },
            # O4 绑定停用轮班档，仅 2026-09-09 有个人班次 -> 2026-09-10 计划段真实命中 CalendarUnknown
            {
                "operator_id": "O4",
                "date": day,
                "day_type": "workday",
                "efficiency_bp": 10000,
                "allow_normal": "yes",
                "allow_urgent": "yes",
                "periods_json": periods,
            },
        ),
        operator_shifts={"O3": "SP_INACTIVE", "O4": "SP_INACTIVE"},
        shift_profiles={
            "SP_INACTIVE": {
                "profile_id": "SP_INACTIVE",
                "status": "inactive",
                "anchor_date": "2026-09-01",
                "cycle_days": 1,
            }
        },
        shift_patterns=(),
        machines={
            "M1": {"machine_id": "M1", "name": "一号车床", "status": "active"},
            "M2": {"machine_id": "M2", "name": "二号车床", "status": "active"},
            "M3": {"machine_id": "M3", "name": "三号车床", "status": "active"},
        },
        operators={
            "O1": {"operator_id": "O1", "name": "张师傅", "status": "active", "max_concurrent_machines": 2},
            "O2": {"operator_id": "O2", "name": "李师傅", "status": "active", "max_concurrent_machines": 1},
            "O3": {"operator_id": "O3", "name": "王师傅", "status": "active", "max_concurrent_machines": 1},
            "O4": {"operator_id": "O4", "name": "赵师傅", "status": "active", "max_concurrent_machines": 1},
        },
        downtimes=(
            {
                "machine_id": "M2",
                "status": "active",
                "start_us": datetime_to_us(datetime(2026, 9, 9, 9, 0)),
                "end_us": datetime_to_us(datetime(2026, 9, 9, 16, 0)),
                "reason_code": "maintenance",
            },
        ),
    )
    encoder = CalendarContextEncoder(cal_rows, PeriodFactsCache())

    # 1. K=2 操作员饱和 + 2. M2 停机导致障碍前可用工时不足 + 3. delay_us==0 临界超期 + 4. <60s 正拖期
    # 5. 仅间隔缺班次 + 6. 仅计划段缺班次 + 7. 真 3660 策略日视界超限（均零手工预置 DELAY_MISSING_CALENDAR）
    delivery_req = DeliveryRequest()
    diag_req = DelayDiagnosisRequest()
    m_refs = {"M1": ("1" * 48, "一号车床"), "M2": ("2" * 48, "二号车床"), "M3": ("3" * 48, "三号车床")}
    o_refs = {
        "O1": ("4" * 48, "张师傅"),
        "O2": ("5" * 48, "李师傅"),
        "O3": ("6" * 48, "王师傅"),
        "O4": ("7" * 48, "赵师傅"),
    }

    def _add_batch(
        b_ref: str,
        op_ref: str,
        due: str,
        start: datetime,
        end: datetime,
        *,
        m_key: str,
        o_key: str,
        work_us: int,
        extra_members=(),
        missing: int = 0,
        basis: str = "run_admission",
    ) -> int:
        s_us, e_us = datetime_to_us(start), datetime_to_us(end)
        m_ref, m_label = m_refs[m_key]
        o_ref, o_label = o_refs[o_key]
        head = {"batch_id": b_ref, "part_no": "P1", "part_name": "零件", "quantity": 1, "priority": "normal", "due_date": due}
        batch = DeliveryBatch(
            head, parse_stored_due_date(due), b_ref, frozenset((op_ref,)), (DeliveryTask(op_ref, e_us),), False, ()
        )
        dlv_idx = delivery_req.batch(batch, deferred_operation_refs=frozenset())
        src_idx = diag_req.add_source(
            anchor_us=anchor_us,
            members=(
                DelaySourceMember(op_ref, s_us, e_us, m_key, o_key, False, label="第1序 车削"),
                *extra_members,
            ),
        )
        diag_req.add_target(
            dlv_batch_idx=dlv_idx,
            source_idx=src_idx,
            batch_ref=b_ref,
            basis=basis,
            nodes=(
                DelayNodeSpec(
                    operation_ref=op_ref,
                    label="第1序 车削",
                    start_us=s_us,
                    end_us=e_us,
                    machine_key=m_key,
                    operator_key=o_key,
                    role=DELAY_ROLE_PLANNED,
                    urgent=False,
                    work_us=work_us,
                    segments=(
                        DelayNodeSegmentSpec(
                            s_us,
                            e_us,
                            m_key,
                            o_key,
                            False,
                            resources=DelaySegmentResources(m_ref, m_label, o_ref, o_label),
                        ),
                    ),
                    machine_ref=m_ref,
                    machine_label=m_label,
                    operator_ref=o_ref,
                    operator_label=o_label,
                    row_ref="b" * 48,
                ),
            ),
            missing=missing,
        )
        return dlv_idx

    # B-SAT: O1(K=2) 在 09-09 08:00-16:00 被另两道任务占满 -> 必须命中 operator_saturated 且含 (2/2)
    sat_members = (
        DelaySourceMember(
            "a0" * 24,
            datetime_to_us(datetime(2026, 9, 9, 8, 0)),
            datetime_to_us(datetime(2026, 9, 9, 16, 0)),
            "M2",
            "O1",
            False,
            label="第1序 铣削",
        ),
        DelaySourceMember(
            "a1" * 24,
            datetime_to_us(datetime(2026, 9, 9, 8, 0)),
            datetime_to_us(datetime(2026, 9, 9, 16, 0)),
            "M3",
            "O1",
            False,
            label="第1序 磨削",
        ),
    )
    idx_sat = _add_batch(
        "b0" * 24, "01" * 24, "2026-09-09", datetime(2026, 9, 10, 8, 0), datetime(2026, 9, 10, 10, 0),
        m_key="M1", o_key="O1", work_us=2 * HOUR_US, extra_members=sat_members,
    )
    # B-DOWN: M2 在 09-09 09:00-16:00 停机，08:00-09:00 只有 1h < work_us=2h -> 障碍前可用工时不足 + 停机焦点
    idx_down = _add_batch(
        "b1" * 24, "02" * 24, "2026-09-09", datetime(2026, 9, 10, 8, 0), datetime(2026, 9, 10, 10, 0),
        m_key="M2", o_key="O2", work_us=2 * HOUR_US,
    )
    # B-ZERO: planned_finish == 2026-09-10 00:00:00 (due 2026-09-09 -> delay_us == 0 临界超期)
    idx_zero = _add_batch(
        "b2" * 24, "03" * 24, "2026-09-09", datetime(2026, 9, 9, 22, 0), datetime(2026, 9, 10, 0, 0),
        m_key="M1", o_key="O2", work_us=2 * HOUR_US,
    )
    # B-SUB: delay_us == 30s (< 60s 正拖期)
    idx_sub = _add_batch(
        "b3" * 24, "04" * 24, "2026-09-09", datetime(2026, 9, 9, 22, 0), datetime(2026, 9, 10, 0, 0, 30),
        m_key="M1", o_key="O2", work_us=2 * HOUR_US,
    )
    # B-GAP-CAL: O3 仅 09-10 有效，工序排 09-10 08-10 -> 仅间隔缺班次，Go 自动置位 missing_calendar 且指向 2026-09-09
    idx_gap_cal = _add_batch(
        "b4" * 24, "05" * 24, "2026-09-09", datetime(2026, 9, 10, 8, 0), datetime(2026, 9, 10, 10, 0),
        m_key="M1", o_key="O3", work_us=2 * HOUR_US,
    )
    # B-PLAN-CAL: O4 仅 09-09 有效，工序排 09-10 00-02 -> 仅计划段缺班次，Go 自动置位 missing_calendar 且指向 2026-09-10
    idx_plan_cal = _add_batch(
        "b5" * 24, "06" * 24, "2026-09-09", datetime(2026, 9, 10, 0, 0), datetime(2026, 9, 10, 2, 0),
        m_key="M1", o_key="O4", work_us=2 * HOUR_US,
    )
    # B-OOB: 起日 2026-09-09（first_day=2026-09-08，3660 策略日覆盖至 2036-09-14），工序排 2036-09-18 08-10
    # -> 真 3660 日视界超限，不拒绝帧，首个越界未知日精确指向 2036-09-15（既非 2026-09-09 也非 2036-09-18）
    idx_oob = _add_batch(
        "b6" * 24, "07" * 24, "2026-09-09", datetime(2036, 9, 18, 8, 0), datetime(2036, 9, 18, 10, 0),
        m_key="M1", o_key="O2", work_us=2 * HOUR_US,
    )

    dlv_proj, diag_proj = run_delivery_and_diagnosis_frame(delivery_req, diag_req, calendar_encoder=encoder)
    cand_nav_ctx = {"run_ref": "c" * 48, "candidate_ref": "d" * 48, "batch_ref": "d" * 48}
    plan_nav_ctx = {"plan_ref": "c" * 48, "batch_ref": "d" * 48}

    sat_diag = _assert_public_diagnosis(
        admit_public_delay_diagnosis(
            {**dlv_proj.row(idx_sat), "delay_diagnosis": diag_proj.stored(idx_sat)},
            basis="run_admission",
            carrier="candidate",
            nav_context=cand_nav_ctx,
        ),
        expected_kind="planned_overdue",
        expected_basis="run_admission",
    )
    assert any(item["code"] == "operator_saturated" for item in sat_diag["confirmed_items"]), sat_diag
    assert any("2/2" in item["detail"] for item in sat_diag["confirmed_items"]), sat_diag

    down_diag = _assert_public_diagnosis(
        admit_public_delay_diagnosis(
            {**dlv_proj.row(idx_down), "delay_diagnosis": diag_proj.stored(idx_down)},
            basis="run_admission",
            carrier="candidate",
            nav_context=cand_nav_ctx,
        ),
        expected_kind="planned_overdue",
        expected_basis="run_admission",
    )
    assert any(item["code"] == "machine_downtime" for item in down_diag["confirmed_items"]), down_diag
    assert any(item["code"] == "insufficient_before_barrier" for item in down_diag["confirmed_items"]), down_diag
    assert any(
        t["view"] == "process" and t["context"].get("kind") == "machine" and "downtime_ref" not in t["context"]
        for t in down_diag["check_targets"]
    ), down_diag["check_targets"]
    assert any(t["view"] == "gantt" and "在候选甘特定位工序" in t["label"] for t in down_diag["check_targets"]), (
        down_diag["check_targets"]
    )

    zero_diag = _assert_public_diagnosis(
        admit_public_delay_diagnosis(
            {**dlv_proj.row(idx_zero), "delay_diagnosis": diag_proj.stored(idx_zero)},
            basis="run_admission",
            carrier="candidate",
            nav_context=cand_nav_ctx,
        ),
        expected_kind="planned_overdue",
        expected_basis="run_admission",
    )
    assert zero_diag["summary"] == "已到交期截止时刻，超期时长为零。"
    assert "sufficient_capacity" in [item["code"] for item in zero_diag["possible_clues"]], zero_diag

    sub_diag = _assert_public_diagnosis(
        admit_public_delay_diagnosis(
            {**dlv_proj.row(idx_sub), "delay_diagnosis": diag_proj.stored(idx_sub)},
            basis="run_admission",
            carrier="candidate",
            nav_context=cand_nav_ctx,
        ),
        expected_kind="planned_overdue",
        expected_basis="run_admission",
    )
    assert "超期时长不到一分钟" in sub_diag["summary"]
    assert "sufficient_capacity" in [item["code"] for item in sub_diag["possible_clues"]], sub_diag

    # 15 秒正时长 + TiedPathCount 饱和：绝不出现 "0.0 小时"，且饱和上限写 "至少 4294967295 条"。
    # 严格满足时间账守恒：delay_before_us > 0 时 finish - anchor == delay_within_us == sum(buckets)，
    # 且 delay_before_us + delay_within_us == delay_us。
    sub15_us = 15_000_000
    sub_within_us = 2 * sub15_us
    sub15_delay_us = 2 * HOUR_US + sub_within_us
    sub15_buckets = (
        DelayBucketRow(DELAY_PHASE_GAP, DELAY_EVIDENCE_MACHINE_BUSY, sub15_us),
        DelayBucketRow(DELAY_PHASE_PLANNED_WORKING, 0, sub15_us),
    )
    assert sum(b.duration_us for b in sub15_buckets) == sub_within_us
    sat_res = DelayResultRow(
        target_idx=0,
        delay_before_us=2 * HOUR_US,
        delay_within_us=sub_within_us,
        pre_anchor_finished=False,
        tied_path_count=0xFFFFFFFF,
        bucket_count=len(sub15_buckets),
        proof_count=0,
        focus_count=0,
        missing=0,
        proven_explained_gap_us=0,
        has_calendar_unknown=False,
        first_calendar_unknown_us=0,
    )
    assert sat_res.delay_before_us + sat_res.delay_within_us == sub15_delay_us
    sub15_stored = format_kernel_planned_diagnosis(
        basis="run_admission",
        batch_ref="e" * 48,
        delay_us=sub15_delay_us,
        result=sat_res,
        buckets=sub15_buckets,
        proofs=(),
        focuses=(),
        focus_members_by_focus=(),
        nodes=(),
        focus_resources_by_focus=(),
    )
    sub15_public = _assert_public_diagnosis(
        admit_public_delay_diagnosis(
            {
                "batch_ref": "e" * 48,
                "risk": "overdue",
                "due_state": "specified",
                "completion_state": "complete",
                "delivery_source": "planned",
                "delay_diagnosis": sub15_stored,
            },
            basis="run_admission",
            carrier="candidate",
            nav_context=cand_nav_ctx,
        ),
        expected_kind="planned_overdue",
        expected_basis="run_admission",
    )
    assert "新增不到一分钟" in sub15_public["summary"]
    assert "0.0 小时" not in sub15_public["summary"]
    busy_item = next(item for item in sub15_public["confirmed_items"] if item["code"] == "machine_busy")
    assert busy_item["duration_text"] == "不到一分钟"
    assert busy_item["duration_hours"] > 0
    assert "不到一分钟" in busy_item["detail"] and "0.0 小时" not in busy_item["detail"]
    gap_ledger = next(item for item in sub15_public["ledger_items"] if item["phase"] == "gap")
    assert gap_ledger["duration_text"] == "不到一分钟" and gap_ledger["duration_hours"] > 0
    tied_clue = next(item for item in sub15_public["possible_clues"] if item["code"] == "tied_latest_paths")
    assert "至少 4294967295 条" in tied_clue["detail"]

    for idx_cal, b_ref, expected_date in (
        (idx_gap_cal, "b4" * 24, "2026-09-09"),
        (idx_plan_cal, "b5" * 24, "2026-09-10"),
        (idx_oob, "b6" * 24, "2036-09-15"),
    ):
        cal_diag = _assert_public_diagnosis(
            admit_public_delay_diagnosis(
                {**dlv_proj.row(idx_cal), "delay_diagnosis": diag_proj.stored(idx_cal)},
                basis="run_admission",
                carrier="candidate",
                nav_context={"run_ref": "c" * 48, "candidate_ref": "d" * 48, "batch_ref": b_ref},
            ),
            expected_kind="planned_overdue",
            expected_basis="run_admission",
        )
        cal_gap = next(g for g in cal_diag["data_gaps"] if g["code"] == "missing_calendar")
        assert "部分日期缺少班次资料或超出可读取范围" in cal_gap["message"], cal_gap
        assert cal_diag["suggestion"] == "建议先到基础资料核对对应日期的工作日历与班次设置。", cal_diag
        assert cal_diag["gap_text"] != "无"
        cal_targets = [
            t for t in cal_diag["check_targets"]
            if t["view"] == "process" and t["context"].get("kind") == "calendar"
        ]
        assert len(cal_targets) == 1 and cal_targets[0]["context"]["date"] == expected_date, (
            b_ref,
            expected_date,
            cal_diag["check_targets"],
        )
        assert cal_diag["check_targets"][0] == cal_targets[0], cal_diag["check_targets"]

    # 其余非计划/回退 kind 全覆盖验证（正规走 attach_check_targets）。
    for stored, kind in (
        (
            build_actual_overdue_diagnosis(
                basis="official_archive", delay_us=2 * HOUR_US, finish_text="2026-09-10 02:00:00",
                actual_basis="fixed", batch_ref="e" * 48,
            ),
            "actual_overdue",
        ),
        (
            build_unscheduled_overdue_diagnosis(
                basis="report_live", delay_us=HOUR_US, as_of_text="2026-09-10 01:00:00",
                batch_ref="e" * 48, missing_operation_breakdown=True,
            ),
            "unscheduled_overdue",
        ),
        (
            build_non_kernel_diagnosis(
                {
                    "batch_ref": "e" * 48,
                    "risk": "unknown",
                    "due_state": "invalid",
                    "completion_state": "complete",
                    "delivery_source": "planned",
                    "issues": ("due_date_invalid",),
                },
                basis="official_archive",
            ),
            "invalid_due",
        ),
        (
            build_non_kernel_diagnosis(
                {
                    "batch_ref": "e" * 48,
                    "risk": "unknown",
                    "due_state": "specified",
                    "completion_state": "unknown",
                    "delivery_source": "planned",
                    "issues": ("trial_constraints_blocked",),
                },
                basis="trial_live",
            ),
            "unresolved",
        ),
    ):
        assert stored is not None
        public = attach_check_targets(stored, carrier="official_plan", nav_context=plan_nav_ctx)
        _assert_public_diagnosis(public, expected_kind=kind)


def test_b1_overdue_catalog_no_cross_batch_leak_on_withdraw_recreate_and_closed_out(candidate_case):
    """B1 实证回归：撤出批次、撤出+删除+同批号重建不同工序批次、已退出正式版的结案完工批次，
    在超期清单 JSON + CSV + XLSX 中绝不按 batch_id 串台、不写“已报完工固定”、不生成无效甘特定位。"""
    from tests.workbench.batch_support import delete_batch, withdraw_batch
    from tests.workbench.compute_business_support import report as report_exec

    case = candidate_case
    # B_WITHDRAW: 排入 v1 且计划超期，随后撤出；B_RECREATE: 排入 v1 且计划超期，随后撤出+删除+同批号重建不同工序；
    # B_CLOSED: 排入 v1 且按实绩完工超期，随后发 v2（只排 B1），B_CLOSED 退出当前正式版。
    case.conn.execute("UPDATE Batches SET due_date='2026-09-25' WHERE batch_id='B1'")
    case.batch("B_WITHDRAW", due_date="2026-09-08")
    case.operation("B_WITHDRAW", op_code="W-OP1", unit_us=HOUR_US)
    case.batch("B_RECREATE", due_date="2026-09-08")
    case.operation("B_RECREATE", op_code="R-OLD", unit_us=HOUR_US)
    case.batch("B_CLOSED", quantity=1, due_date="2026-09-08")
    op_closed = case.operation("B_CLOSED", op_code="C-OP1", unit_us=HOUR_US)
    case.conn.commit()

    _, refs_v1 = compute(
        case,
        case.settings("B1", "B_WITHDRAW", "B_RECREATE", "B_CLOSED", start_date="2026-09-09"),
        key="diag-e2e-b1-run-v1",
    )
    adopter = adoption_service(case.conn)
    p1 = adopter.preview(refs_v1[0])
    assert p1["validation"]["can_adopt"], p1
    adopter.adopt(refs_v1[0], p1["write_context"]["write_token"], "diag-e2e-b1-adopt-v1", INTENT)

    # B_CLOSED 报工完工（实际 2026-09-09 10:00，超期 10 小时），再发新正式版 v2 不含 B_CLOSED，使 B_CLOSED 退出当前正式版。
    report_exec(
        case,
        op_closed,
        at=datetime(2026, 9, 9, 10, 5),
        start="2026-09-09T08:00:00",
        end="2026-09-09T10:00:00",
        quantity=1,
        hours=2.0,
    )
    _, refs_v2 = compute(
        case,
        case.settings("B1", "B_WITHDRAW", "B_RECREATE", start_date="2026-09-10"),
        key="diag-e2e-b1-run-v2",
    )
    p2 = adopter.preview(refs_v2[0])
    assert p2["validation"]["can_adopt"], p2
    adopter.adopt(refs_v2[0], p2["write_context"]["write_token"], "diag-e2e-b1-adopt-v2", INTENT)

    # 撤出 B_WITHDRAW；撤出+删除+同批号重建 B_RECREATE（不同工序）。
    withdraw_batch(case.conn, "B_WITHDRAW")
    withdraw_batch(case.conn, "B_RECREATE")
    delete_batch(case.conn, "B_RECREATE")
    case.batch("B_RECREATE", due_date="2026-09-08")
    case.operation("B_RECREATE", op_code="R-NEW", unit_us=2 * HOUR_US)
    case.conn.commit()

    client = _make_report_client(case.conn, now=datetime(2026, 9, 10, 12, 0))
    resp = client.get("/api/workbench/v1/reports/overdue")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    payload = resp.get_json()
    by_id = {row["batch_label"]: row for row in payload["data"]["rows"]}
    assert {"B_WITHDRAW", "B_RECREATE", "B_CLOSED"} <= set(by_id), sorted(by_id)

    # 1. 重建同名新批次 B_RECREATE 与已撤出 B_WITHDRAW 绝不串入旧计划 planned_overdue 明细，诚实标 missing_operation_breakdown。
    for bid in ("B_WITHDRAW", "B_RECREATE"):
        assert by_id[bid]["bucket_label"] == "未排程超期"
        diag = _assert_public_diagnosis(
            by_id[bid]["delay_diagnosis"], expected_kind="unscheduled_overdue", expected_basis="report_live"
        )
        assert any(g["code"] == "missing_operation_breakdown" for g in diag["data_gaps"]), diag
        assert [item["code"] for item in diag["confirmed_items"]] == ["unscheduled_overdue"], diag
        assert "最晚完工工序" not in diag["explanation"]

    # 2. 已退出当前正式版的结案完工批次 B_CLOSED：绝不写“已报完工固定”，且绝不签发当前正式计划甘特定位。
    assert by_id["B_CLOSED"]["bucket_label"] == "实际超期"
    closed_diag = _assert_public_diagnosis(
        by_id["B_CLOSED"]["delay_diagnosis"], expected_kind="actual_overdue", expected_basis="report_live"
    )
    assert "已报完工固定" not in closed_diag["explanation"]
    assert "最晚完工工序为" not in closed_diag["explanation"]
    assert closed_diag["check_targets"]
    assert "gantt" not in {target["view"] for target in closed_diag["check_targets"]}, closed_diag["check_targets"]

    # 3. 超期清单 CSV 与 XLSX 逐格与 JSON 四列原文完全一致。
    snap_ref = payload["meta"]["snapshot_ref"]
    csv_resp = client.get("/api/workbench/v1/reports/overdue/export", query_string={"format": "csv", "snapshot_ref": snap_ref})
    assert csv_resp.status_code == 200
    csv_by_id = {r["批次"].lstrip("'"): r for r in csv.DictReader(io.StringIO(csv_resp.data.decode("utf-8-sig")))}
    xlsx_resp = client.get("/api/workbench/v1/reports/overdue/export", query_string={"format": "xlsx", "snapshot_ref": snap_ref})
    assert xlsx_resp.status_code == 200
    wb = load_workbook(io.BytesIO(xlsx_resp.data), read_only=True)
    try:
        xlsx_by_id = {r[1]: r for r in list(wb["超期清单"].iter_rows(values_only=True))[1:]}
    finally:
        wb.close()
    for bid in ("B_WITHDRAW", "B_RECREATE", "B_CLOSED"):
        d = by_id[bid]["delay_diagnosis"]
        expected_cells = (d["summary"], d["explanation"], d["gap_text"], d["suggestion"])
        assert tuple(csv_by_id[bid][h].lstrip("'") for h in DELAY_DIAGNOSIS_EXPORT_HEADERS) == expected_cells
        assert tuple(xlsx_by_id[bid][-4:]) == expected_cells


def test_b2_decision_reference_workspace_selected_and_full_candidate_with_extra_baseline_batch(candidate_case):
    """B2 实证回归：正式版含 B1+B2（均超期），新排产仅选 B1 时，正式对照工作区 selected_batches 与 full_candidate
    均返回完整 delivery_risks.issues、每行 last_operations 及 B1（已存）与 B2（额外基线补算）的准确 delay_diagnosis。"""
    from core.services.workbench.run.decision_workspace import (
        load_reference_workspace,
        load_reference_workspace_base,
        project_reference_workspace_from_base,
    )
    from tests.workbench.batch_support import withdraw_batch

    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-08")
    case.operation("B2", op_code="B2-OP1", unit_us=HOUR_US)
    case.conn.commit()

    _, v1_refs = compute(case, case.settings("B1", "B2", start_date="2026-09-09"), key="diag-e2e-b2-run-v1")
    adopter = adoption_service(case.conn)
    p1 = adopter.preview(v1_refs[0])
    assert p1["validation"]["can_adopt"], p1
    adopter.adopt(v1_refs[0], p1["write_context"]["write_token"], "diag-e2e-b2-adopt-v1", INTENT)

    # 撤出 B2 后仅选 B1 跑新排产，使受理时正式基线包含未被本轮受理的额外批次 B2。
    withdraw_batch(case.conn, "B2")
    run_ref, v2_refs = compute(case, case.settings("B1", start_date="2026-09-09"), key="diag-e2e-b2-run-v2")
    cand_ref = v2_refs[0]
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")

    for view_name, expected_refs in (
        ("selected_batches", {b1_ref}),
        ("full_candidate", {b1_ref, b2_ref}),
    ):
        query = admit_decision_query(
            selected_candidate_ref=cand_ref, comparison_mode="admission_official", resource_view=view_name
        )
        ws, _ = read_view(
            load_reference_workspace,
            case.conn,
            run_ref,
            bind_snapshot=FIRST_READ["bind_snapshot"],
            admitted_query=query,
        )
        risks = ws["delivery_risks"]
        assert isinstance(risks["issues"], list)
        by_ref = {row["batch_ref"]: row for row in risks["items"]}
        assert set(by_ref) == expected_refs
        for ref in expected_refs:
            row = by_ref[ref]
            assert isinstance(row["last_operations"], list) and len(row["last_operations"]) >= 1
            assert isinstance(row["issues"], list)
            _assert_public_diagnosis(
                row["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
            )

        # 同时核验缓存底盘路径（load_reference_workspace_base + project_reference_workspace_from_base）一致。
        from web.routes.workbench.read_context import fact_value

        admitted_calls = []

        def _admit_default_scope(scope_template, default_start, default_end, state_dict):
            assert scope_template["run_ref"] == run_ref
            assert scope_template["resource_view"] == view_name
            assert default_start <= default_end
            assert state_dict
            fp = fact_value(state_dict)
            admitted_calls.append((dict(scope_template), default_start, default_end, fp))
            return fp

        loaded = load_reference_workspace_base(
            case.conn,
            run_ref,
            resource_view=view_name,
            admit_default_scope=_admit_default_scope,
        )
        assert len(admitted_calls) == 1
        assert loaded.snapshot == admitted_calls[0][3]
        base, _graph = loaded.project()
        from_base = project_reference_workspace_from_base(
            base,
            scope={**base.scope_template, "selected_candidate_ref": cand_ref,
                   "range_start": base.default_range_start, "range_end": base.default_range_end},
            window_bounds=base.default_window_bounds,
            selected_ref=cand_ref,
            batch_ref=None,
        )
        assert isinstance(from_base["delivery_risks"]["issues"], list)
        base_by_ref = {row["batch_ref"]: row for row in from_base["delivery_risks"]["items"]}
        assert set(base_by_ref) == expected_refs
        for ref in expected_refs:
            assert len(base_by_ref[ref]["last_operations"]) >= 1
            _assert_public_diagnosis(
                base_by_ref[ref]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
            )


def test_m1_outside_actual_occupancy_blocks_false_sufficient_capacity_across_carriers(candidate_case):
    """M1 实证回归：范围外已报完工序 B1 占 M1/O1 08:00-11:00 推迟选区内 B2 到 11:00-12:00，
    候选工作区、排产决策与试调均必须准确报出设备/人员占用，绝不误签 sufficient_capacity！"""
    from tests.workbench.compute_business_support import report as report_exec

    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1, due_date='2026-09-25' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=? WHERE id=?", (3 * HOUR_US, case.op_id))
    case.batch("B2", quantity=1, due_date="2026-09-08")
    case.operation("B2", op_code="B2-OP1", machine_id="M1", operator_id="O1", unit_us=HOUR_US)
    case.conn.commit()

    # v1 仅排 B1，并在 09-09 08:00-11:00 实际报工完工（占用 M1/O1）。
    _, v1_refs = compute(case, case.settings("B1", start_date="2026-09-09"), key="diag-e2e-m1-run-v1")
    adopter = adoption_service(case.conn)
    p1 = adopter.preview(v1_refs[0])
    assert p1["validation"]["can_adopt"], p1
    adopter.adopt(v1_refs[0], p1["write_context"]["write_token"], "diag-e2e-m1-adopt-v1", INTENT)
    report_exec(
        case,
        case.op_id,
        at=datetime(2026, 9, 9, 11, 5),
        start="2026-09-09T08:00:00",
        end="2026-09-09T11:00:00",
        quantity=1,
        hours=3.0,
    )

    # 新排产仅选 B2（B1 是范围外已报完实占！），B2 被推到 11:00-12:00 完工且超期。
    run_ref, v2_refs = compute(case, case.settings("B2", start_date="2026-09-09"), key="diag-e2e-m1-run-v2")
    cand_ref = v2_refs[0]
    b2_ref = case.ref("batch", "B2")

    # 1. 候选工作区
    cand_reader = WorkbenchRunCandidateQueryService(case.conn)
    with cand_reader.store.snapshot():
        source, cand_dto = cand_reader.load_workspace_source(cand_ref)
    base, _ = build_candidate_workspace_base(source, candidate_dto=cand_dto)
    cand_ws = project_candidate_workspace_from_base(base, RunCandidateReadScope(cand_ref))
    b2_cand = next(r for r in cand_ws["delivery_risks"]["items"] if r["batch_ref"] == b2_ref)
    cand_diag = _assert_public_diagnosis(
        b2_cand["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
    )
    assert any(item["code"] in ("machine_busy", "operator_saturated") for item in cand_diag["confirmed_items"]), cand_diag
    assert "sufficient_capacity" not in {clue["code"] for clue in cand_diag["possible_clues"]}, cand_diag

    # 2. 排产决策对比
    dec_query = admit_decision_query(selected_candidate_ref=cand_ref, comparison_mode="admission_official")
    dec_batches, _ = read_view(
        load_decision_details,
        case.conn,
        run_ref,
        "batches",
        bind_snapshot=FIRST_READ["bind_snapshot"],
        filters=normalize_filters("batches"),
        admitted_query=dec_query,
    )
    b2_dec = next(r for r in dec_batches["items"] if r["batch_ref"] == b2_ref)
    dec_diag = _assert_public_diagnosis(
        b2_dec["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
    )
    assert any(item["code"] in ("machine_busy", "operator_saturated") for item in dec_diag["confirmed_items"]), dec_diag
    assert "sufficient_capacity" not in {clue["code"] for clue in dec_diag["possible_clues"]}, dec_diag

    # 3. 试调草稿（以该候选建稿）同样通过 DraftOccupancy 看到范围外实占，绝不误签 sufficient_capacity。
    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="diag-e2e-m1-trial-create-01")
    b2_trial = next(r for r in draft["impacts"] if r["batch_ref"] == b2_ref)
    trial_diag = _assert_public_diagnosis(
        b2_trial["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live"
    )
    assert any(item["code"] in ("machine_busy", "operator_saturated") for item in trial_diag["confirmed_items"]), trial_diag
    assert "sufficient_capacity" not in {clue["code"] for clue in trial_diag["possible_clues"]}, trial_diag


def test_m3_m5_m9_trial_material_gate_stale_batch_paused_remainder_and_field_nav(trial_case):
    """M3① + M3③ + M5(试调暂停余段) + M9②(试调跳现场零 404) 端到端实证。"""
    from core.services.workbench.execution.ledger import ExecutionLedgerService
    from tests.workbench.compute_business_support import downtime, material_requirement, pause

    case = trial_case
    # M3①：试调物料放行日 2026-09-10 推迟 B1 到 09-10 08:00-11:00（计划起点 09-09，交期 09-09），诊断必须命中 gate_material！
    case.conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES ('M_ANC','锚点机','active')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M_ANC','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name,status,max_concurrent_machines) VALUES ('O_ANC','锚点工','active',1)")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O_ANC','M_ANC')")
    case.batch("B_ANCHOR", quantity=1, due_date="2026-09-25")
    anc_op_id = case.operation("B_ANCHOR", op_code="ANC-1", machine_id="M_ANC", operator_id="O_ANC", unit_us=HOUR_US)
    case.conn.commit()
    batch_command(case, "B1", due_date="2026-09-09")
    material_requirement(case, "B1", case.op_id, 1, [("2026-09-10", 1)])
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": anc_op_id, "machine_id": "M_ANC", "operator_id": "O_ANC",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:00:00"},
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-10T08:00:00", "end_time": "2026-09-10T11:00:00"},
        ],
        adopted_at="2026-09-09T07:00:00",
    )
    case.conn.commit()
    draft_mat = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="diag-e2e-m3-mat-draft-01")
    b1_mat = next(r for r in draft_mat["impacts"] if r["batch_id"] == "B1")
    mat_diag = _assert_public_diagnosis(
        b1_mat["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live"
    )
    assert any(item["code"] == "gate_material" for item in mat_diag["confirmed_items"]), mat_diag

    # M3③：撤出 B1 并修改现库批次数量，使该批进入 stale_batch_ids，诊断必须说明“批次数量或工序资料已变化”，绝不误报“工序有时间冲突”！
    from tests.workbench.batch_support import withdraw_batch
    from tests.workbench.trial_support import read_draft

    withdraw_batch(case.conn, "B1")
    batch_command(case, "B1", quantity=5)
    reloaded = read_draft(case.conn, draft_mat["draft_ref"])
    b1_stale = next(r for r in reloaded["impacts"] if r["batch_id"] == "B1")
    stale_diag = _assert_public_diagnosis(
        b1_stale["after"]["delay_diagnosis"], expected_kind="unresolved", expected_basis="trial_live"
    )
    assert any(item["code"] == "trial_batch_stale" for item in stale_diag["confirmed_items"]), stale_diag
    assert "批次数量或工序资料已变化" in stale_diag["summary"]
    assert "时间冲突" not in stale_diag["summary"] and "时间冲突" not in stale_diag["explanation"]

    # 恢复 B1 数量为 3 且恢复齐套（含 1 件已报工 + 暂停，剩余 2 件 × 1h = 2h 余段工时），测试 M5 + M9②。
    case.conn.execute("DELETE FROM BatchMaterialArrivals")
    case.conn.execute("DELETE FROM BatchMaterials")
    case.conn.commit()
    batch_command(case, "B1", quantity=3, ready_status="yes")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=? WHERE id=?", (HOUR_US, case.op_id))
    case.conn.commit()
    # 重发正式版 v2 覆盖 B1 2026-09-10 08:00-10:00（余段 2h），在 09-09 08:00-09:00 报工 1 件并 09:00 暂停；
    # 同日 M1 10:00-16:00 停机 -> 09:00-10:00 仅 1h 可用工时 < 余段 2h -> 签发 insufficient_before_barrier 且不倒灌 00-08！
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": anc_op_id, "machine_id": "M_ANC", "operator_id": "O_ANC",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:00:00"},
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-10T08:00:00", "end_time": "2026-09-10T10:00:00"},
        ],
        adopted_at="2026-09-09T07:00:00",
    )
    case.conn.commit()
    case.writer = None
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService
    case.writer = WorkbenchProductionReportService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 9, 0), actor_provider=lambda: "local-os-user"
    )
    rep_outcome = case.command("create", case.task(2, case.op_id), case.values(
        1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1.0,
        actual_machine_ref=case.ref("machine", "M1"), actual_operator_ref=case.ref("operator", "O1"),
    ))
    assert rep_outcome["result"] == "committed", rep_outcome
    pause(case, case.op_id, at=datetime(2026, 9, 9, 9, 30), key="diag-e2e-m5-pause-01")
    downtime(case, "M1", datetime(2026, 9, 9, 10, 0), datetime(2026, 9, 9, 16, 0))
    case.conn.commit()

    draft_pause = create(case, {"base": {"plan_ref": case.plan_ref(2)}}, key="diag-e2e-m5-pause-draft-01")
    b1_pause = next(r for r in draft_pause["impacts"] if r["batch_id"] == "B1")
    pause_diag = _assert_public_diagnosis(
        b1_pause["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live"
    )
    assert any(item["code"] == "insufficient_before_barrier" for item in pause_diag["confirmed_items"]), pause_diag
    pause_gate = next((item for item in pause_diag["confirmed_items"] if item["code"] == "gate_pause"), None)
    assert pause_gate is not None and pause_gate["duration_hours"] == 0.5, pause_diag

    # M9②：清除 M1 停机并按暂停释放时刻 09:30 安排余段，使暂停释放成为唯一主焦点（产出 field 跳转），
    # 核验正式来源与候选来源试调跳 field 零 404！
    case.conn.execute("DELETE FROM MachineDowntimes")
    batch_command(case, "B1", due_date="2026-09-08")
    publish_official_plan(
        case.conn,
        3,
        [
            {"op_id": anc_op_id, "machine_id": "M_ANC", "operator_id": "O_ANC",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:00:00"},
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T09:30:00", "end_time": "2026-09-09T11:30:00"},
        ],
        adopted_at="2026-09-09T09:30:00",
    )
    case.conn.commit()
    draft_pause_nav = create(case, {"base": {"plan_ref": case.plan_ref(3)}}, key="diag-e2e-m9-off-draft-01")
    b1_pause_nav = next(r for r in draft_pause_nav["impacts"] if r["batch_id"] == "B1")
    pause_nav_diag = _assert_public_diagnosis(
        b1_pause_nav["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live"
    )
    field_targets = [t for t in pause_nav_diag["check_targets"] if t["view"] == "field"]
    assert field_targets, pause_nav_diag["check_targets"]
    ledger = ExecutionLedgerService(case.conn)
    for target in field_targets:
        ctx = target["context"]
        assert ctx.get("operation_ref")
        assert ctx["task_ref"] == case.task(3, case.op_id)
        assert ctx["plan_ref"] == case.plan_ref(3)
        with ledger.read_snapshot() as scope:
            loaded_exec = ledger.load(scope, [ctx["operation_ref"]], include_history=True)
            assert ctx["operation_ref"] in loaded_exec["current_tasks"]

    # 候选来源试调：绝不把试调 task_ref 配正式 plan_ref 签发给 field！
    _, cand_refs = compute(case, case.settings("B1", start_date="2026-09-09"), key="diag-e2e-m9-cand-run-01")
    draft_cand = create(case, {"base": {"candidate_ref": cand_refs[0]}}, key="diag-e2e-m9-cand-draft-01")
    b1_cand_trial = next(r for r in draft_cand["impacts"] if r["batch_id"] == "B1")
    cand_trial_diag = _assert_public_diagnosis(
        b1_cand_trial["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live"
    )
    cand_field_targets = [t for t in cand_trial_diag["check_targets"] if t["view"] == "field"]
    assert cand_field_targets, cand_trial_diag["check_targets"]
    for target in cand_field_targets:
        ctx = target["context"]
        assert "plan_ref" not in ctx and "task_ref" not in ctx, ctx
        assert ctx.get("operation_ref")
        with ledger.read_snapshot() as scope:
            loaded_exec = ledger.load(scope, [ctx["operation_ref"]], include_history=True)
            assert ctx["operation_ref"] in loaded_exec["current_tasks"]


def test_m3_m6_m8_material_after_window_merged_external_urgent_shift_and_single_batch_pause(candidate_case):
    """M3②(material_after_window 带日期文案) + M6①(正式版/正式对照/候选一致合并外协组) +
    M8①(急件班正式对照不误判休班) + M8②(单批暂停不污染无关批次)。"""
    from tests.workbench.compute_business_support import material_requirement, pause
    from tests.workbench.compute_business_support import report as report_exec

    case = candidate_case
    # 1. M3②：物料预计 2026-09-20 到齐（晚于排产止日 2026-09-12）-> material_after_window。
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.batch("B_MAT_LATE", due_date="2026-09-08")
    op_mat = case.operation("B_MAT_LATE", op_code="ML-1", unit_us=HOUR_US)
    material_requirement(case, "B_MAT_LATE", op_mat, 1, [("2026-09-20", 1)])

    # 2. M8①：急件班（2026-09-09 allow_normal='no', allow_urgent='yes'）+ 急件批次 B_URGENT。
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkCalendar(date, day_type, efficiency_bp, allow_normal, allow_urgent, periods_json) "
        "VALUES ('2026-09-09', 'holiday', 10000, 'no', 'yes', '[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')"
    )
    case.batch("B_URGENT", quantity=1, priority="urgent", due_date="2026-09-08")
    case.operation("B_URGENT", op_code="U-1", unit_us=2 * HOUR_US)

    # 3. M8②：B_PAUSED（稍后在 v1 上报工并暂停），用于检验单批暂停绝不把 missing_execution 污染到 B1 / B_URGENT。
    case.batch("B_PAUSED", quantity=3, due_date="2026-09-08")
    op_paused = case.operation("B_PAUSED", op_code="P-1", unit_us=HOUR_US)

    # 4. M6①：合并外协组（同一批次连续两道合并外协工序，周期 2 天），检验候选/正式版/正式对照均有 external_cycle。
    case.conn.execute("INSERT OR IGNORE INTO OpTypes(op_type_id, name, category) VALUES ('EXT1', '热处理', 'external')")
    case.conn.execute("INSERT OR IGNORE INTO Suppliers(supplier_id, name, status) VALUES ('SUP1', '华东外协', 'active')")
    case.conn.execute("INSERT OR IGNORE INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('SUP1', 'EXT1')")
    case.batch("B_EXT", quantity=1, due_date="2026-09-08")
    ext_op1 = case.operation(
        "B_EXT", seq=1, op_code="E-1", op_type_id="EXT1", op_type_name="热处理",
        source="external", supplier_id="SUP1", machine_id=None, operator_id=None, ext_us=48 * HOUR_US,
    )
    ext_op2 = case.operation(
        "B_EXT", seq=2, op_code="E-2", op_type_id="EXT1", op_type_name="热处理",
        source="external", supplier_id="SUP1", machine_id=None, operator_id=None, ext_us=48 * HOUR_US,
    )
    grp_ref = "7" * 48
    for oid, seq, tpl_id, tpl_ref in ((ext_op1, 1, 101, "a" * 48), (ext_op2, 2, 102, "b" * 48)):
        case.conn.execute(
            "INSERT OR REPLACE INTO BatchExternalContexts("
            "operation_id, part_no, sequence, template_operation_id, template_status, template_operation_ref, "
            "group_id, start_sequence, end_sequence, merge_mode, total_us, supplier_id, group_ref, origin, captured_at"
            ") VALUES (?, 'P1', ?, ?, 'active', ?, 'GRP-EXT-1', 1, 2, 'merged', ?, 'SUP1', ?, 'template_copy', '2026-09-01T00:00:00')",
            (oid, seq, tpl_id, tpl_ref, 48 * HOUR_US, grp_ref),
        )
    case.conn.commit()

    run1, refs1 = compute(
        case,
        case.settings(
            "B1", "B_MAT_LATE", "B_URGENT", "B_PAUSED", "B_EXT",
            start_date="2026-09-09", end_date="2026-09-12", material_strategy="stage",
        ),
        key="diag-e2e-m368-run-v1",
    )
    cand1 = refs1[0]
    b_mat_ref = case.ref("batch", "B_MAT_LATE")
    b_urg_ref = case.ref("batch", "B_URGENT")
    b_ext_ref = case.ref("batch", "B_EXT")
    b_pau_ref = case.ref("batch", "B_PAUSED")

    # 检查候选：B_MAT_LATE 命中 material_after_window 且带预计到齐日期 2026-09-20；B_EXT 有 external_cycle（48h，不重复计算成 96h）。
    cand_reader = WorkbenchRunCandidateQueryService(case.conn)
    with cand_reader.store.snapshot():
        src1, dto1 = cand_reader.load_workspace_source(cand1)
    base1, _ = build_candidate_workspace_base(src1, candidate_dto=dto1)
    ws1 = project_candidate_workspace_from_base(base1, RunCandidateReadScope(cand1))
    ws1_by_ref = {r["batch_ref"]: r for r in ws1["delivery_risks"]["items"]}
    mat_cand_diag = _assert_public_diagnosis(
        ws1_by_ref[b_mat_ref]["delay_diagnosis"], expected_kind="incomplete", expected_basis="run_admission"
    )
    assert any(item["code"] == "material_after_window" and "2026-09-20" in item["detail"] for item in mat_cand_diag["confirmed_items"]), mat_cand_diag
    assert "因缺料暂未安排" not in mat_cand_diag["explanation"]

    ext_cand_diag = _assert_public_diagnosis(
        ws1_by_ref[b_ext_ref]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
    )
    ext_cand_ledger = next(item for item in ext_cand_diag["ledger_items"] if item["phase"] == "external_cycle")
    assert ext_cand_ledger["duration_hours"] == 48.0, ext_cand_diag

    # 采用 v1 成为正式版，然后给 B_PAUSED 报工 1 件并暂停，再排 v2 并采用，使 v2 冻结 B_PAUSED 的 pause_ref。
    adopter = adoption_service(case.conn)
    p1 = adopter.preview(cand1)
    assert p1["validation"]["can_adopt"], p1
    adopted1 = adopter.adopt(cand1, p1["write_context"]["write_token"], "diag-e2e-m368-adopt-v1", INTENT)
    plan1_ref = adopted1["data"]["official_plan"]["plan_ref"]

    # 检验正式版 v1：M3② 区分 material_after_window；M6① 合并外协组 48h 不翻倍。
    plan_reader = WorkbenchPlanQueryService(case.conn)
    with plan_reader.read_snapshot() as ctx:
        plan1_loaded = plan_reader.workspace(ctx, PlanReadScope(plan1_ref))
    plan1 = plan1_loaded.project()
    plan1_by_ref = {r["batch_ref"]: r for r in plan1["projections"]["delivery_risks"]["items"]}
    mat_plan_diag = _assert_public_diagnosis(
        plan1_by_ref[b_mat_ref]["delay_diagnosis"], expected_kind="incomplete", expected_basis="official_archive"
    )
    assert any(item["code"] == "material_after_window" for item in mat_plan_diag["confirmed_items"]), mat_plan_diag
    ext_plan_diag = _assert_public_diagnosis(
        plan1_by_ref[b_ext_ref]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="official_archive"
    )
    ext_plan_ledger = next(item for item in ext_plan_diag["ledger_items"] if item["phase"] == "external_cycle")
    assert ext_plan_ledger["duration_hours"] == 48.0, ext_plan_diag

    # 给 B_PAUSED 在 v1 报工 1 件并暂停，重排并采用为 v2（v2 持有 B_PAUSED 的 pause_ref）。
    report_exec(
        case,
        op_paused,
        at=datetime(2026, 9, 10, 9, 0),
        start="2026-09-10T08:00:00",
        end="2026-09-10T09:00:00",
        quantity=1,
        hours=1.0,
    )
    pause(case, op_paused, at=datetime(2026, 9, 10, 9, 0), key="m8-single-pause-01")
    run2, refs2 = compute(
        case,
        case.settings(
            "B1", "B_MAT_LATE", "B_URGENT", "B_PAUSED", "B_EXT",
            start_date="2026-09-09", end_date="2026-09-12", material_strategy="stage",
        ),
        key="diag-e2e-m368-run-v2",
    )
    p2 = adopter.preview(refs2[0])
    assert p2["validation"]["can_adopt"], p2
    adopted2 = adopter.adopt(refs2[0], p2["write_context"]["write_token"], "diag-e2e-m368-adopt-v2", INTENT)
    plan2_ref = adopted2["data"]["official_plan"]["plan_ref"]

    # M8②（正式计划）：B_PAUSED 带 missing_execution，而无关批次 B_URGENT / B_EXT 绝不沾染 missing_execution！
    with plan_reader.read_snapshot() as ctx:
        plan2_loaded = plan_reader.workspace(ctx, PlanReadScope(plan2_ref))
    plan2 = plan2_loaded.project()
    plan2_by_ref = {r["batch_ref"]: r for r in plan2["projections"]["delivery_risks"]["items"]}
    pau_plan2_diag = _assert_public_diagnosis(plan2_by_ref[b_pau_ref]["delay_diagnosis"], expected_kind="planned_overdue")
    urg_plan2_diag = _assert_public_diagnosis(plan2_by_ref[b_urg_ref]["delay_diagnosis"], expected_kind="planned_overdue")
    assert any(g["code"] == "missing_execution" for g in pau_plan2_diag["data_gaps"]), pau_plan2_diag
    assert "missing_execution" not in {g["code"] for g in urg_plan2_diag["data_gaps"]}, urg_plan2_diag

    # M8① + M8② + M6①（正式对照 register_run_official_delay）：再跑一轮以 v2 为正式基准的排产，
    # 检验 B_URGENT 在急件班不误判 non_working、B_EXT 外协组 48h、B_PAUSED 有 missing_execution 但 B_URGENT 无！
    run3, refs3 = compute(
        case,
        case.settings(
            "B1", "B_MAT_LATE", "B_URGENT", "B_PAUSED", "B_EXT",
            start_date="2026-09-09", end_date="2026-09-12", material_strategy="stage",
        ),
        key="diag-e2e-m368-run-v3",
    )
    dec_query = admit_decision_query(selected_candidate_ref=refs3[0], comparison_mode="admission_official")
    dec_batches, _ = read_view(
        load_decision_details,
        case.conn,
        run3,
        "batches",
        bind_snapshot=FIRST_READ["bind_snapshot"],
        filters=normalize_filters("batches"),
        admitted_query=dec_query,
    )
    dec_by_ref = {r["batch_ref"]: r for r in dec_batches["items"]}
    # B_URGENT 正式对照侧：09-09 仅允许急件（allow_normal='no', allow_urgent='yes'），必须识别为急件，计划加工时段不应误判为休班。
    urg_before = _assert_public_diagnosis(
        dec_by_ref[b_urg_ref]["before"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
    )
    assert any(item["phase"] == "planned_working" for item in urg_before["ledger_items"]), urg_before
    assert "missing_execution" not in {g["code"] for g in urg_before["data_gaps"]}, urg_before
    # B_PAUSED 正式对照侧：带 missing_execution。
    pau_before = _assert_public_diagnosis(
        dec_by_ref[b_pau_ref]["before"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
    )
    assert any(g["code"] == "missing_execution" for g in pau_before["data_gaps"]), pau_before
    # B_EXT 正式对照侧：合并外协组 48h 一致。
    ext_before = _assert_public_diagnosis(
        dec_by_ref[b_ext_ref]["before"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
    )
    ext_before_ledger = next(item for item in ext_before["ledger_items"] if item["phase"] == "external_cycle")
    assert ext_before_ledger["duration_hours"] == 48.0, ext_before


def test_r2_multi_segment_focus_resources_process_pred_zero_work_and_external_actual():
    """R2-M3 + R2-M5 + R2-M6 + R2-m2：多段转机焦点绑定真实分段资源、前序衔接消费真实前序名称/ref、
    零工时点余段+已知 0 工时不误置 missing_effort、单道外协实绩不落休班。"""
    day = "2026-09-09"
    next_day = "2026-09-10"
    anchor_us = datetime_to_us(datetime(2026, 9, 9, 8, 0))
    periods = '[{"start":"08:00","end":"16:00","day_offset":0}]'
    cal_rows = CalendarRows(
        defaults=(),
        global_days=(
            {
                "date": day,
                "day_type": "workday",
                "efficiency_bp": 10000,
                "allow_normal": "yes",
                "allow_urgent": "yes",
                "periods_json": periods,
            },
            {
                "date": next_day,
                "day_type": "workday",
                "efficiency_bp": 10000,
                "allow_normal": "yes",
                "allow_urgent": "yes",
                "periods_json": periods,
            },
        ),
        personal_days=(),
        operator_shifts={},
        shift_profiles={},
        shift_patterns=(),
        machines={
            "M1": {"machine_id": "M1", "name": "一号车床", "status": "active"},
            "M2": {"machine_id": "M2", "name": "二号车床", "status": "active"},
        },
        operators={
            "O1": {"operator_id": "O1", "name": "张师傅", "status": "active", "max_concurrent_machines": 1},
            "O2": {"operator_id": "O2", "name": "李师傅", "status": "active", "max_concurrent_machines": 1},
        },
        downtimes=(
            {
                "machine_id": "M2",
                "status": "active",
                "start_us": datetime_to_us(datetime(2026, 9, 9, 10, 0)),
                "end_us": datetime_to_us(datetime(2026, 9, 9, 16, 0)),
                "reason_code": "maintenance",
            },
        ),
    )
    encoder = CalendarContextEncoder(cal_rows, PeriodFactsCache())
    delivery_req = DeliveryRequest()
    diag_req = DelayDiagnosisRequest()
    m1_ref, m2_ref = "1" * 48, "2" * 48
    o1_ref, o2_ref = "4" * 48, "5" * 48
    nav_ctx = {"run_ref": "c" * 48, "candidate_ref": "d" * 48}

    # 1. 多段转机节点：实绩段在 M1/O1 (08:00-10:00)，计划段转到 M2/O2 (09-10 08:00-10:00)，M2 在 09-09 10:00-16:00 停机。
    # 故意把节点级 machine_ref/machine_label 设为 M1/一号车床，验证 focus_downtime 绑定的是分段资源 M2/二号车床！
    seg0_s = datetime_to_us(datetime(2026, 9, 9, 8, 0))
    seg0_e = datetime_to_us(datetime(2026, 9, 9, 10, 0))
    seg1_s = datetime_to_us(datetime(2026, 9, 10, 8, 0))
    seg1_e = datetime_to_us(datetime(2026, 9, 10, 10, 0))
    b_multi_ref, op_multi_ref = "a" * 48, "b" * 48
    head_multi = {"batch_id": "B_MULTI", "part_no": "P1", "part_name": "轴", "quantity": 2, "priority": "normal", "due_date": "2026-09-09"}
    idx_multi = delivery_req.batch(
        DeliveryBatch(head_multi, parse_stored_due_date("2026-09-09"), b_multi_ref, frozenset((op_multi_ref,)), (DeliveryTask(op_multi_ref, seg1_e),), False, ()),
        deferred_operation_refs=frozenset(),
    )
    src_multi = diag_req.add_source(
        anchor_us=anchor_us,
        members=(
            DelaySourceMember(op_multi_ref, seg0_s, seg0_e, "M1", "O1", True, label="第1序 车削"),
            DelaySourceMember(op_multi_ref, seg1_s, seg1_e, "M2", "O2", False, label="第1序 车削"),
        ),
    )
    diag_req.add_target(
        dlv_batch_idx=idx_multi,
        source_idx=src_multi,
        batch_ref=b_multi_ref,
        basis="run_admission",
        nodes=(
            DelayNodeSpec(
                operation_ref=op_multi_ref,
                label="第1序 车削",
                start_us=seg1_s,
                end_us=seg1_e,
                machine_key="M1",
                operator_key="O1",
                role=DELAY_ROLE_PAUSED,
                urgent=False,
                work_us=2 * HOUR_US,
                first_start_us=seg0_s,
                segments=(
                    DelayNodeSegmentSpec(
                        seg0_s, seg0_e, "M1", "O1", True,
                        resources=DelaySegmentResources(m1_ref, "一号车床", o1_ref, "张师傅"),
                    ),
                    DelayNodeSegmentSpec(
                        seg1_s, seg1_e, "M2", "O2", False,
                        resources=DelaySegmentResources(m2_ref, "二号车床", o2_ref, "李师傅"),
                    ),
                ),
                machine_ref=m1_ref,
                machine_label="一号车床",
                operator_ref=o1_ref,
                operator_label="张师傅",
                row_ref="9" * 48,
            ),
        ),
    )

    # 2. R2-m2 前后工序衔接：op1 (09-09 08:00-12:00) -> op2 (09-10 08:00-10:00)，确保 op2 命中 focus_process 时引用 op1。
    op1_ref, op2_ref, b_chain_ref = "1" * 47 + "a", "2" * 47 + "b", "3" * 47 + "c"
    op1_s = datetime_to_us(datetime(2026, 9, 9, 8, 0))
    op1_e = datetime_to_us(datetime(2026, 9, 9, 16, 0))
    op2_s = datetime_to_us(datetime(2026, 9, 10, 8, 0))
    op2_e = datetime_to_us(datetime(2026, 9, 10, 10, 0))
    head_chain = {"batch_id": "B_CHAIN", "part_no": "P1", "part_name": "轴", "quantity": 1, "priority": "normal", "due_date": "2026-09-09"}
    idx_chain = delivery_req.batch(
        DeliveryBatch(
            head_chain, parse_stored_due_date("2026-09-09"), b_chain_ref,
            frozenset((op1_ref, op2_ref)), (DeliveryTask(op1_ref, op1_e), DeliveryTask(op2_ref, op2_e)), False, (),
        ),
        deferred_operation_refs=frozenset(),
    )
    src_chain = diag_req.add_source(
        anchor_us=anchor_us,
        members=(
            DelaySourceMember(op1_ref, op1_s, op1_e, "M1", "O1", False, label="第1序 粗车"),
            DelaySourceMember(op2_ref, op2_s, op2_e, "M1", "O1", False, label="第2序 精车"),
        ),
    )
    diag_req.add_target(
        dlv_batch_idx=idx_chain,
        source_idx=src_chain,
        batch_ref=b_chain_ref,
        basis="run_admission",
        nodes=(
            DelayNodeSpec(
                operation_ref=op1_ref, label="第1序 粗车", start_us=op1_s, end_us=op1_e,
                machine_key="M1", operator_key="O1", role=DELAY_ROLE_PLANNED, urgent=False, work_us=8 * HOUR_US,
                segments=(DelayNodeSegmentSpec(op1_s, op1_e, "M1", "O1", False, resources=DelaySegmentResources(m1_ref, "一号车床", o1_ref, "张师傅")),),
                machine_ref=m1_ref, machine_label="一号车床", operator_ref=o1_ref, operator_label="张师傅", row_ref="8" * 48,
            ),
            DelayNodeSpec(
                operation_ref=op2_ref, label="第2序 精车", start_us=op2_s, end_us=op2_e,
                machine_key="M1", operator_key="O1", role=DELAY_ROLE_PLANNED, urgent=False,
                predecessor_op_refs=(op1_ref,), work_us=2 * HOUR_US,
                segments=(DelayNodeSegmentSpec(op2_s, op2_e, "M1", "O1", False, resources=DelaySegmentResources(m1_ref, "一号车床", o1_ref, "张师傅")),),
                machine_ref=m1_ref, machine_label="一号车床", operator_ref=o1_ref, operator_label="张师傅", row_ref="7" * 48,
            ),
        ),
    )

    # 3. R2-M5：零工时点余段 [09-10 08:00, 09-10 08:00] 接 08:00-10:00 实绩 + 已知 work_us == 0 ->
    # 绝不置 missing_effort，且 10:00-16:00 M2 停机区间仍被精准扫描到！
    b_zero_work_ref, op_zw_ref = "4" * 47 + "d", "5" * 47 + "e"
    pt_t = datetime_to_us(datetime(2026, 9, 10, 8, 0))
    head_zw = {"batch_id": "B_ZW", "part_no": "P1", "part_name": "轴", "quantity": 1, "priority": "normal", "due_date": "2026-09-09"}
    idx_zw = delivery_req.batch(
        DeliveryBatch(head_zw, parse_stored_due_date("2026-09-09"), b_zero_work_ref, frozenset((op_zw_ref,)), (DeliveryTask(op_zw_ref, pt_t),), False, ()),
        deferred_operation_refs=frozenset(),
    )
    src_zw = diag_req.add_source(
        anchor_us=anchor_us,
        members=(DelaySourceMember(op_zw_ref, seg0_s, seg0_e, "M1", "O1", True, label="第1序 终检"),),
    )
    diag_req.add_target(
        dlv_batch_idx=idx_zw,
        source_idx=src_zw,
        batch_ref=b_zero_work_ref,
        basis="run_admission",
        nodes=(
            DelayNodeSpec(
                operation_ref=op_zw_ref, label="第1序 终检", start_us=pt_t, end_us=pt_t,
                machine_key="M2", operator_key="O2", role=DELAY_ROLE_PAUSED, urgent=False,
                work_us=0, first_start_us=seg0_s,
                segments=(
                    DelayNodeSegmentSpec(seg0_s, seg0_e, "M1", "O1", True, resources=DelaySegmentResources(m1_ref, "一号车床", o1_ref, "张师傅")),
                    DelayNodeSegmentSpec(pt_t, pt_t, "M2", "O2", False, resources=DelaySegmentResources(m2_ref, "二号车床", o2_ref, "李师傅")),
                ),
                machine_ref=m2_ref, machine_label="二号车床", operator_ref=o2_ref, operator_label="李师傅", row_ref="6" * 48,
            ),
        ),
    )

    # 4. R2-M6：单道外协实绩前序（2026-09-09 16:00 - 2026-09-10 08:00 跨夜间休班）+ 后序自制计划 -> 外协实绩绝不记为休班！
    b_ext_act_ref, op_ea_ref, op_ea_next_ref = "6" * 47 + "a", "7" * 47 + "b", "8" * 47 + "c"
    ea_s = datetime_to_us(datetime(2026, 9, 9, 16, 0))
    ea_e = datetime_to_us(datetime(2026, 9, 10, 8, 0))
    ea_next_e = datetime_to_us(datetime(2026, 9, 10, 10, 0))
    head_ea = {"batch_id": "B_EXT_ACT", "part_no": "P1", "part_name": "轴", "quantity": 1, "priority": "normal", "due_date": "2026-09-09"}
    idx_ea = delivery_req.batch(
        DeliveryBatch(
            head_ea, parse_stored_due_date("2026-09-09"), b_ext_act_ref,
            frozenset((op_ea_ref, op_ea_next_ref)),
            (DeliveryTask(op_ea_ref, ea_e), DeliveryTask(op_ea_next_ref, ea_next_e)), False, (),
        ),
        deferred_operation_refs=frozenset(),
    )
    src_ea = diag_req.add_source(
        anchor_us=anchor_us,
        members=(DelaySourceMember(op_ea_next_ref, ea_e, ea_next_e, "M1", "O1", False, label="第2序 精车"),),
    )
    diag_req.add_target(
        dlv_batch_idx=idx_ea,
        source_idx=src_ea,
        batch_ref=b_ext_act_ref,
        basis="run_admission",
        nodes=(
            DelayNodeSpec(
                operation_ref=op_ea_ref, label="第1序 热处理", start_us=ea_s, end_us=ea_e,
                machine_key=None, operator_key=None, role=DELAY_ROLE_EXTERNAL_ACTUAL, urgent=False,
                source="external",
            ),
            DelayNodeSpec(
                operation_ref=op_ea_next_ref, label="第2序 精车", start_us=ea_e, end_us=ea_next_e,
                machine_key="M1", operator_key="O1", role=DELAY_ROLE_PLANNED, urgent=False,
                predecessor_op_refs=(op_ea_ref,), work_us=2 * HOUR_US,
                segments=(DelayNodeSegmentSpec(ea_e, ea_next_e, "M1", "O1", False, resources=DelaySegmentResources(m1_ref, "一号车床", o1_ref, "张师傅")),),
                machine_ref=m1_ref, machine_label="一号车床", operator_ref=o1_ref, operator_label="张师傅", row_ref="5" * 48,
            ),
        ),
    )

    dlv_proj, diag_proj = run_delivery_and_diagnosis_frame(delivery_req, diag_req, calendar_encoder=encoder)

    # 校验 1：多段转机停机焦点精确显示分段资源“二号车床”与 m2_ref，绝不串成节点级的“一号车床”/m1_ref；
    # 在候选侧同时产出设备资料与候选甘特定位按钮。
    multi_diag = _assert_public_diagnosis(
        diag_proj.public(idx_multi, carrier="candidate", nav_context={**nav_ctx, "batch_ref": b_multi_ref}),
        expected_kind="planned_overdue",
        expected_basis="run_admission",
    )
    dt_focus = next(item for item in multi_diag["confirmed_items"] if item["code"] == "focus_downtime")
    assert "二号车床" in dt_focus["detail"] and "一号车床" not in dt_focus["detail"], dt_focus
    assert {"label": "设备编号", "value": m2_ref} in dt_focus["references"], dt_focus
    assert any(t["view"] == "process" and t["context"].get("entity_ref") == m2_ref for t in multi_diag["check_targets"]), multi_diag["check_targets"]
    assert any(
        t["view"] == "gantt" and t["context"].get("selected_row_ref") == "9" * 48 and "在候选甘特定位工序" in t["label"]
        for t in multi_diag["check_targets"]
    ), multi_diag["check_targets"]

    # 校验 2：前序衔接焦点显示真实前序“第1序 粗车”并附前序工序 ref。
    chain_diag = _assert_public_diagnosis(
        diag_proj.public(idx_chain, carrier="candidate", nav_context={**nav_ctx, "batch_ref": b_chain_ref}),
        expected_kind="planned_overdue",
        expected_basis="run_admission",
    )
    proc_focus = next(item for item in chain_diag["confirmed_items"] if item["code"] == "focus_process")
    assert "前序 第1序 粗车 完工后衔接 第2序 精车" in proc_focus["detail"], proc_focus
    assert {"label": "前序工序", "value": op1_ref} in proc_focus["references"], proc_focus

    # 校验 3：零工时点余段 + 已知 0 工时不置 missing_effort，有停机客观账但绝不签发伪停机阻断焦点！
    zw_diag = _assert_public_diagnosis(
        diag_proj.public(idx_zw, carrier="candidate", nav_context={**nav_ctx, "batch_ref": b_zero_work_ref}),
        expected_kind="planned_overdue",
        expected_basis="run_admission",
    )
    assert "missing_effort" not in {g["code"] for g in zw_diag["data_gaps"]}, zw_diag
    assert any(item["code"] == "machine_downtime" for item in zw_diag["confirmed_items"]), zw_diag
    assert "focus_downtime" not in {item["code"] for item in zw_diag["confirmed_items"]}, zw_diag
    assert "停机" not in zw_diag["suggestion"], zw_diag

    # 校验 4：单道外协实绩（跨 16:00-08:00 夜间）归入实际报工/外协而不落为计划休班！
    ea_diag = _assert_public_diagnosis(
        diag_proj.public(idx_ea, carrier="candidate", nav_context={**nav_ctx, "batch_ref": b_ext_act_ref}),
        expected_kind="planned_overdue",
        expected_basis="run_admission",
    )
    assert ea_diag["ledger_items"] and "planned_non_working" not in {item["phase"] for item in ea_diag["ledger_items"]}, ea_diag
    assert any(item["phase"] == "actual_occupied" and item["duration_hours"] == 16.0 for item in ea_diag["ledger_items"]), ea_diag


def test_r2_trial_before_after_symmetry_labels_live_keys_and_now_ready_deferred(trial_case):
    """R2-M1 + R2-M2：候选来源试调 before 侧门控与待料原因对称、after 侧待料现已到齐诚实提示；
    历史正式版试调保存（names=True）含真实设备名与 missing_release；同码重建设备 live_keys 严格隔离。"""
    from tests.workbench.compute_business_support import downtime
    from tests.workbench.trial_support import read_draft

    case = trial_case
    # 1. 候选来源试调：B_GATE（到料 2026-09-10 推迟）、B_MAT_LATE（到料 2026-09-20 晚于窗）、B_MAT_NOW（缺料 -> 随后现场到齐）。
    case.conn.execute("UPDATE Machines SET name='一号精车' WHERE machine_id='M1'")
    case.conn.execute("UPDATE Operators SET name='张主操' WHERE operator_id='O1'")
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.conn.execute("INSERT OR IGNORE INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()

    def _add_mat_req(batch_id: str, op_id: int, qty: int, arrivals) -> None:
        with TransactionManager(case.conn).transaction():
            op_ref_val = case.conn.execute(
                "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_id),)
            ).fetchone()[0]
            b_ref = case.ref("batch", batch_id)
            scope = BatchFactScope(
                BatchFacts(case.conn, material_day="2026-09-09"), command=True, mode="single_instance", target_ref=b_ref
            )
            WorkbenchBatchMaterialService(case.conn).apply_normalized(
                scope,
                b_ref,
                normalize_material_changes({
                    "removed_keys": [],
                    "rows": [{
                        "row_key": None,
                        "material_ref": case.ref("material", "STEEL"),
                        "required_quantity": qty,
                        "available_quantity": 0,
                        "operation_ref": op_ref_val,
                        "arrivals": [{"arrival_date": day, "quantity": amount} for day, amount in arrivals],
                    }],
                }),
            )

    case.batch("B_MAT_LATE", due_date="2026-09-08")
    op_late = case.operation("B_MAT_LATE", op_code="RL-1", unit_us=HOUR_US)
    case.conn.commit()
    _add_mat_req("B_MAT_LATE", op_late, 1, [("2026-09-20", 1)])
    case.batch("B_MAT_NOW", due_date="2026-09-08")
    op_now = case.operation("B_MAT_NOW", op_code="RN-1", unit_us=HOUR_US)
    case.conn.commit()
    _add_mat_req("B_MAT_NOW", op_now, 2, [])
    case.batch("B_GATE", due_date="2026-09-08")
    op_gate = case.operation("B_GATE", op_code="RG-1", unit_us=HOUR_US)
    case.conn.commit()
    _add_mat_req("B_GATE", op_gate, 1, [("2026-09-10", 1)])
    case.conn.commit()

    _, cand_refs = compute(
        case,
        case.settings("B1", "B_GATE", "B_MAT_LATE", "B_MAT_NOW", start_date="2026-09-09", end_date="2026-09-12", material_strategy="stage"),
        key="diag-e2e-r2-trial-cand-run-01",
    )
    cand_draft = create(case, {"base": {"candidate_ref": cand_refs[0]}}, key="diag-e2e-r2-trial-cand-draft-01")
    cand_by_id = {row["batch_id"]: row for row in cand_draft["impacts"]}

    gate_before = _assert_public_diagnosis(
        cand_by_id["B_GATE"]["before"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live"
    )
    assert any(item["code"] == "gate_material" for item in gate_before["confirmed_items"]), gate_before
    late_before = _assert_public_diagnosis(
        cand_by_id["B_MAT_LATE"]["before"]["delay_diagnosis"], expected_kind="incomplete", expected_basis="trial_live"
    )
    assert any(item["code"] == "material_after_window" and "2026-09-20" in item["detail"] for item in late_before["confirmed_items"]), late_before
    now_before = _assert_public_diagnosis(
        cand_by_id["B_MAT_NOW"]["before"]["delay_diagnosis"], expected_kind="incomplete", expected_basis="trial_live"
    )
    assert any(item["code"] == "material_not_ready" for item in now_before["confirmed_items"]), now_before

    # 现场给 B_MAT_NOW 补齐物料 -> 重读草稿：交付仍为 deferred，但 after 诊断诚实提示“来源待料现已到齐，请重新排产”。
    case.conn.execute("UPDATE BatchMaterials SET available_qty=required_qty, ready_status='yes' WHERE batch_id='B_MAT_NOW'")
    case.conn.commit()
    reloaded_cand = read_draft(case.conn, cand_draft["draft_ref"])
    now_after_row = next(row for row in reloaded_cand["impacts"] if row["batch_id"] == "B_MAT_NOW")["after"]
    assert now_after_row["completion_state"] == "deferred"
    now_after_diag = _assert_public_diagnosis(
        now_after_row["delay_diagnosis"], expected_kind="incomplete", expected_basis="trial_live"
    )
    assert any(item["code"] == "source_deferred_now_ready" for item in now_after_diag["confirmed_items"]), now_after_diag
    assert "请重新排产" in now_after_diag["summary"] and "因物料未齐" not in now_after_diag["summary"]
    assert "重新执行排产" in now_after_diag["suggestion"]

    # 2. 基于历史正式版（v1，已发 v2 使其为非最新正式版）建稿与保存（覆盖 names=True）+ 同码重建设备隔离（R2-M2）。
    case.conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES ('M_REBUILD','老专用机','active')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M_REBUILD','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M_REBUILD')")
    case.batch("B_OLD_VER", quantity=1, due_date="2026-09-09")
    op_old_ver = case.operation("B_OLD_VER", op_code="OV-1", machine_id="M_REBUILD", operator_id="O1", unit_us=2 * HOUR_US)
    case.batch("B_BLK", quantity=1, due_date="2026-09-25")
    op_blk = case.operation("B_BLK", op_code="BLK-1", machine_id="M_REBUILD", operator_id="O2", unit_us=8 * HOUR_US)
    case.conn.execute("INSERT OR IGNORE INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M_REBUILD')")
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": op_blk, "machine_id": "M_REBUILD", "operator_id": "O2", "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T16:00:00"},
            {"op_id": op_old_ver, "machine_id": "M_REBUILD", "operator_id": "O1", "start_time": "2026-09-10T08:00:00", "end_time": "2026-09-10T10:00:00"},
        ],
        adopted_at="2026-09-09T07:00:00",
    )
    # 发布 v2（仅含 B1）使 v1 成为历史正式版。
    publish_official_plan(
        case.conn,
        2,
        [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"}],
        adopted_at="2026-09-09T07:30:00",
    )
    case.conn.commit()

    old_draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r2-trial-old-ver-create-01")
    old_b_row = next(row for row in old_draft["impacts"] if row["batch_id"] == "B_OLD_VER")
    old_before = _assert_public_diagnosis(
        old_b_row["before"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live"
    )
    # R4-M1 + R4-M2：正式来源试调 before 带 missing_release，保留客观账 machine_busy，绝不误发资源阻断焦点与资源首查建议。
    assert any(g["code"] == "missing_release" for g in old_before["data_gaps"]), old_before
    old_before_codes = {item["code"] for item in old_before["confirmed_items"]}
    assert "machine_busy" in old_before_codes, old_before
    assert not ({"focus_machine", "focus_downtime", "focus_operator"} & old_before_codes), old_before
    assert "同时期安排" not in old_before["suggestion"] and "停机" not in old_before["suggestion"], old_before
    # 同草稿的当前侧 after（放行资料齐全）合法签发 focus_machine 并带真实设备名“老专用机”，原安排行也保真原设备名称。
    old_after = _assert_public_diagnosis(
        old_b_row["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live"
    )
    assert any(item["code"] == "focus_machine" and "老专用机" in item["detail"] for item in old_after["confirmed_items"]), old_after
    assert not any("指定设备" in item["detail"] for item in old_after["confirmed_items"]), old_after
    old_row_item = next(r for r in old_draft["tasks"] if r["batch_id"] == "B_OLD_VER")
    assert old_row_item["original"]["machine_label"] == "老专用机", old_row_item

    # 保存基于历史正式版的草稿（验证 service.py:save names=True 不报 KeyError 且落盘含真实设备名）。
    svc = trial_service(case.conn)
    saved_old = written_scenario(
        svc,
        svc.save(old_draft["draft_ref"], {"name": "历史正式版试调"}, old_draft["write_context"]["write_token"], "r2-trial-old-ver-save-01"),
    )
    saved_old_row = next(row for row in saved_old["impacts"] if row["batch_id"] == "B_OLD_VER")
    saved_old_before = _assert_public_diagnosis(
        saved_old_row["before"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_saved"
    )
    saved_old_before_codes = {item["code"] for item in saved_old_before["confirmed_items"]}
    assert "machine_busy" in saved_old_before_codes and "focus_machine" not in saved_old_before_codes, saved_old_before
    assert any(g["code"] == "missing_release" for g in saved_old_before["data_gaps"]), saved_old_before
    saved_old_after = _assert_public_diagnosis(
        saved_old_row["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_saved"
    )
    assert any(item["code"] == "focus_machine" and "老专用机" in item["detail"] for item in saved_old_after["confirmed_items"]), saved_old_after

    # R2-M2：候选来源试调中 B_REBUILD 排在 M_REBUILD（未采用入 Schedule），建稿后删除并同码重建新 M_REBUILD（新永久 ref），
    # 再给新 M_REBUILD 加停机 -> 重读草稿时 before 侧引用旧 M_REBUILD 永久 ref，绝不把新同名设备的停机串线安在旧设备头上！
    case.conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES ('M_TMP_RB','旧同码机','active')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M_TMP_RB','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M_TMP_RB')")
    case.batch("B_RB_M", quantity=1, due_date="2026-09-08")
    op_rb_m = case.operation("B_RB_M", op_code="RBM-1", machine_id="M_TMP_RB", operator_id="O1", unit_us=2 * HOUR_US)
    case.conn.commit()
    _, rb_cand_refs = compute(
        case,
        case.settings("B_RB_M", start_date="2026-09-09", end_date="2026-09-12"),
        key="diag-e2e-r2-rb-cand-run-01",
    )
    rb_draft = create(case, {"base": {"candidate_ref": rb_cand_refs[0]}}, key="diag-e2e-r2-rb-draft-01")
    old_m_ref = case.ref("machine", "M_TMP_RB")
    case.conn.execute("UPDATE BatchOperations SET machine_id=NULL WHERE id=?", (op_rb_m,))
    case.conn.execute("DELETE FROM OperatorMachine WHERE machine_id='M_TMP_RB'")
    case.conn.execute("DELETE FROM MachineOpTypes WHERE machine_id='M_TMP_RB'")
    case.conn.execute("DELETE FROM Machines WHERE machine_id='M_TMP_RB'")
    case.conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES ('M_TMP_RB','新同码机','active')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M_TMP_RB','T1')")
    case.conn.commit()
    assert case.ref("machine", "M_TMP_RB") != old_m_ref
    downtime(case, "M_TMP_RB", datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 16, 0))
    case.conn.commit()

    reloaded_rb = read_draft(case.conn, rb_draft["draft_ref"])
    rebuilt_before = _assert_public_diagnosis(
        next(row for row in reloaded_rb["impacts"] if row["batch_id"] == "B_RB_M")["before"]["delay_diagnosis"],
        expected_kind="planned_overdue",
        expected_basis="trial_live",
    )
    assert "machine_downtime" not in {item["code"] for item in rebuilt_before["confirmed_items"]}, rebuilt_before
    assert any(clue["code"] == "resource_missing" for clue in rebuilt_before["possible_clues"]), rebuilt_before


def test_r2_report_overdue_live_actual_due_changed_subminute_and_out_of_order_reports(candidate_case):
    """R2-M7① + R2-M7② + R2-m1：发布后现场报工完工说“按现场报工确认整批完工”、多报工乱序取最晚 actual_end 的
    report_ref、交期变更亚分钟超期 duration_hours > 0。"""
    from tests.workbench.compute_business_support import report as report_exec

    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-08' WHERE batch_id='B1'")
    case.conn.commit()
    _, v1_refs = compute(case, case.settings("B1", start_date="2026-09-09"), key="diag-e2e-r2-rep-run-v1")
    adopter = adoption_service(case.conn)
    p1 = adopter.preview(v1_refs[0])
    assert p1["validation"]["can_adopt"], p1
    adopter.adopt(v1_refs[0], p1["write_context"]["write_token"], "diag-e2e-r2-rep-adopt-v1", INTENT)

    # 发布时 B1 为 planned；发布后先录较晚完工段（12:00-14:00），再补录较早段（08:00-10:00）凑齐整批 2 件！
    report_exec(
        case,
        case.op_id,
        at=datetime(2026, 9, 9, 14, 5),
        start="2026-09-09T12:00:00",
        end="2026-09-09T14:00:00",
        quantity=1,
        hours=2.0,
    )
    report_exec(
        case,
        case.op_id,
        at=datetime(2026, 9, 9, 14, 10),
        start="2026-09-09T08:00:00",
        end="2026-09-09T10:00:00",
        quantity=1,
        hours=2.0,
    )
    rep_rows = case.conn.execute(
        "SELECT report_ref, actual_end FROM WorkbenchProductionReports WHERE operation_ref=? ORDER BY rowid",
        (case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(case.op_id),)).fetchone()[0],),
    ).fetchall()
    assert len(rep_rows) == 2
    late_report_ref, early_report_ref = rep_rows[0][0], rep_rows[1][0]
    assert rep_rows[0][1] > rep_rows[1][1] and late_report_ref != early_report_ref

    # 1. R2-M7①：报表超期清单中发布后现场报工完工（仍在当前正式版，但发布时为 planned）->
    # 必须说“按现场报工确认整批完工”，绝不谎称“已报完工固定”或“已结案退出”。
    report_client = _make_report_client(case.conn, now=datetime(2026, 9, 10, 12, 0))
    resp = report_client.get("/api/workbench/v1/reports/overdue")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    b1_row = next(r for r in resp.get_json()["data"]["rows"] if r["batch_label"] == "B1")
    assert b1_row["bucket_label"] == "实际超期"
    live_act_diag = _assert_public_diagnosis(
        b1_row["delay_diagnosis"], expected_kind="actual_overdue", expected_basis="report_live"
    )
    assert "按现场报工确认整批完工" in live_act_diag["explanation"]
    assert "已报完工固定" not in live_act_diag["explanation"]
    assert "已结案退出" not in live_act_diag["explanation"]

    # 2. R2-M7②：多报工乱序（较晚创建的报工 actual_end 更早）-> 候选/排产诊断中的报工编号必须是 actual_end 最晚的 late_report_ref！
    _, v2_refs = compute(case, case.settings("B1", start_date="2026-09-09"), key="diag-e2e-r2-rep-run-v2")
    cand_reader = WorkbenchRunCandidateQueryService(case.conn)
    with cand_reader.store.snapshot():
        src2, dto2 = cand_reader.load_workspace_source(v2_refs[0])
    base2, _ = build_candidate_workspace_base(src2, candidate_dto=dto2)
    ws2 = project_candidate_workspace_from_base(base2, RunCandidateReadScope(v2_refs[0]))
    b1_cand = next(r for r in ws2["delivery_risks"]["items"] if r["batch_id"] == "B1")
    cand_act_diag = _assert_public_diagnosis(
        b1_cand["delay_diagnosis"], expected_kind="actual_overdue", expected_basis="run_admission"
    )
    cand_refs_list = cand_act_diag["confirmed_items"][0]["references"]
    assert {"label": "报工编号", "value": late_report_ref} in cand_refs_list, cand_refs_list
    assert {"label": "报工编号", "value": early_report_ref} not in cand_refs_list, cand_refs_list

    # 3. R2-m1：交期变更亚分钟超期（30s）走微秒构造器，duration_hours > 0 且 duration_text == "不到一分钟"，绝不退化成 0.0。
    due_changed_stored = build_due_changed_planned_overdue_diagnosis(
        delay_us=30_000_000,
        finish_time="2026-09-10 00:00:30",
        due_date="2026-09-09",
        batch_ref="e" * 48,
    )
    item = due_changed_stored["confirmed_items"][0]
    assert item["duration_hours"] > 0 and item["duration_text"] == "不到一分钟"
    assert "不到一分钟" in due_changed_stored["summary"] and "0.0 小时" not in due_changed_stored["summary"]


def test_r3_m1_n1_causal_suggestion_dual_proof_intervals_and_exact_gap_reconciliation():
    """R3-M1 + R3-N1：
    1) 齐套前已结束停机不签发 focus_downtime，且首查建议优先核对齐套日期与物料到料计划；
    2) 双停机障碍两条 insufficient_before_barrier 带各自时间区间且完全核销 4h gap（不报 unexplained_gap）；
    3) 5h 零证据间隔中仅 4h 已证工时充足时，精确保留剩余 1h unexplained_gap 不被一刀切吞掉。"""
    day = "2026-09-09"
    next_day = "2026-09-10"
    anchor_us = datetime_to_us(datetime(2026, 9, 9, 8, 0))
    periods = '[{"start":"08:00","end":"16:00","day_offset":0}]'
    cal_rows = CalendarRows(
        defaults=(),
        global_days=(
            {"date": day, "day_type": "workday", "efficiency_bp": 10000, "allow_normal": "yes", "allow_urgent": "yes", "periods_json": periods},
            {"date": next_day, "day_type": "workday", "efficiency_bp": 10000, "allow_normal": "yes", "allow_urgent": "yes", "periods_json": periods},
        ),
        personal_days=(),
        operator_shifts={},
        shift_profiles={},
        shift_patterns=(),
        machines={
            "M1": {"machine_id": "M1", "name": "一号车床", "status": "active"},
            "M2": {"machine_id": "M2", "name": "二号车床", "status": "active"},
            "M3": {"machine_id": "M3", "name": "三号车床", "status": "active"},
        },
        operators={
            "O1": {"operator_id": "O1", "name": "张师傅", "status": "active", "max_concurrent_machines": 1},
        },
        downtimes=(
            # M1：在 09-09 09:00-14:00 停机（早于 09-10 齐套放行时刻）
            {
                "machine_id": "M1",
                "status": "active",
                "start_us": datetime_to_us(datetime(2026, 9, 9, 9, 0)),
                "end_us": datetime_to_us(datetime(2026, 9, 9, 14, 0)),
                "reason_code": "maintenance",
            },
            # M2：双停机障碍（10:00-11:00 与 13:00-16:00），留下 08:00-10:00（2h）和 11:00-13:00（2h）两段 < 3h 可用窗
            {
                "machine_id": "M2",
                "status": "active",
                "start_us": datetime_to_us(datetime(2026, 9, 9, 10, 0)),
                "end_us": datetime_to_us(datetime(2026, 9, 9, 11, 0)),
                "reason_code": "maintenance",
            },
            {
                "machine_id": "M2",
                "status": "active",
                "start_us": datetime_to_us(datetime(2026, 9, 9, 13, 0)),
                "end_us": datetime_to_us(datetime(2026, 9, 9, 16, 0)),
                "reason_code": "maintenance",
            },
        ),
    )
    encoder = CalendarContextEncoder(cal_rows, PeriodFactsCache())
    delivery_req = DeliveryRequest()
    diag_req = DelayDiagnosisRequest()
    m1_ref, m2_ref, m3_ref = "1" * 48, "2" * 48, "3" * 48
    o1_ref = "4" * 48
    nav_ctx = {"plan_ref": "c" * 48, "batch_ref": "d" * 48}

    # 场景 1：齐套门控 09-10 00:00，M1 在 09-09 09:00-14:00 停机（全在齐套前结束）
    b1_ref, op1_ref = "a" * 47 + "1", "b" * 47 + "1"
    s1 = datetime_to_us(datetime(2026, 9, 10, 8, 0))
    e1 = datetime_to_us(datetime(2026, 9, 10, 10, 0))
    idx1 = delivery_req.batch(
        DeliveryBatch(
            {"batch_id": "B_PRE_GATE_DT", "part_no": "P1", "part_name": "轴", "quantity": 1, "priority": "normal", "due_date": "2026-09-09"},
            parse_stored_due_date("2026-09-09"), b1_ref, frozenset((op1_ref,)), (DeliveryTask(op1_ref, e1),), False, (),
        ),
        deferred_operation_refs=frozenset(),
    )
    src1 = diag_req.add_source(anchor_us, (DelaySourceMember(op1_ref, s1, e1, "M1", "O1", False, label="第1序 车削"),))
    diag_req.add_target(
        dlv_batch_idx=idx1, source_idx=src1, batch_ref=b1_ref, basis="run_admission",
        nodes=(
            DelayNodeSpec(
                operation_ref=op1_ref, label="第1序 车削", start_us=s1, end_us=e1,
                machine_key="M1", operator_key="O1", role=DELAY_ROLE_PLANNED, urgent=False,
                gates=((DELAY_GATE_READY, datetime_to_us(datetime(2026, 9, 10, 0, 0))),),
                work_us=2 * HOUR_US,
                segments=(DelayNodeSegmentSpec(s1, e1, "M1", "O1", False, resources=DelaySegmentResources(m1_ref, "一号车床", o1_ref, "张师傅")),),
                machine_ref=m1_ref, machine_label="一号车床", operator_ref=o1_ref, operator_label="张师傅", task_ref="9" * 47 + "1",
            ),
        ),
    )

    # 场景 2：双停机障碍（M2 10-11 与 13-16 停机），work_us=3h，09-10 08:00-11:00 加工
    b2_ref, op2_ref = "a" * 47 + "2", "b" * 47 + "2"
    s2 = datetime_to_us(datetime(2026, 9, 10, 8, 0))
    e2 = datetime_to_us(datetime(2026, 9, 10, 11, 0))
    idx2 = delivery_req.batch(
        DeliveryBatch(
            {"batch_id": "B_DUAL_DT", "part_no": "P1", "part_name": "轴", "quantity": 1, "priority": "normal", "due_date": "2026-09-09"},
            parse_stored_due_date("2026-09-09"), b2_ref, frozenset((op2_ref,)), (DeliveryTask(op2_ref, e2),), False, (),
        ),
        deferred_operation_refs=frozenset(),
    )
    src2 = diag_req.add_source(anchor_us, (DelaySourceMember(op2_ref, s2, e2, "M2", "O1", False, label="第1序 铣削"),))
    diag_req.add_target(
        dlv_batch_idx=idx2, source_idx=src2, batch_ref=b2_ref, basis="run_admission",
        nodes=(
            DelayNodeSpec(
                operation_ref=op2_ref, label="第1序 铣削", start_us=s2, end_us=e2,
                machine_key="M2", operator_key="O1", role=DELAY_ROLE_PLANNED, urgent=False,
                work_us=3 * HOUR_US,
                segments=(DelayNodeSegmentSpec(s2, e2, "M2", "O1", False, resources=DelaySegmentResources(m2_ref, "二号车床", o1_ref, "张师傅")),),
                machine_ref=m2_ref, machine_label="二号车床", operator_ref=o1_ref, operator_label="张师傅", task_ref="9" * 47 + "2",
            ),
        ),
    )

    # 场景 3：5h 零证据间隔（Op1 09-09 12:00-13:00 含 4h 已证充足间隔 08:00-12:00；Op2 外协 14:00-16:00 前留 1h 无证间隔 13:00-14:00）
    b3_ref, op3a_ref, op3b_ref = "a" * 47 + "3", "b" * 47 + "3", "b" * 47 + "4"
    s3a = datetime_to_us(datetime(2026, 9, 9, 12, 0))
    e3a = datetime_to_us(datetime(2026, 9, 9, 13, 0))
    s3b = datetime_to_us(datetime(2026, 9, 9, 14, 0))
    e3b = datetime_to_us(datetime(2026, 9, 9, 16, 0))
    idx3 = delivery_req.batch(
        DeliveryBatch(
            {"batch_id": "B_PARTIAL_GAP", "part_no": "P1", "part_name": "轴", "quantity": 1, "priority": "normal", "due_date": "2026-09-08"},
            parse_stored_due_date("2026-09-08"), b3_ref, frozenset((op3a_ref, op3b_ref)),
            (DeliveryTask(op3a_ref, e3a), DeliveryTask(op3b_ref, e3b)), False, (),
        ),
        deferred_operation_refs=frozenset(),
    )
    src3 = diag_req.add_source(anchor_us, (DelaySourceMember(op3a_ref, s3a, e3a, "M3", "O1", False, label="第1序 车削"),))
    diag_req.add_target(
        dlv_batch_idx=idx3, source_idx=src3, batch_ref=b3_ref, basis="run_admission",
        nodes=(
            DelayNodeSpec(
                operation_ref=op3a_ref, label="第1序 车削", start_us=s3a, end_us=e3a,
                machine_key="M3", operator_key="O1", role=DELAY_ROLE_PLANNED, urgent=False,
                work_us=HOUR_US,
                segments=(DelayNodeSegmentSpec(s3a, e3a, "M3", "O1", False, resources=DelaySegmentResources(m3_ref, "三号车床", o1_ref, "张师傅")),),
                machine_ref=m3_ref, machine_label="三号车床", operator_ref=o1_ref, operator_label="张师傅", task_ref="9" * 47 + "3",
            ),
            DelayNodeSpec(
                operation_ref=op3b_ref, label="第2序 热处理", start_us=s3b, end_us=e3b,
                machine_key=None, operator_key=None, role=DELAY_ROLE_EXTERNAL, urgent=False,
                predecessor_op_refs=(op3a_ref,), source="external", task_ref="9" * 47 + "4",
            ),
        ),
    )

    _dlv_proj, diag_proj = run_delivery_and_diagnosis_frame(delivery_req, diag_req, calendar_encoder=encoder)

    # 校验 1：齐套前停机不签停机焦点且首查建议先核对齐套日期与物料到料计划
    d1 = _assert_public_diagnosis(diag_proj.public(idx1, carrier="official_plan", nav_context=nav_ctx), expected_kind="planned_overdue")
    assert "focus_downtime" not in {item["code"] for item in d1["confirmed_items"]}, d1
    assert any(item["code"] == "focus_gate_ready" for item in d1["confirmed_items"]), d1
    assert d1["suggestion"] == "建议先到批次管理核对齐套日期与物料到料计划。", d1

    # 校验 2：双停机障碍 2 条工时不足证明带各自区间，且 4h gap 全部核销不报 unexplained_gap
    d2 = _assert_public_diagnosis(diag_proj.public(idx2, carrier="official_plan", nav_context=nav_ctx), expected_kind="planned_overdue")
    insuff_items = [item for item in d2["confirmed_items"] if item["code"] == "insufficient_before_barrier"]
    assert len(insuff_items) == 2, insuff_items
    assert insuff_items[0]["detail"] != insuff_items[1]["detail"], insuff_items
    assert "2026-09-09 08:00:00 至 2026-09-09 10:00:00" in insuff_items[0]["detail"]
    assert "2026-09-09 11:00:00 至 2026-09-09 13:00:00" in insuff_items[1]["detail"]
    assert "unexplained_gap" not in {clue["code"] for clue in d2["possible_clues"]}, d2

    # 校验 3：5h 间隔中 4h 充足证明带区间，剩余 1h 精确落入 unexplained_gap
    d3 = _assert_public_diagnosis(diag_proj.public(idx3, carrier="official_plan", nav_context=nav_ctx), expected_kind="planned_overdue")
    suff_items = [clue for clue in d3["possible_clues"] if clue["code"] == "sufficient_capacity"]
    assert len(suff_items) == 1 and "2026-09-09 08:00:00 至 2026-09-09 12:00:00" in suff_items[0]["detail"], suff_items
    unexp_items = [clue for clue in d3["possible_clues"] if clue["code"] == "unexplained_gap"]
    assert len(unexp_items) == 1 and unexp_items[0]["duration_hours"] == 1.0, unexp_items


def test_r3_zero_work_via_register_run_candidate_delay_and_m5_segment_index_nav(candidate_case):
    """R3-N7(零工时走真实 register_run_candidate_delay) + R3-M5(多段同机/同人资源焦点带 selected_segment_index=1，单段不带)。"""
    from core.services.workbench.facts.archived_calendar import ArchivedCalendar, captured_calendar_tables
    from core.services.workbench.facts.candidate_delivery import captured_actual_operation_refs, closed_out_delivery
    from core.services.workbench.facts.candidate_read_source import load_saved_run_archive
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.facts.decision_delivery import admit_decision_delivery
    from tests.workbench.compute_business_support import downtime, pause
    from tests.workbench.compute_business_support import report as report_exec

    case = candidate_case
    # 1. M5[Py]：B_SEG 暂停余段（09-09 08:00-09:00 实绩段 index=0 在 M1/O1；余段 index=1 也在 M1/O1，因 09-09 10:00-16:00 M1 停机落到 09-10 08:00-10:00）；
    #    B_SINGLE 普通单段计划工序（occupied_segments == []）-> 甘特导航绝不带 selected_segment_index！
    case.conn.execute("UPDATE Batches SET quantity=3, due_date='2026-09-08' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=? WHERE id=?", (HOUR_US, case.op_id))
    case.batch("B_SINGLE", quantity=1, due_date="2026-09-08")
    case.operation("B_SINGLE", op_code="SG-1", machine_id="M1", operator_id="O1", unit_us=2 * HOUR_US)
    case.conn.commit()

    _, refs_v1 = compute(case, case.settings("B1", "B_SINGLE", start_date="2026-09-09", end_date="2026-09-12"), key="diag-e2e-r3-m5-run-v1")
    adopter = adoption_service(case.conn)
    p1 = adopter.preview(refs_v1[0])
    assert p1["validation"]["can_adopt"], p1
    adopter.adopt(refs_v1[0], p1["write_context"]["write_token"], "diag-e2e-r3-m5-adopt-v1", INTENT)

    # 给 B1 报工 1 件并暂停，并加 M1 10:00-16:00 停机，使 B1 成为 2 段（0=actual, 1=planned）同设备/同人员工序。
    report_exec(
        case, case.op_id, at=datetime(2026, 9, 9, 9, 5),
        start="2026-09-09T08:00:00", end="2026-09-09T09:00:00", quantity=1, hours=1.0,
    )
    pause(case, case.op_id, at=datetime(2026, 9, 9, 9, 10), key="diag-e2e-r3-m5-pause-01")
    downtime(case, "M1", datetime(2026, 9, 9, 10, 0), datetime(2026, 9, 9, 16, 0))
    case.conn.commit()

    run_v2, refs_v2 = compute(
        case, case.settings("B1", "B_SINGLE", start_date="2026-09-09", end_date="2026-09-12"), key="diag-e2e-r3-m5-run-v2"
    )
    cand_v2 = refs_v2[0]
    b1_ref, b_single_ref = case.ref("batch", "B1"), case.ref("batch", "B_SINGLE")

    # 候选工作区：B1 甘特焦点带 selected_segment_index == 1；B_SINGLE 单段计划不带 selected_segment_index！
    cand_reader = WorkbenchRunCandidateQueryService(case.conn)
    with cand_reader.store.snapshot():
        src_v2, dto_v2 = cand_reader.load_workspace_source(cand_v2)
    base_v2, _ = build_candidate_workspace_base(src_v2, candidate_dto=dto_v2)
    ws_v2 = project_candidate_workspace_from_base(base_v2, RunCandidateReadScope(cand_v2))
    ws_by_ref = {r["batch_ref"]: r for r in ws_v2["delivery_risks"]["items"]}
    b1_cand_diag = _assert_public_diagnosis(ws_by_ref[b1_ref]["delay_diagnosis"], expected_kind="planned_overdue")
    b1_cand_gantt = [t for t in b1_cand_diag["check_targets"] if t["view"] == "gantt"]
    assert b1_cand_gantt and any(t["context"].get("selected_segment_index") == 1 for t in b1_cand_gantt), b1_cand_gantt

    single_cand_diag = _assert_public_diagnosis(ws_by_ref[b_single_ref]["delay_diagnosis"], expected_kind="planned_overdue")
    single_cand_gantt = [t for t in single_cand_diag["check_targets"] if t["view"] == "gantt"]
    assert single_cand_gantt and all("selected_segment_index" not in t["context"] for t in single_cand_gantt), single_cand_gantt

    # 采用为正式计划 v2：正式计划多段暂停 B1 的两个 Integrity 焦点精确产出第 1 段(0)与第 2 段(1)两个定位按钮；单段正对照不带 selected_segment_index！
    p2 = adopter.preview(cand_v2)
    assert p2["validation"]["can_adopt"], p2
    adopted_v2 = adopter.adopt(cand_v2, p2["write_context"]["write_token"], "diag-e2e-r3-m5-adopt-v2", INTENT)
    plan_v2_ref = adopted_v2["data"]["official_plan"]["plan_ref"]
    plan_reader = WorkbenchPlanQueryService(case.conn)
    with plan_reader.read_snapshot() as ctx:
        loaded_v2 = plan_reader.workspace(ctx, PlanReadScope(plan_v2_ref))
    proj_v2 = loaded_v2.project()
    plan_by_ref = {r["batch_ref"]: r for r in proj_v2["projections"]["delivery_risks"]["items"]}
    b1_plan_diag = _assert_public_diagnosis(plan_by_ref[b1_ref]["delay_diagnosis"], expected_kind="planned_overdue")
    b1_plan_gantt = [t for t in b1_plan_diag["check_targets"] if t["view"] == "gantt"]
    assert [(t["context"].get("selected_segment_index"), t["label"]) for t in b1_plan_gantt] == [
        (1, "在计划甘特定位工序（第1序 Turning，第2段）"),
        (0, "在计划甘特定位工序（第1序 Turning，第1段）"),
    ], b1_plan_gantt
    assert len({t["label"] for t in b1_plan_diag["check_targets"]}) == len(b1_plan_diag["check_targets"]), b1_plan_diag["check_targets"]

    single_plan_diag = _assert_public_diagnosis(plan_by_ref[b_single_ref]["delay_diagnosis"], expected_kind="planned_overdue")
    single_plan_gantt = [t for t in single_plan_diag["check_targets"] if t["view"] == "gantt"]
    assert single_plan_gantt and all("selected_segment_index" not in t["context"] for t in single_plan_gantt), single_plan_gantt

    # 2. N7 零工时测试：真实经 register_run_candidate_delay（传入 required_standard_us: 0），
    #    断言零 missing_effort、有停机客观账（machine_downtime），且绝无伪停机阻断焦点（focus_downtime）！
    case.batch("B_ZERO_REG", quantity=1, due_date="2026-09-08")
    case.operation("B_ZERO_REG", op_code="ZR-1", machine_id="M1", operator_id="O1", setup_us=0, unit_us=0)
    case.conn.commit()
    run_zr, refs_zr = compute(case, case.settings("B_ZERO_REG", start_date="2026-09-09", end_date="2026-09-12"), key="diag-e2e-r3-zr-run-01")
    store = CandidateStore(case.conn)
    with store.snapshot():
        saved_run = load_saved_run_archive(store, run_zr)
    facts = saved_run.facts
    settings = saved_run.capture["input"].settings
    b_zr_ref = case.ref("batch", "B_ZERO_REG")
    b_zr_id = facts.batch_id(b_zr_ref)
    op_zr_ref = next(iter(facts.operation_refs_by_batch[b_zr_id]))
    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")
    pt_time = datetime(2026, 9, 10, 8, 0)
    row_ref = "d" * 48
    point_task = {
        "row_ref": row_ref,
        "operation_ref": op_zr_ref,
        "batch_ref": b_zr_ref,
        "sequence": 1,
        "process_label": "终检",
        "piece_id": None,
        "source": "internal",
        "retention_reason": "normal",
        "machine": {"ref": m1_ref, "label": "M1"},
        "operator": {"ref": o1_ref, "label": "O1"},
        "occupied_segments": [],
    }
    dlv_req = DeliveryRequest()
    diag_req = DelayDiagnosisRequest()
    actual_refs = captured_actual_operation_refs(facts)
    closed_out = closed_out_delivery(facts, frozenset())
    indices = admit_decision_delivery(
        dlv_req, facts, [point_task], [b_zr_ref],
        deferred_refs=frozenset(), incomplete_batch_ids=frozenset(),
        intervals={row_ref: (pt_time, pt_time)}, closed_out=closed_out, actual_refs=actual_refs,
    )
    register_run_candidate_delay(
        diag_req,
        facts=facts,
        settings=settings,
        anchor_us=datetime_to_us(datetime(2026, 9, 9, 8, 0)),
        tasks=[point_task],
        intervals={row_ref: (pt_time, pt_time)},
        segments_by_row={row_ref: ()},
        batch_indices={b_zr_ref: indices[0]},
        disposition=saved_run.disposition,
        deferred_refs=frozenset(),
        actual_refs=actual_refs,
        closed_out_refs=frozenset(),
        closed_out_actuals_by_batch={},
        occupied_by_op={},
        efforts_by_op={op_zr_ref: {"required_standard_us": 0}},
        relations_cache=run_process_relations(facts),
        key_by_ref=facts.archived_capture.entity_keys_by_ref,
        defer_reason_by_op_id=material_deferred_reasons(saved_run.disposition.values(), settings),
    )
    archived_cal = ArchivedCalendar(captured_calendar_tables(facts.archived_capture), source_ref=run_zr)
    _dlv_zr, diag_zr = run_delivery_and_diagnosis_frame(dlv_req, diag_req, calendar_encoder=archived_cal.calendar_encoder())
    zr_public = _assert_public_diagnosis(
        diag_zr.public(indices[0], carrier="candidate", nav_context={"run_ref": run_zr, "candidate_ref": refs_zr[0], "batch_ref": b_zr_ref}),
        expected_kind="planned_overdue",
        expected_basis="run_admission",
    )
    assert "missing_effort" not in {g["code"] for g in zr_public["data_gaps"]}, zr_public
    assert any(item["code"] == "machine_downtime" for item in zr_public["confirmed_items"]), zr_public
    assert "focus_downtime" not in {item["code"] for item in zr_public["confirmed_items"]}, zr_public
    assert "停机" not in zr_public["suggestion"], zr_public
    assert zr_public["suggestion"] == "建议先在甘特图定位最晚完工工序，按先后顺序逐段核对。", zr_public


def test_r3_m2_m3_n2_trial_material_in_window_original_batch_priority_ready_and_replaced_op_missing(trial_case):
    """R3-M2(明日到料判 material_scheduled_in_window，未复核判 material_readiness_unconfirmed) +
    R3-M3(急件改普通后急件班仍判 planned_working、齐套日跟 original['batch']) +
    R3-N2(3 道工序替换第 2 道后试调缺序明细精确点名第 2 道)。"""
    from tests.workbench.trial_support import read_draft

    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.conn.execute("INSERT OR IGNORE INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    # 09-09 为急件专班（allow_normal='no', allow_urgent='yes'）
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkCalendar(date, day_type, efficiency_bp, allow_normal, allow_urgent, periods_json) "
        "VALUES ('2026-09-09', 'holiday', 10000, 'no', 'yes', '[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')"
    )
    case.conn.commit()

    def _add_mat_req(batch_id: str, op_id: int, qty: int, arrivals) -> None:
        with TransactionManager(case.conn).transaction():
            op_ref_val = case.conn.execute(
                "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_id),)
            ).fetchone()[0]
            b_ref = case.ref("batch", batch_id)
            scope = BatchFactScope(
                BatchFacts(case.conn, material_day="2026-09-09"), command=True, mode="single_instance", target_ref=b_ref
            )
            WorkbenchBatchMaterialService(case.conn).apply_normalized(
                scope,
                b_ref,
                normalize_material_changes({
                    "removed_keys": [],
                    "rows": [{
                        "row_key": None,
                        "material_ref": case.ref("material", "STEEL"),
                        "required_quantity": qty,
                        "available_quantity": 0,
                        "operation_ref": op_ref_val,
                        "arrivals": [{"arrival_date": day, "quantity": amount} for day, amount in arrivals],
                    }],
                }),
            )

    # 1. M2：B_TOMORROW 排产时缺料暂缓；核对日为 2026-09-10（trial_support.NOW），补录明日 2026-09-11 到料（窗止 09-12）
    case.batch("B_TOMORROW", due_date="2026-09-08")
    op_tmr = case.operation("B_TOMORROW", op_code="TM-1", unit_us=HOUR_US)
    case.conn.commit()
    _add_mat_req("B_TOMORROW", op_tmr, 1, [])

    # 2. M3：B_URG_M3 原为急件（priority='urgent'，ready_date='2026-09-09'），B_RDY_M3 原齐套日 2026-09-10
    case.batch("B_URG_M3", quantity=1, priority="urgent", due_date="2026-09-08", ready_date="2026-09-09")
    case.operation("B_URG_M3", op_code="UM-1", unit_us=2 * HOUR_US)
    case.batch("B_RDY_M3", quantity=1, priority="normal", due_date="2026-09-08", ready_date="2026-09-10")
    case.operation("B_RDY_M3", op_code="RM-1", unit_us=HOUR_US)

    # 3. N2：B_THREE 含 3 道工序，稍后替换第 2 道工序身份
    case.batch("B_THREE", quantity=1, due_date="2026-09-08")
    case.operation("B_THREE", seq=1, op_code="TH-1", op_type_name="粗车", unit_us=HOUR_US)
    op_th2 = case.operation("B_THREE", seq=2, op_code="TH-2", op_type_name="半精车", unit_us=HOUR_US)
    case.operation("B_THREE", seq=3, op_code="TH-3", op_type_name="精车", unit_us=HOUR_US)
    case.conn.commit()
    op_th2_orig_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_th2),)
    ).fetchone()[0]

    _, cand_refs = compute(
        case,
        case.settings("B_TOMORROW", "B_URG_M3", "B_RDY_M3", "B_THREE", start_date="2026-09-09", end_date="2026-09-12", material_strategy="stage"),
        key="diag-e2e-r3-m23-n2-run-01",
    )
    # 建稿前把现库 B_URG_M3 改普通、把现库 B_RDY_M3 齐套日改 2026-09-11（使 delivery_batches 与 original['batch'] 产生分歧）
    batch_command(case, "B_URG_M3", priority="normal")
    batch_command(case, "B_RDY_M3", ready_date="2026-09-11")

    draft = create(case, {"base": {"candidate_ref": cand_refs[0]}}, key="diag-e2e-r3-m23-n2-draft-01")

    # 给 B_TOMORROW 补录明日 2026-09-11 到料（核对日 NOW=2026-09-10，窗止 2026-09-12）
    case.conn.execute("DELETE FROM BatchMaterialArrivals")
    case.conn.execute("DELETE FROM BatchMaterials WHERE batch_id='B_TOMORROW'")
    case.conn.commit()
    _add_mat_req("B_TOMORROW", op_tmr, 1, [("2026-09-11", 1)])
    # 给 B_THREE 的第 2 道工序换新永久身份（删旧建新 -> IDENTITY_CHANGED）
    case.conn.execute("DELETE FROM BatchOperations WHERE id=?", (op_th2,))
    case.operation("B_THREE", seq=2, op_code="TH-2-NEW", op_type_name="半精车", unit_us=HOUR_US)
    case.conn.commit()

    reloaded = read_draft(case.conn, draft["draft_ref"])
    by_id = {row["batch_id"]: row for row in reloaded["impacts"]}

    # M2 校验：明日 2026-09-11 到料 -> material_scheduled_in_window，绝不误报“现场物料现已到齐”！
    tmr_diag = _assert_public_diagnosis(by_id["B_TOMORROW"]["after"]["delay_diagnosis"], expected_kind="incomplete", expected_basis="trial_live")
    assert any(
        item["code"] == "material_scheduled_in_window" and "2026-09-11" in item["detail"]
        for item in tmr_diag["confirmed_items"]
    ), tmr_diag
    assert "物料预计在排产范围内到齐" in tmr_diag["summary"]
    assert "现场物料现已到齐" not in tmr_diag["summary"] and "现场物料现已到齐" not in tmr_diag["explanation"]

    # M2 补充：撤回物料复核资料使批次处于未复核待确认态 -> material_readiness_unconfirmed
    case.conn.execute("DELETE FROM BatchMaterialArrivals")
    case.conn.execute("DELETE FROM BatchMaterials WHERE batch_id='B_TOMORROW'")
    case.conn.execute("UPDATE Batches SET ready_status='no' WHERE batch_id='B_TOMORROW'")
    case.conn.commit()
    reloaded_unconf = read_draft(case.conn, draft["draft_ref"])
    tmr_unconf_diag = _assert_public_diagnosis(
        next(row for row in reloaded_unconf["impacts"] if row["batch_id"] == "B_TOMORROW")["after"]["delay_diagnosis"],
        expected_kind="incomplete",
        expected_basis="trial_live",
    )
    assert any(item["code"] == "material_readiness_unconfirmed" for item in tmr_unconf_diag["confirmed_items"]), tmr_unconf_diag
    assert "待确认" in tmr_unconf_diag["summary"]

    # M3 校验：先在 before 侧验证急件改普通后 09-09 急件班仍按 original['batch']['priority'] 判 planned_working；
    # 再把现库恢复成与原批头一致（origin.delivery_batches 仍冻结建稿时的 normal / 2026-09-11！），
    # 验证 after 侧同样按 original['batch']['priority'] 与 evaluation.batch_ready_dates 判定，绝不串用 delivery_batches！
    urg_before = _assert_public_diagnosis(by_id["B_URG_M3"]["before"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live")
    assert any(item["phase"] == "planned_working" for item in urg_before["ledger_items"]), urg_before
    assert "planned_non_working" not in {item["phase"] for item in urg_before["ledger_items"]}, urg_before

    batch_command(case, "B_URG_M3", priority="urgent")
    batch_command(case, "B_RDY_M3", ready_date="2026-09-10")
    reloaded_m3 = read_draft(case.conn, draft["draft_ref"])
    m3_by_id = {row["batch_id"]: row for row in reloaded_m3["impacts"]}
    urg_after = _assert_public_diagnosis(m3_by_id["B_URG_M3"]["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live")
    assert any(item["phase"] == "planned_working" for item in urg_after["ledger_items"]), urg_after
    assert "planned_non_working" not in {item["phase"] for item in urg_after["ledger_items"]}, urg_after
    rdy_after = _assert_public_diagnosis(m3_by_id["B_RDY_M3"]["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live")
    rdy_focus = next((item for item in rdy_after["confirmed_items"] if item["code"] == "focus_gate_ready"), None)
    assert rdy_focus is not None and "2026-09-10" in rdy_focus["detail"] and "2026-09-11" not in rdy_focus["detail"], rdy_after

    # N2 校验：B_THREE 替换第 2 道后，after 缺序明细精确点名“第2序”并携带原永久 operation_ref
    three_after = _assert_public_diagnosis(by_id["B_THREE"]["after"]["delay_diagnosis"], expected_kind="incomplete", expected_basis="trial_live")
    unsched_item = next(item for item in three_after["confirmed_items"] if item["code"] == "operations_unscheduled")
    assert "第2序" in unsched_item["detail"], unsched_item
    assert {"label": "工序编号", "value": op_th2_orig_ref} in unsched_item["references"], unsched_item


def test_r3_m4_exit_point_report_mixed_actual_overdue_and_last_operations(trial_case):
    """R3-M4.1(08-09 正段 + 10:00 点报工结案取 10:00 report_ref) +
    R3-M4.2(试调有行 08:00 + 无行结案 09:00 实绩超期焦点取 09:00 无行工序) +
    R3-M4.3(last_operations 局部过滤无 14:00 末道时诚实返 [])。"""
    from tests.workbench.compute_business_support import report as report_exec

    case = trial_case
    # 1. M4.1：B1 数量=2，先录 08:00-09:00 正时长报工 1 件，再录 10:00-10:00 点报工 1 件结案 -> 必须选 10:00 点报工的 report_ref！
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-08' WHERE batch_id='B1'")
    case.batch("B_KEEP", quantity=1, due_date="2026-09-25")
    case.operation("B_KEEP", op_code="KP-1", unit_us=HOUR_US)
    case.conn.commit()
    _, v1_refs = compute(case, case.settings("B1", "B_KEEP", start_date="2026-09-09", end_date="2026-09-12"), key="diag-e2e-r3-m4-run-v1")
    adopter = adoption_service(case.conn)
    p1 = adopter.preview(v1_refs[0])
    assert p1["validation"]["can_adopt"], p1
    adopter.adopt(v1_refs[0], p1["write_context"]["write_token"], "diag-e2e-r3-m4-adopt-v1", INTENT)

    report_exec(
        case, case.op_id, at=datetime(2026, 9, 9, 9, 5),
        start="2026-09-09T08:00:00", end="2026-09-09T09:00:00", quantity=1, hours=1.0,
    )
    report_exec(
        case, case.op_id, at=datetime(2026, 9, 9, 10, 5),
        start="2026-09-09T10:00:00", end="2026-09-09T10:00:00", quantity=1, hours=0.0,
    )
    b1_op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(case.op_id),)
    ).fetchone()[0]
    rep_rows = case.conn.execute(
        "SELECT report_ref, actual_end FROM WorkbenchProductionReports WHERE operation_ref=? ORDER BY rowid",
        (b1_op_ref,),
    ).fetchall()
    assert len(rep_rows) == 2
    pos_report_ref, point_report_ref = rep_rows[0][0], rep_rows[1][0]
    assert rep_rows[1][1] == "2026-09-09T10:00:00"

    _, v2_refs = compute(case, case.settings("B1", "B_KEEP", start_date="2026-09-10", end_date="2026-09-12"), key="diag-e2e-r3-m4-run-v2")
    cand_reader = WorkbenchRunCandidateQueryService(case.conn)
    with cand_reader.store.snapshot():
        src2, dto2 = cand_reader.load_workspace_source(v2_refs[0])
    base2, _ = build_candidate_workspace_base(src2, candidate_dto=dto2)
    ws2 = project_candidate_workspace_from_base(base2, RunCandidateReadScope(v2_refs[0]))
    b1_cand = next(r for r in ws2["delivery_risks"]["items"] if r["batch_id"] == "B1")
    b1_act_diag = _assert_public_diagnosis(b1_cand["delay_diagnosis"], expected_kind="actual_overdue", expected_basis="run_admission")
    refs_list = b1_act_diag["confirmed_items"][0]["references"]
    assert {"label": "报工编号", "value": point_report_ref} in refs_list, refs_list
    assert {"label": "报工编号", "value": pos_report_ref} not in refs_list, refs_list

    # 2. M4.2：混合实绩批次 B_MIX（v1 含 op1+op2；随后 op2 缺料在 v2 暂缓无行，现场经 v1/v2 分别报工 op1 08:00、op2 09:00 结案）->
    #    基于 v2 建稿试调，after 侧整批按 09:00 实际超期，焦点必须精准指向 09:00 的无行结案工序 op2（绝不误指 08:00 的 op1）！
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService

    case.conn.execute("INSERT OR IGNORE INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.batch("B_MIX", quantity=1, due_date="2026-09-08")
    op_mix1 = case.operation("B_MIX", seq=1, op_code="MX-1", op_type_name="粗车", unit_us=HOUR_US)
    op_mix2 = case.operation("B_MIX", seq=2, op_code="MX-2", op_type_name="精车", unit_us=HOUR_US)
    case.conn.commit()
    op_mix1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_mix1),)
    ).fetchone()[0]
    op_mix2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_mix2),)
    ).fetchone()[0]
    b_mix_ref = case.ref("batch", "B_MIX")

    # v2（正式版 2）：先将 B_MIX 两道都排入并采用，使 op_mix2 拥有可报工的历史任务句柄。
    _, mix_full_refs = compute(
        case,
        case.settings("B_MIX", start_date="2026-09-10", end_date="2026-09-12"),
        key="diag-e2e-r3-m42-mix-full-01",
    )
    pmix_full = adopter.preview(mix_full_refs[0])
    assert pmix_full["validation"]["can_adopt"], pmix_full
    adopted_full = adopter.adopt(mix_full_refs[0], pmix_full["write_context"]["write_token"], "diag-e2e-r3-m42-adopt-full", INTENT)
    full_ver = adopted_full["data"]["official_plan"]["version"]
    op_mix1_task_ref = case.task(full_ver, op_mix1)
    op_mix2_task_ref = case.task(full_ver, op_mix2)

    # 给 op_mix2 加缺料需求后生成候选（起日 09-10）：op_mix1 有排程行，op_mix2 待料无行！
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day="2026-09-10"), command=True, mode="single_instance", target_ref=b_mix_ref
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            b_mix_ref,
            normalize_material_changes({
                "removed_keys": [],
                "rows": [{
                    "row_key": None,
                    "material_ref": case.ref("material", "STEEL"),
                    "required_quantity": 1,
                    "available_quantity": 0,
                    "operation_ref": op_mix2_ref,
                    "arrivals": [],
                }],
            }),
        )
    _, mix_refs = compute(
        case,
        case.settings("B_MIX", start_date="2026-09-10", end_date="2026-09-12", material_strategy="stage"),
        key="diag-e2e-r3-m42-mix-run-01",
    )

    # 现场报工在 09-09（早于 09-10 排产起日 -> 整批结案）：op_mix1 07:00-08:00 完工，op_mix2 08:00-09:00 完工（op_mix2 无排程行但最晚完工 09:00）
    case.writer = WorkbenchProductionReportService(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 5), actor_provider=lambda: "local-os-user")
    r1 = case.command("create", op_mix1_task_ref, case.values(
        1, actual_start="2026-09-09T07:00:00", actual_end="2026-09-09T08:00:00", effective_processing_hours=1.0,
        actual_machine_ref=case.ref("machine", "M1"), actual_operator_ref=case.ref("operator", "O1"),
    ))
    assert r1["result"] == "committed", r1
    case.writer = WorkbenchProductionReportService(case.conn, clock=lambda: datetime(2026, 9, 9, 9, 5), actor_provider=lambda: "local-os-user")
    r2 = case.command("create", op_mix2_task_ref, case.values(
        1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1.0,
        actual_machine_ref=case.ref("machine", "M1"), actual_operator_ref=case.ref("operator", "O1"),
    ))
    assert r2["result"] == "committed", r2
    op_mix2_report_ref = case.conn.execute(
        "SELECT report_ref FROM WorkbenchProductionReports WHERE operation_ref=?", (op_mix2_ref,)
    ).fetchone()[0]

    mix_draft = create(case, {"base": {"candidate_ref": mix_refs[0]}}, key="diag-e2e-r3-m42-mix-draft-01")
    mix_after_row = next(row for row in mix_draft["impacts"] if row["batch_id"] == "B_MIX")["after"]
    assert mix_after_row["planned_finish"] == "2026-09-09T09:00:00"
    mix_diag = _assert_public_diagnosis(mix_after_row["delay_diagnosis"], expected_kind="actual_overdue", expected_basis="trial_live")
    mix_refs_list = mix_diag["confirmed_items"][0]["references"]
    assert {"label": "工序编号", "value": op_mix2_ref} in mix_refs_list, mix_refs_list
    assert {"label": "报工编号", "value": op_mix2_report_ref} in mix_refs_list, mix_refs_list
    assert {"label": "工序编号", "value": op_mix1_ref} not in mix_refs_list, mix_refs_list
    # R4-N2：实际完工超期明细必须明确点名最晚完工工序“第2序 精车”，且不含前道“粗车”。
    assert "最晚完工工序为第2序 精车。" in mix_diag["confirmed_items"][0]["detail"], mix_diag
    assert "粗车" not in mix_diag["confirmed_items"][0]["detail"], mix_diag
    assert "第2序 精车" in mix_diag["explanation"] and "粗车" not in mix_diag["explanation"], mix_diag

    # 3. M4.3：last_operations 在局部过滤子集不含 14:00 末道时诚实返 []，绝不把 11:00 前序伪造成末道。
    item_full = {"schedule_complete": True, "planned_finish": "2026-09-09T14:00:00"}
    t_early = {
        "row_ref": "1" * 48, "operation_ref": "2" * 48, "sequence": 1, "piece_id": None,
        "process_label": "粗车", "start": "2026-09-09T09:00:00", "end": "2026-09-09T11:00:00",
        "machine": None, "operator": None,
    }
    t_late = {
        "row_ref": "3" * 48, "operation_ref": "4" * 48, "sequence": 2, "piece_id": None,
        "process_label": "精车", "start": "2026-09-09T12:00:00", "end": "2026-09-09T14:00:00",
        "machine": None, "operator": None,
    }
    assert last_operations(item_full, [t_early]) == []
    matched_last = last_operations(item_full, [t_early, t_late])
    assert len(matched_last) == 1 and matched_last[0]["row_ref"] == t_late["row_ref"]


def test_r4_m1_m2_n1_n3_causal_suggestion_missing_release_exit_report_and_distinct_nav(trial_case):
    """R4-M1 + R4-M2 + R4-N1 + R4-N3 端到端闭环：
    1) R4-M1：齐套日前停机在 admission_official 对照侧与正式来源试调 before 侧带 missing_release，保留客观账但不误报 focus_downtime 或停机建议；
    2) R4-M2：前序实绩跨停机+后序无停机、前序实绩外协+后序自制，首查建议均只消费因果依据不误指停机/外协；
    3) R4-N1：点报工采用为正式计划后建试调，before 侧直读 source_exit_report_ref 精确保真报工编号；
    4) R4-N3：同工序第 1/2 段焦点、actual_overdue 焦点+整表、以及缺 label 旧记录均产出互不重名的按钮且精确保留 selected_segment_index。"""
    from core.infrastructure.wire_codec import (
        DELAY_ROLE_ACTUAL,
        DELAY_ROLE_EXTERNAL_ACTUAL,
        DELAY_ROLE_PLANNED,
    )
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService
    from core.services.workbench.facts.calendar_inputs import CalendarContextEncoder, CalendarRows
    from core.services.workbench.facts.delay_diagnosis import DelayNodeSegmentSpec, DelaySegmentResources
    from core.services.workbench.facts.delivery_projection import DeliveryBatch, DeliveryTask
    from tests.workbench.compute_business_support import downtime

    case = trial_case
    # 1. R4-M1：B_RDY_DT 齐套日 2026-09-10、交期 2026-09-09，M1 在 09-09 08:00-16:00 停机。
    #    正式计划 v1 把它排在 09-10 08:00-10:00（真实原因是齐套日）。
    case.batch("B_RDY_DT", quantity=1, due_date="2026-09-09", ready_date="2026-09-10")
    case.operation("B_RDY_DT", op_code="RDT-1", machine_id="M1", operator_id="O1", unit_us=2 * HOUR_US)
    downtime(case, "M1", datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 16, 0))
    case.conn.commit()

    _, rdy_v1_refs = compute(
        case,
        case.settings("B_RDY_DT", start_date="2026-09-09", end_date="2026-09-12", ready_check=True),
        key="diag-e2e-r4-m1-run-v1",
    )
    adopter = adoption_service(case.conn)
    p1 = adopter.preview(rdy_v1_refs[0])
    assert p1["validation"]["can_adopt"], p1
    adopter.adopt(rdy_v1_refs[0], p1["write_context"]["write_token"], "diag-e2e-r4-m1-adopt-v1", INTENT)
    b_rdy_dt_ref = case.ref("batch", "B_RDY_DT")

    # 1a) 正式来源试调 before 侧：有 missing_release 与客观账 machine_downtime，绝无 focus_downtime 与停机首查建议；
    #     after 侧持有真实齐套日 09-10，签发 focus_gate_ready 且同样绝无 focus_downtime。
    rdy_draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="diag-e2e-r4-m1-draft-01")
    rdy_impact = next(row for row in rdy_draft["impacts"] if row["batch_ref"] == b_rdy_dt_ref)
    rdy_before = _assert_public_diagnosis(
        rdy_impact["before"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live"
    )
    assert any(g["code"] == "missing_release" for g in rdy_before["data_gaps"]), rdy_before
    before_codes = {item["code"] for item in rdy_before["confirmed_items"]}
    assert "machine_downtime" in before_codes and "focus_downtime" not in before_codes, rdy_before
    assert "停机" not in rdy_before["suggestion"], rdy_before

    rdy_after = _assert_public_diagnosis(
        rdy_impact["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live"
    )
    after_codes = {item["code"] for item in rdy_after["confirmed_items"]}
    assert "focus_gate_ready" in after_codes and "focus_downtime" not in after_codes, rdy_after
    assert rdy_after["suggestion"] == "建议先到批次管理核对齐套日期与物料到料计划。", rdy_after

    # 1b) 排产决策 admission_official 对照侧：同样带 missing_release + 客观账 machine_downtime，绝不误报 focus_downtime 或停机首查建议。
    run2, refs2 = compute(
        case,
        case.settings("B_RDY_DT", start_date="2026-09-09", end_date="2026-09-12", ready_check=True),
        key="diag-e2e-r4-m1-run-v2",
    )
    dec_query = admit_decision_query(selected_candidate_ref=refs2[0], comparison_mode="admission_official")
    dec_batches, _ = read_view(
        load_decision_details,
        case.conn,
        run2,
        "batches",
        bind_snapshot=FIRST_READ["bind_snapshot"],
        filters=normalize_filters("batches"),
        admitted_query=dec_query,
    )
    dec_row = next(row for row in dec_batches["items"] if row["batch_ref"] == b_rdy_dt_ref)
    dec_official_before = _assert_public_diagnosis(
        dec_row["before"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
    )
    assert any(g["code"] == "missing_release" for g in dec_official_before["data_gaps"]), dec_official_before
    dec_before_codes = {item["code"] for item in dec_official_before["confirmed_items"]}
    assert "machine_downtime" in dec_before_codes and "focus_downtime" not in dec_before_codes, dec_official_before
    assert "停机" not in dec_official_before["suggestion"], dec_official_before

    # 2. R4-M2：
    #    (2a) 前序实绩 op1 09-09 10:00-12:00（前有 M1 08:00-10:00 停机客观账），后序 op2 在无停机 M2 12:00-14:00 衔接完工 -> 首查建议绝不误指停机！
    #    (2b) 前序已完工实绩外协 op1 09-09 08:00-10:00，后序计划自制 op2 在 M2 10:00-12:00 衔接完工 -> 首查建议绝不误指外协！
    anchor_us = datetime_to_us(datetime(2026, 9, 9, 8, 0))
    cal_rows = CalendarRows(
        defaults=[{
            "scope_type": "global", "scope_id": "", "day_type": "workday", "efficiency_bp": 10000,
            "allow_normal": "yes", "allow_urgent": "yes",
            "periods_json": '[{"start":"08:00","end":"16:00","day_offset":0}]',
        }],
        global_days=[], personal_days=[], operator_shifts={}, shift_profiles={}, shift_patterns=[],
        machines={
            "M1": {"machine_id": "M1", "status": "active"},
            "M2": {"machine_id": "M2", "status": "active"},
        },
        operators={"O1": {"operator_id": "O1", "status": "active", "max_concurrent_machines": 1}},
        downtimes=[{
            "machine_id": "M1",
            "status": "active",
            "start_us": datetime_to_us(datetime(2026, 9, 9, 8, 0)),
            "end_us": datetime_to_us(datetime(2026, 9, 9, 10, 0)),
            "reason_code": "maintenance",
        }],
    )
    encoder = CalendarContextEncoder(cal_rows, PeriodFactsCache())
    dlv_req = DeliveryRequest()
    diag_req = DelayDiagnosisRequest()
    src_idx = diag_req.add_source(anchor_us, ())
    m1_res = DelaySegmentResources("a" * 48, "一号车床", "b" * 48, "张工", segment_index=0)
    m2_res = DelaySegmentResources("c" * 48, "二号车床", "b" * 48, "张工", segment_index=None)

    b_act_dt_ref = "e" * 47 + "1"
    op_a1_ref, op_a2_ref = "f" * 47 + "1", "f" * 47 + "2"
    a1_s, a1_e = datetime_to_us(datetime(2026, 9, 9, 10, 0)), datetime_to_us(datetime(2026, 9, 9, 12, 0))
    a2_s, a2_e = datetime_to_us(datetime(2026, 9, 9, 12, 0)), datetime_to_us(datetime(2026, 9, 9, 14, 0))
    idx_act_dt = dlv_req.batch(
        DeliveryBatch(
            {"batch_id": "B_ACT_DT", "part_no": "P1", "part_name": "轴", "quantity": 1, "priority": "normal", "due_date": "2026-09-08"},
            parse_stored_due_date("2026-09-08"), b_act_dt_ref, frozenset((op_a1_ref, op_a2_ref)),
            (DeliveryTask(op_a1_ref, a1_e), DeliveryTask(op_a2_ref, a2_e)),
            False, (),
        ),
        deferred_operation_refs=frozenset(),
    )
    diag_req.add_target(
        dlv_batch_idx=idx_act_dt, source_idx=src_idx, batch_ref=b_act_dt_ref, basis="official_archive",
        nodes=(
            DelayNodeSpec(
                op_a1_ref, "第1序 粗车", a1_s, a1_e,
                "M1", "O1", DELAY_ROLE_ACTUAL, False,
                segments=(DelayNodeSegmentSpec(a1_s, a1_e, "M1", "O1", True, resources=m1_res),),
                machine_ref=m1_res.machine_ref, machine_label=m1_res.machine_label,
                operator_ref=m1_res.operator_ref, operator_label=m1_res.operator_label,
            ),
            DelayNodeSpec(
                op_a2_ref, "第2序 精车", a2_s, a2_e,
                "M2", "O1", DELAY_ROLE_PLANNED, False,
                predecessor_op_refs=(op_a1_ref,), work_us=2 * HOUR_US,
                segments=(DelayNodeSegmentSpec(a2_s, a2_e, "M2", "O1", False, resources=m2_res),),
                machine_ref=m2_res.machine_ref, machine_label=m2_res.machine_label,
                operator_ref=m2_res.operator_ref, operator_label=m2_res.operator_label,
            ),
        ),
    )

    b_act_ext_ref = "e" * 47 + "2"
    op_e1_ref, op_e2_ref = "f" * 47 + "3", "f" * 47 + "4"
    e1_s, e1_e = datetime_to_us(datetime(2026, 9, 9, 8, 0)), datetime_to_us(datetime(2026, 9, 9, 10, 0))
    e2_s, e2_e = datetime_to_us(datetime(2026, 9, 9, 10, 0)), datetime_to_us(datetime(2026, 9, 9, 12, 0))
    idx_act_ext = dlv_req.batch(
        DeliveryBatch(
            {"batch_id": "B_ACT_EXT", "part_no": "P1", "part_name": "轴", "quantity": 1, "priority": "normal", "due_date": "2026-09-08"},
            parse_stored_due_date("2026-09-08"), b_act_ext_ref, frozenset((op_e1_ref, op_e2_ref)),
            (DeliveryTask(op_e1_ref, e1_e), DeliveryTask(op_e2_ref, e2_e)),
            False, (),
        ),
        deferred_operation_refs=frozenset(),
    )
    diag_req.add_target(
        dlv_batch_idx=idx_act_ext, source_idx=src_idx, batch_ref=b_act_ext_ref, basis="official_archive",
        nodes=(
            DelayNodeSpec(
                op_e1_ref, "第1序 热处理", e1_s, e1_e,
                None, None, DELAY_ROLE_EXTERNAL_ACTUAL, False, source="external",
            ),
            DelayNodeSpec(
                op_e2_ref, "第2序 精磨", e2_s, e2_e,
                "M2", "O1", DELAY_ROLE_PLANNED, False,
                predecessor_op_refs=(op_e1_ref,), work_us=2 * HOUR_US,
                segments=(DelayNodeSegmentSpec(e2_s, e2_e, "M2", "O1", False, resources=m2_res),),
                machine_ref=m2_res.machine_ref, machine_label=m2_res.machine_label,
                operator_ref=m2_res.operator_ref, operator_label=m2_res.operator_label,
            ),
        ),
    )

    _dlv_p, diag_p = run_delivery_and_diagnosis_frame(dlv_req, diag_req, calendar_encoder=encoder)
    nav_ctx = {"plan_ref": "a" * 48}
    d_act_dt = _assert_public_diagnosis(diag_p.public(idx_act_dt, carrier="official_plan", nav_context=nav_ctx), expected_kind="planned_overdue")
    act_dt_codes = {item["code"] for item in d_act_dt["confirmed_items"]}
    assert "machine_downtime" in act_dt_codes and "focus_process" in act_dt_codes, d_act_dt
    assert "focus_downtime" not in act_dt_codes, d_act_dt
    assert "停机" not in d_act_dt["suggestion"], d_act_dt

    d_act_ext = _assert_public_diagnosis(diag_p.public(idx_act_ext, carrier="official_plan", nav_context=nav_ctx), expected_kind="planned_overdue")
    assert any(item["code"] == "focus_process" for item in d_act_ext["confirmed_items"]), d_act_ext
    assert "外协" not in d_act_ext["suggestion"], d_act_ext

    # 3. R4-N1：零工时点报工（0 时长，frozen_segments 为空）采用为正式计划后建试调，before 侧直读 source_exit_report_ref 保真报工编号。
    case.batch("B_PT_OFF", quantity=1, due_date="2026-09-08")
    op_pt_off = case.operation("B_PT_OFF", op_code="PTO-1", op_type_name="终检", machine_id="M1", operator_id="O1", setup_us=0, unit_us=0)
    case.conn.commit()
    _, pt_v1_refs = compute(
        case,
        case.settings("B_PT_OFF", "B_RDY_DT", start_date="2026-09-09", end_date="2026-09-12", ready_check=True),
        key="diag-e2e-r4-n1-run-v1",
    )
    p_pt1 = adopter.preview(pt_v1_refs[0])
    assert p_pt1["validation"]["can_adopt"], p_pt1
    adopted_pt1 = adopter.adopt(pt_v1_refs[0], p_pt1["write_context"]["write_token"], "diag-e2e-r4-n1-adopt-v1", INTENT)
    pt1_ver = adopted_pt1["data"]["official_plan"]["version"]
    case.writer = WorkbenchProductionReportService(case.conn, clock=lambda: datetime(2026, 9, 10, 10, 5), actor_provider=lambda: "local-os-user")
    pt_rep_out = case.command(
        "create",
        case.task(pt1_ver, op_pt_off),
        case.values(
            1, actual_start="2026-09-10T10:00:00", actual_end="2026-09-10T10:00:00", effective_processing_hours=0.0,
            actual_machine_ref=case.ref("machine", "M1"), actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    assert pt_rep_out["result"] == "committed", pt_rep_out
    op_pt_off_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_pt_off),)
    ).fetchone()[0]
    pt_report_ref = case.conn.execute(
        "SELECT report_ref FROM WorkbenchProductionReports WHERE operation_ref=?", (op_pt_off_ref,)
    ).fetchone()[0]
    _, pt_v2_refs = compute(
        case,
        case.settings("B_PT_OFF", "B_RDY_DT", start_date="2026-09-09", end_date="2026-09-12", ready_check=True),
        key="diag-e2e-r4-n1-run-v2",
    )
    p_pt2 = adopter.preview(pt_v2_refs[0])
    assert p_pt2["validation"]["can_adopt"], p_pt2
    adopted_pt2 = adopter.adopt(pt_v2_refs[0], p_pt2["write_context"]["write_token"], "diag-e2e-r4-n1-adopt-v2", INTENT)
    pt_plan_ref = adopted_pt2["data"]["official_plan"]["plan_ref"]

    pt_draft = create(case, {"base": {"plan_ref": pt_plan_ref}}, key="diag-e2e-r4-n1-draft-01")
    pt_before = _assert_public_diagnosis(
        next(row for row in pt_draft["impacts"] if row["batch_id"] == "B_PT_OFF")["before"]["delay_diagnosis"],
        expected_kind="actual_overdue",
        expected_basis="trial_live",
    )
    pt_refs_list = pt_before["confirmed_items"][0]["references"]
    assert {"label": "报工编号", "value": pt_report_ref} in pt_refs_list, pt_refs_list
    assert "最晚完工工序为第1序 终检。" in pt_before["confirmed_items"][0]["detail"], pt_before
    fg_targets = [t for t in pt_before["check_targets"] if t["view"] == "fieldgantt"]
    assert any(t["context"].get("report_ref") == pt_report_ref for t in fg_targets), fg_targets
    assert [t["label"] for t in fg_targets] == ["查看现场实际甘特（第1序 终检）", "查看现场实际甘特（整份计划）"], fg_targets
    assert len({t["label"] for t in pt_before["check_targets"]}) == len(pt_before["check_targets"]), pt_before["check_targets"]


def test_r5_mixed_external_actual_and_planned_process_focus_across_five_carriers(trial_case):
    """R5-M1 + R5-M2 + R5-N3：真实两版排产采用 + 外协实际报工(10:00-14:00) + 第三轮排产 + 正式来源试调建稿：
    1) B2（分件 A 已完工实绩外协最晚 10:00-14:00，分件 B 计划自制在后）：候选 v2、正式 v2、第三轮决策 admission_official、
       正式来源试调 before 与 after 五载体全部带真实报工编号与 field/fieldgantt 导航、零 outsourcing，正式 v2 不误导补日历且无 calendar 按钮；
    2) B1（自制前序衔接计划外协）：真实产出 focus_process，首查建议指向外协且 check_targets 含 outsourcing {}。"""
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService

    case = trial_case
    case.conn.execute("INSERT OR IGNORE INTO OpTypes(op_type_id, name, category) VALUES ('EXT1', '外协热处理', 'external')")
    case.conn.execute("INSERT OR IGNORE INTO Suppliers(supplier_id, name, status) VALUES ('SUP1', '华东外协', 'active')")
    case.conn.execute("INSERT OR IGNORE INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('SUP1', 'EXT1')")

    # B1：第1序自制(2h) -> 第2序计划外协(4h)，整批超期且真实产出 focus_process 落在计划外协节点上。
    case.conn.execute("UPDATE Batches SET quantity=1, due_date='2026-09-08' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET seq=1, op_type_name='车削', setup_us=0, unit_us=? WHERE id=?", (2 * HOUR_US, case.op_id))
    op_b1_ext = case.operation(
        "B1", seq=2, op_code="B1-EXT", op_type_id="EXT1", op_type_name="外协热处理",
        source="external", supplier_id="SUP1", machine_id=None, operator_id=None,
        setup_us=None, unit_us=None, ext_us=24 * HOUR_US,
    )

    # B2：两分件并行，分件 A 为外协（后续实绩晚完工 10:00-14:00），分件 B 为计划自制（08:00-10:00）。
    case.batch("B2", quantity=2, due_date="2026-09-08")
    op_b2_ext = case.operation(
        "B2", seq=1, piece_id="A", op_code="B2-A-EXT",
        op_type_id="EXT1", op_type_name="外协热处理",
        source="external", supplier_id="SUP1", machine_id=None, operator_id=None,
        setup_us=None, unit_us=None, ext_us=24 * HOUR_US,
    )
    case.operation(
        "B2", seq=1, piece_id="B", op_code="B2-B-INT", op_type_name="精车",
        machine_id="M2", operator_id="O2", setup_us=0, unit_us=2 * HOUR_US,
    )
    for oid, seq, tpl_id, tpl_ref, grp_id, grp_ref in (
        (op_b1_ext, 2, 201, "a" * 47 + "1", "GRP-R5-B1", "b" * 47 + "1"),
        (op_b2_ext, 1, 202, "a" * 47 + "2", "GRP-R5-B2", "b" * 47 + "2"),
    ):
        case.conn.execute(
            "INSERT OR REPLACE INTO BatchExternalContexts("
            "operation_id, part_no, sequence, template_operation_id, template_status, template_operation_ref, "
            "group_id, start_sequence, end_sequence, merge_mode, total_us, supplier_id, group_ref, origin, captured_at"
            ") VALUES (?, 'P1', ?, ?, 'active', ?, ?, ?, ?, 'separate', NULL, 'SUP1', ?, 'template_copy', '2026-09-01T00:00:00')",
            (oid, seq, tpl_id, tpl_ref, grp_id, seq, seq, grp_ref),
        )
    case.conn.commit()

    # 第 1 轮排产并采用为正式计划 v1
    adopter = adoption_service(case.conn)
    _, refs_v1 = compute(
        case,
        case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-12"),
        key="diag-e2e-r5-mix-run-v1",
    )
    p1 = adopter.preview(refs_v1[0])
    assert p1["validation"]["can_adopt"], p1
    adopted_v1 = adopter.adopt(refs_v1[0], p1["write_context"]["write_token"], "diag-e2e-r5-mix-adopt-v1", INTENT)
    v1_ver = adopted_v1["data"]["official_plan"]["version"]

    # 给 B2 分件 A 外协登记 10:00-14:00 实际完工报工
    case.writer = WorkbenchProductionReportService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 14, 5), actor_provider=lambda: "local-os-user"
    )
    rep_out = case.command(
        "create",
        case.task(v1_ver, op_b2_ext),
        case.external_values(1, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T14:00:00"),
    )
    assert rep_out["result"] == "committed", rep_out
    op_b2_ext_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_b2_ext),)
    ).fetchone()[0]
    ext_report_ref = case.conn.execute(
        "SELECT report_ref FROM WorkbenchProductionReports WHERE operation_ref=?", (op_b2_ext_ref,)
    ).fetchone()[0]

    # 第 2 轮排产并采用为正式计划 v2
    _, refs_v2 = compute(
        case,
        case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-12"),
        key="diag-e2e-r5-mix-run-v2",
    )
    cand_v2 = refs_v2[0]
    p2 = adopter.preview(cand_v2)
    assert p2["validation"]["can_adopt"], p2
    adopted_v2 = adopter.adopt(cand_v2, p2["write_context"]["write_token"], "diag-e2e-r5-mix-adopt-v2", INTENT)
    plan_v2_ref = adopted_v2["data"]["official_plan"]["plan_ref"]

    # 第 3 轮排产：其决策对比的 official 侧（admission_official）冻结对照正式计划 v2
    run_v3, refs_v3 = compute(
        case,
        case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-12"),
        key="diag-e2e-r5-mix-run-v3",
    )

    # 正式来源试调建稿（基于正式计划 v2）
    draft = create(case, {"base": {"plan_ref": plan_v2_ref}}, key="diag-e2e-r5-mix-draft-01")

    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")

    # 1) 候选 v2 工作区
    cand_reader = WorkbenchRunCandidateQueryService(case.conn)
    with cand_reader.store.snapshot():
        src_v2, dto_v2 = cand_reader.load_workspace_source(cand_v2)
    base_v2, _ = build_candidate_workspace_base(src_v2, candidate_dto=dto_v2)
    ws_v2 = project_candidate_workspace_from_base(base_v2, RunCandidateReadScope(cand_v2))
    cand_by_ref = {r["batch_ref"]: r for r in ws_v2["delivery_risks"]["items"]}

    # 2) 正式计划 v2 工作区
    plan_reader = WorkbenchPlanQueryService(case.conn)
    with plan_reader.read_snapshot() as ctx:
        loaded_v2 = plan_reader.workspace(ctx, PlanReadScope(plan_v2_ref))
    proj_v2 = loaded_v2.project()
    plan_by_ref = {r["batch_ref"]: r for r in proj_v2["projections"]["delivery_risks"]["items"]}

    # 3) 第三轮决策对比（admission_official 侧）
    dec_query = admit_decision_query(selected_candidate_ref=refs_v3[0], comparison_mode="admission_official")
    dec_batches, _ = read_view(
        load_decision_details,
        case.conn,
        run_v3,
        "batches",
        bind_snapshot=FIRST_READ["bind_snapshot"],
        filters=normalize_filters("batches"),
        admitted_query=dec_query,
    )
    dec_by_ref = {row["batch_ref"]: row for row in dec_batches["items"]}

    # 4 & 5) 正式来源试调 before 与 after
    trial_by_id = {row["batch_id"]: row for row in draft["impacts"]}

    def _assert_b2_actual_external(
        raw_diag: Optional[Mapping[str, Any]],
        *,
        expected_basis: str,
        expect_fieldgantt: bool,
    ) -> Mapping[str, Any]:
        diag = _assert_public_diagnosis(raw_diag, expected_kind="planned_overdue", expected_basis=expected_basis)
        all_items = diag["confirmed_items"] + diag["possible_clues"]
        assert any(
            {"label": "报工编号", "value": ext_report_ref} in item["references"]
            and {"label": "工序编号", "value": op_b2_ext_ref} in item["references"]
            for item in all_items
        ), diag
        assert diag["suggestion"] == "建议先到现场记录核对已完工工序的实际报工时间。", diag
        assert all(t["view"] != "outsourcing" for t in diag["check_targets"]), diag["check_targets"]
        assert any(
            t["view"] == "field" and t["context"].get("operation_ref") == op_b2_ext_ref
            for t in diag["check_targets"]
        ), diag["check_targets"]
        if expect_fieldgantt:
            assert any(
                t["view"] == "fieldgantt"
                and t["context"].get("report_ref") == ext_report_ref
                and t["context"].get("operation_ref") == op_b2_ext_ref
                for t in diag["check_targets"]
            ), diag["check_targets"]
        return diag

    # 核验 B2 五载体
    _assert_b2_actual_external(cand_by_ref[b2_ref]["delay_diagnosis"], expected_basis="run_admission", expect_fieldgantt=False)
    b2_plan_diag = _assert_b2_actual_external(
        plan_by_ref[b2_ref]["delay_diagnosis"], expected_basis="official_archive", expect_fieldgantt=True
    )
    assert any(
        item["code"] == "focus_integrity"
        and {"label": "报工编号", "value": ext_report_ref} in item["references"]
        for item in b2_plan_diag["possible_clues"]
    ), b2_plan_diag
    b2_cal_gap = next(gap for gap in b2_plan_diag["data_gaps"] if gap["code"] == "missing_calendar")
    assert "该版本未保存" in b2_cal_gap["message"], b2_cal_gap
    assert "基础资料" not in b2_plan_diag["suggestion"], b2_plan_diag["suggestion"]
    assert all(
        not (t["view"] == "process" and t["context"].get("kind") == "calendar")
        for t in b2_plan_diag["check_targets"]
    ), b2_plan_diag["check_targets"]

    _assert_b2_actual_external(
        dec_by_ref[b2_ref]["before"]["delay_diagnosis"], expected_basis="run_admission", expect_fieldgantt=True
    )
    _assert_b2_actual_external(
        trial_by_id["B2"]["before"]["delay_diagnosis"], expected_basis="trial_live", expect_fieldgantt=True
    )
    _assert_b2_actual_external(
        trial_by_id["B2"]["after"]["delay_diagnosis"], expected_basis="trial_live", expect_fieldgantt=True
    )

    # 核验 B1：自制前序衔接计划外协真实产出 focus_process -> 首查建议指向外协且 check_targets 含 outsourcing {}
    b1_cand_diag = _assert_public_diagnosis(
        cand_by_ref[b1_ref]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
    )
    assert any(item["code"] == "focus_process" for item in b1_cand_diag["confirmed_items"]), b1_cand_diag
    assert b1_cand_diag["suggestion"] == "建议先核对外协周期与收发进度。", b1_cand_diag
    assert any(t["view"] == "outsourcing" and t["context"] == {} for t in b1_cand_diag["check_targets"]), b1_cand_diag["check_targets"]


def test_r6_m2_m3_calendar_date_across_carriers_and_five_button_priority_dedupe(trial_case):
    """R6-M3(多序跨日真实求解+试调草稿+保存方案均精确指向首个缺班日 2026-09-09，绝不串到焦点所在日 2026-09-11) +
    R6-M2(单工序同时命中 machine+operator+integrity+calendar_date 稳定产出 5 项且零通用定位；未满 5 项同样抑制同段冗余通用定位；不同段互不抑制)。"""
    from core.services.workbench.facts.delay_diagnosis_nav import build_check_targets

    case = trial_case
    periods = '[{"start":"08:00","end":"16:00","day_offset":0}]'
    # 停用轮班档 SP_OFF + 活跃人员 O_PERS（仅 2026-09-10 有个人班次，09-09 真实缺班次）与专用设备 M_PERS
    case.conn.execute(
        "INSERT INTO WorkbenchShiftProfiles(profile_id, name, anchor_date, cycle_days, status) "
        "VALUES ('SP_OFF', '停用班次', '2026-09-01', 1, 'inactive')"
    )
    case.conn.execute("INSERT INTO OpTypes(op_type_id, name, category) VALUES ('T_PERS', '专机精磨', 'internal')")
    case.conn.execute("INSERT INTO Machines(machine_id, name, status) VALUES ('M_PERS', '专机一号', 'active')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M_PERS', 'T_PERS')")
    case.conn.execute(
        "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines) "
        "VALUES ('O_PERS', '周师傅', 'active', 1)"
    )
    case.conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O_PERS', 'M_PERS')")
    case.conn.execute(
        "INSERT INTO WorkbenchOperatorProfiles(operator_id, shift_profile_id, skills_declared) "
        "VALUES ('O_PERS', 'SP_OFF', 0)"
    )
    case.conn.execute(
        "INSERT INTO OperatorCalendar(operator_id, date, day_type, efficiency_bp, allow_normal, allow_urgent, periods_json) "
        "VALUES ('O_PERS', '2026-09-10', 'workday', 10000, 'yes', 'yes', ?)",
        (periods,),
    )
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkCalendar(date, day_type, efficiency_bp, allow_normal, allow_urgent, periods_json) "
        "VALUES ('2026-09-09', 'workday', 10000, 'yes', 'yes', ?), "
        "('2026-09-10', 'workday', 10000, 'yes', 'yes', ?), "
        "('2026-09-11', 'workday', 10000, 'yes', 'yes', ?)",
        (periods, periods, periods),
    )

    # X1：第 1 序用 M_PERS/O_PERS（09-09 缺班次 -> 真实排在 09-10 08-10）；
    #     第 2 序用 M2/O2（2h），被急件 X_BLK 占住 M2 至 09-11 10:00 -> 第 2 序落到 09-11 并产生 focus_machine！
    case.batch("X_BLK", quantity=1, priority="urgent", due_date="2026-09-09")
    case.operation("X_BLK", seq=1, op_code="XB-1", machine_id="M2", operator_id="O2", setup_us=0, unit_us=18 * HOUR_US)
    case.batch("X1", quantity=1, priority="normal", due_date="2026-09-08")
    case.operation(
        "X1",
        seq=1,
        op_code="X1-1",
        op_type_id="T_PERS",
        op_type_name="专机精磨",
        machine_id="M_PERS",
        operator_id="O_PERS",
        setup_us=0,
        unit_us=2 * HOUR_US,
    )
    case.operation("X1", seq=2, op_code="X1-2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=2 * HOUR_US)
    case.conn.commit()

    run_ref, cand_refs = compute(
        case,
        case.settings("X_BLK", "X1", start_date="2026-09-09", end_date="2026-09-14"),
        key="diag-e2e-r6-m3-run-01",
    )
    cand_ref = cand_refs[0]
    x1_ref = case.ref("batch", "X1")

    # 1) 候选工作区：X1 同时有 09-11 占机焦点（focus_machine）与 09-09 缺班次，日历按钮必须精确指向 2026-09-09！
    cand_reader = WorkbenchRunCandidateQueryService(case.conn)
    with cand_reader.store.snapshot():
        src, dto = cand_reader.load_workspace_source(cand_ref)
    base, _ = build_candidate_workspace_base(src, candidate_dto=dto)
    ws = project_candidate_workspace_from_base(base, RunCandidateReadScope(cand_ref))
    x1_cand = next(r for r in ws["delivery_risks"]["items"] if r["batch_ref"] == x1_ref)
    x1_cand_diag = _assert_public_diagnosis(
        x1_cand["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
    )
    assert any(item["code"] == "focus_machine" for item in x1_cand_diag["confirmed_items"]), x1_cand_diag
    assert any("2026-09-11" in item["detail"] for item in x1_cand_diag["confirmed_items"] if item["code"] == "focus_machine"), x1_cand_diag
    assert any(g["code"] == "missing_calendar" for g in x1_cand_diag["data_gaps"]), x1_cand_diag
    cand_cal = [t for t in x1_cand_diag["check_targets"] if t["view"] == "process" and t["context"].get("kind") == "calendar"]
    assert len(cand_cal) == 1 and cand_cal[0]["context"]["date"] == "2026-09-09", x1_cand_diag["check_targets"]
    assert x1_cand_diag["check_targets"][0] == cand_cal[0], x1_cand_diag["check_targets"]

    # 2) 试调草稿（trial_live.before/after）与保存方案（trial_saved.before/after）全部精确指向 2026-09-09！
    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="diag-e2e-r6-m3-draft-01")
    x1_live = next(r for r in draft["impacts"] if r["batch_id"] == "X1")
    for side_name in ("before", "after"):
        diag = _assert_public_diagnosis(
            x1_live[side_name]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_live"
        )
        cal_btns = [t for t in diag["check_targets"] if t["view"] == "process" and t["context"].get("kind") == "calendar"]
        assert len(cal_btns) == 1 and cal_btns[0]["context"]["date"] == "2026-09-09", (side_name, diag["check_targets"])
        assert diag["check_targets"][0] == cal_btns[0], (side_name, diag["check_targets"])

    svc = trial_service(case.conn)
    saved_sc = written_scenario(
        svc,
        svc.save(draft["draft_ref"], {"name": "R6-M3 日历方案"}, draft["write_context"]["write_token"], "diag-e2e-r6-m3-save-01"),
    )
    reopened = scenario_view(svc, saved_sc["scenario_ref"])
    x1_saved = next(r for r in reopened["impacts"] if r["batch_id"] == "X1")
    for side_name in ("before", "after"):
        diag = _assert_public_diagnosis(
            x1_saved[side_name]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="trial_saved"
        )
        cal_btns = [t for t in diag["check_targets"] if t["view"] == "process" and t["context"].get("kind") == "calendar"]
        assert len(cal_btns) == 1 and cal_btns[0]["context"]["date"] == "2026-09-09", (side_name, diag["check_targets"])
        assert diag["check_targets"][0] == cal_btns[0], (side_name, diag["check_targets"])

    # 2b) 正式侧正对照（真实采用 X1 后再排的 decision 正式对照侧）：
    # 正式侧的 09-09 process 日历按钮绝不抑制通用 "在计划甘特定位工序" 按钮！
    adopter = adoption_service(case.conn)
    adopt_preview = adopter.preview(cand_ref)
    assert adopt_preview["validation"]["can_adopt"], adopt_preview
    adopter.adopt(cand_ref, adopt_preview["write_context"]["write_token"], "diag-e2e-r6-m3-adopt-v1", INTENT)
    run_ref_2, cand_refs_2 = compute(
        case,
        case.settings("X_BLK", "X1", start_date="2026-09-09", end_date="2026-09-14"),
        key="diag-e2e-r6-m3-run-02",
    )
    dec_query = admit_decision_query(selected_candidate_ref=cand_refs_2[0], comparison_mode="admission_official")
    dec_batches, _ = read_view(
        load_decision_details,
        case.conn,
        run_ref_2,
        "batches",
        bind_snapshot=FIRST_READ["bind_snapshot"],
        filters=normalize_filters("batches"),
        admitted_query=dec_query,
    )
    x1_dec = next(r for r in dec_batches["items"] if r["batch_ref"] == x1_ref)
    x1_off_diag = _assert_public_diagnosis(
        x1_dec["before"]["delay_diagnosis"],
        expected_kind="planned_overdue",
        expected_basis="run_admission",
    )
    off_cal = [t for t in x1_off_diag["check_targets"] if t["view"] == "process" and t["context"].get("kind") == "calendar"]
    assert len(off_cal) == 1 and off_cal[0]["context"]["date"] == "2026-09-09", x1_off_diag["check_targets"]
    assert x1_off_diag["check_targets"][0] == off_cal[0], x1_off_diag["check_targets"]
    assert any(t["view"] == "gantt" and "在计划甘特定位工序" in t["label"] for t in x1_off_diag["check_targets"]), (
        x1_off_diag["check_targets"]
    )

    # 3) R6-M2：X2（单工序同时命中 machine + operator + integrity + calendar_date）与 X2_HALF（未满 5 按钮仅 machine + integrity）
    # O_X2 绑停用轮班档，仅 2026-09-10 与 2026-09-11 有效，2026-09-09 真实缺班次（触发 focus_integrity + calendar_date=2026-09-09）；
    # 紧接开工(09-11 08:00)前的 09-10 08:00-16:00 同时有 M1 占机与 O_X2 占人 -> 单工序同时产出 machine + operator + integrity 三焦点！
    anchor_us = datetime_to_us(datetime(2026, 9, 9, 8, 0))
    x2_cal_rows = CalendarRows(
        defaults=(),
        global_days=(
            {"date": "2026-09-09", "day_type": "workday", "efficiency_bp": 10000, "allow_normal": "yes", "allow_urgent": "yes", "periods_json": periods},
            {"date": "2026-09-10", "day_type": "workday", "efficiency_bp": 10000, "allow_normal": "yes", "allow_urgent": "yes", "periods_json": periods},
            {"date": "2026-09-11", "day_type": "workday", "efficiency_bp": 10000, "allow_normal": "yes", "allow_urgent": "yes", "periods_json": periods},
        ),
        personal_days=(
            {"operator_id": "O_X2", "date": "2026-09-10", "day_type": "workday", "efficiency_bp": 10000, "allow_normal": "yes", "allow_urgent": "yes", "periods_json": periods},
            {"operator_id": "O_X2", "date": "2026-09-11", "day_type": "workday", "efficiency_bp": 10000, "allow_normal": "yes", "allow_urgent": "yes", "periods_json": periods},
        ),
        operator_shifts={"O_X2": "SP_OFF"},
        shift_profiles={"SP_OFF": {"profile_id": "SP_OFF", "status": "inactive", "anchor_date": "2026-09-01", "cycle_days": 1}},
        shift_patterns=(),
        machines={
            "M1": {"machine_id": "M1", "name": "一号车床", "status": "active"},
            "M2": {"machine_id": "M2", "name": "二号车床", "status": "active"},
        },
        operators={
            "O_X2": {"operator_id": "O_X2", "name": "孙师傅", "status": "active", "max_concurrent_machines": 1},
            "O_OTHER": {"operator_id": "O_OTHER", "name": "吴师傅", "status": "active", "max_concurrent_machines": 1},
        },
        downtimes=(),
    )
    x2_encoder = CalendarContextEncoder(x2_cal_rows, PeriodFactsCache())
    x2_dlv = DeliveryRequest()
    x2_diag_req = DelayDiagnosisRequest()
    x2_s = datetime_to_us(datetime(2026, 9, 11, 8, 0))
    x2_e = datetime_to_us(datetime(2026, 9, 11, 10, 0))
    m1_r, o_x2_r = "1" * 48, "2" * 48
    op_x2_ref, row_x2_ref = "3" * 48, "4" * 48
    op_half_ref, row_half_ref = "5" * 48, "6" * 48

    def _add_x2_case(b_id: str, op_ref: str, row_ref: str, extra_members):
        head = {"batch_id": b_id, "part_no": "P1", "part_name": "零件", "quantity": 1, "priority": "normal", "due_date": "2026-09-09"}
        batch = DeliveryBatch(
            head, parse_stored_due_date("2026-09-09"), b_id, frozenset((op_ref,)), (DeliveryTask(op_ref, x2_e),), False, ()
        )
        dlv_i = x2_dlv.batch(batch, deferred_operation_refs=frozenset())
        src_i = x2_diag_req.add_source(
            anchor_us=anchor_us,
            members=(DelaySourceMember(op_ref, x2_s, x2_e, "M1", "O_X2", False, label="第1序 车削"), *extra_members),
        )
        x2_diag_req.add_target(
            dlv_batch_idx=dlv_i,
            source_idx=src_i,
            batch_ref=b_id,
            basis="run_admission",
            nodes=(
                DelayNodeSpec(
                    operation_ref=op_ref,
                    label="第1序 车削",
                    start_us=x2_s,
                    end_us=x2_e,
                    machine_key="M1",
                    operator_key="O_X2",
                    role=DELAY_ROLE_PLANNED,
                    urgent=False,
                    work_us=2 * HOUR_US,
                    segments=(
                        DelayNodeSegmentSpec(
                            x2_s,
                            x2_e,
                            "M1",
                            "O_X2",
                            False,
                            resources=DelaySegmentResources(m1_r, "一号车床", o_x2_r, "孙师傅"),
                        ),
                    ),
                    machine_ref=m1_r,
                    machine_label="一号车床",
                    operator_ref=o_x2_r,
                    operator_label="孙师傅",
                    row_ref=row_ref,
                ),
            ),
        )
        return dlv_i

    b_x2_ref, b_x2_half_ref = "7" * 48, "8" * 48
    idx_x2 = _add_x2_case(
        b_x2_ref,
        op_x2_ref,
        row_x2_ref,
        (
            DelaySourceMember(
                "9" * 48,
                datetime_to_us(datetime(2026, 9, 10, 8, 0)),
                datetime_to_us(datetime(2026, 9, 10, 16, 0)),
                "M1",
                "O_OTHER",
                False,
                label="第1序 粗车",
            ),
            DelaySourceMember(
                "a" * 48,
                datetime_to_us(datetime(2026, 9, 10, 8, 0)),
                datetime_to_us(datetime(2026, 9, 10, 16, 0)),
                "M2",
                "O_X2",
                False,
                label="第1序 精车",
            ),
        ),
    )
    idx_x2_half = _add_x2_case(
        b_x2_half_ref,
        op_half_ref,
        row_half_ref,
        (
            DelaySourceMember(
                "b" * 48,
                datetime_to_us(datetime(2026, 9, 10, 8, 0)),
                datetime_to_us(datetime(2026, 9, 10, 16, 0)),
                "M1",
                "O_OTHER",
                False,
                label="第1序 粗车",
            ),
        ),
    )
    x2_dlv_proj, x2_diag_proj = run_delivery_and_diagnosis_frame(x2_dlv, x2_diag_req, calendar_encoder=x2_encoder)
    x2_pub = _assert_public_diagnosis(
        x2_diag_proj.public(idx_x2, carrier="candidate", nav_context={"run_ref": "c" * 48, "candidate_ref": "d" * 48, "batch_ref": b_x2_ref}),
        expected_kind="planned_overdue",
        expected_basis="run_admission",
    )
    assert {"focus_machine", "focus_operator"} <= {i["code"] for i in x2_pub["confirmed_items"]}, x2_pub
    assert any(i["code"] == "focus_integrity" for i in x2_pub["possible_clues"]), x2_pub
    assert [t["label"] for t in x2_pub["check_targets"]] == [
        "查看工作日历",
        "在候选甘特查看设备安排（第1序 车削）",
        "查看设备资料（第1序 车削）",
        "在候选甘特查看人员安排（第1序 车削）",
        "查看人员资料（第1序 车削）",
    ], x2_pub["check_targets"]
    assert x2_pub["check_targets"][0]["context"]["date"] == "2026-09-09", x2_pub["check_targets"]

    # 未满 5 个按钮时，同行同段已有设备轴定位亦不得重复出通用 "在候选甘特定位工序"！
    x2_half_pub = _assert_public_diagnosis(
        x2_diag_proj.public(idx_x2_half, carrier="candidate", nav_context={"run_ref": "c" * 48, "candidate_ref": "d" * 48, "batch_ref": b_x2_half_ref}),
        expected_kind="planned_overdue",
        expected_basis="run_admission",
    )
    assert any(i["code"] == "focus_machine" for i in x2_half_pub["confirmed_items"]), x2_half_pub
    assert any(i["code"] == "focus_integrity" for i in x2_half_pub["possible_clues"]), x2_half_pub
    assert [t["label"] for t in x2_half_pub["check_targets"]] == [
        "查看工作日历",
        "在候选甘特查看设备安排（第1序 车削）",
        "查看设备资料（第1序 车削）",
    ], x2_half_pub["check_targets"]

    # 不同段互不抑制：同一 row_ref 的段 1 有设备轴定位、段 0 为 integrity 通用定位 -> 两者并存
    seg_targets = build_check_targets(
        {
            "batch_ref": "e" * 48,
            "focuses": [
                {
                    "focus_kind": "machine",
                    "is_actual": False,
                    "is_external": False,
                    "label": "第1序 车削",
                    "operation_ref": op_x2_ref,
                    "task_ref": None,
                    "row_ref": row_x2_ref,
                    "report_ref": None,
                    "machine_ref": m1_r,
                    "operator_ref": o_x2_r,
                    "segment_index": 1,
                },
                {
                    "focus_kind": "integrity",
                    "is_actual": False,
                    "is_external": False,
                    "label": "第1序 车削",
                    "operation_ref": op_x2_ref,
                    "task_ref": None,
                    "row_ref": row_x2_ref,
                    "report_ref": None,
                    "machine_ref": m1_r,
                    "operator_ref": o_x2_r,
                    "segment_index": 0,
                },
            ],
        },
        carrier="candidate",
        kind="planned_overdue",
        nav_context={"run_ref": "c" * 48, "candidate_ref": "d" * 48, "batch_ref": "e" * 48},
    )
    assert [t["label"] for t in seg_targets] == [
        "在候选甘特查看设备安排（第1序 车削，第2段）",
        "查看设备资料（第1序 车削，第2段）",
        "在候选甘特定位工序（第1序 车削，第1段）",
    ], seg_targets


def test_overdue_zero_duration_point_trial_skips_downtime_read_and_produces_planned_overdue(
    trial_case, monkeypatch
):
    """已超期的纯零工时自制点工序在试调保存、方案采用预检与一步保存并采用预检中不物化 MachineDowntimes，
    且仍经内核 BIT_DELAY_DIAGNOSIS 产出 planned_overdue 超期诊断。"""
    from core.services.workbench.facts.production_capture import ProductionFactsCapture
    from core.services.workbench.trial.adoption import WorkbenchTrialSaveAndAdoptService
    from tests.workbench.compute_business_support import downtime
    from tests.workbench.trial_support import connect
    from web.routes.workbench.write_context import admit_write_context, issue_write_context

    case = trial_case
    case.batch("B2", due_date="2026-09-08")
    case.operation("B2", setup_us=0, unit_us=0)
    case.conn.commit()

    _, refs = compute(case, case.settings("B2"))
    assert refs
    adopter = adoption_service(case.conn)
    cand_preview = adopter.preview(refs[0])
    assert cand_preview["validation"]["can_adopt"], cand_preview["validation"]
    adopted = adopter.adopt(refs[0], cand_preview["write_context"]["write_token"], "diag-point-adopt-01", INTENT)
    assert adopted["result"] == "committed", adopted
    plan_ref = adopted["data"]["official_plan"]["plan_ref"]

    base = {"base": {"plan_ref": plan_ref}}
    kept = create(case, base, key="diag-point-kept-draft")
    editing = create(case, base, key="diag-point-editing-draft")
    downtime(case, "M1", datetime(2026, 9, 9, 9, 0), datetime(2026, 9, 9, 10, 0))
    case.conn.commit()

    downtime_reads = []
    original_read_table = ProductionFactsCapture._read_table

    def observed_read_table(capture, name):
        if name == "MachineDowntimes":
            downtime_reads.append(name)
        return original_read_table(capture, name)

    monkeypatch.setattr(ProductionFactsCapture, "_read_table", observed_read_table)

    saved = written_scenario(
        trial_service(case.conn),
        trial_service(case.conn).save(
            kept["draft_ref"],
            {"name": "Overdue point"},
            kept["write_context"]["write_token"],
            "diag-point-save-01",
        ),
    )
    b2_task = next(task for task in saved["tasks"] if task["batch_id"] == "B2")
    assert b2_task["start"] == b2_task["end"], b2_task
    b2_impact = next(row for row in saved["impacts"] if row["batch_id"] == "B2")
    _assert_public_diagnosis(
        b2_impact["before"]["delay_diagnosis"],
        expected_kind="planned_overdue",
        expected_basis="trial_saved",
    )
    _assert_public_diagnosis(
        b2_impact["after"]["delay_diagnosis"],
        expected_kind="planned_overdue",
        expected_basis="trial_saved",
    )

    conn = connect(case.path)
    try:
        scenario_preview = trial_adoption_service(conn).preview(saved["scenario_ref"])
        one_step_preview = WorkbenchTrialSaveAndAdoptService(
            conn,
            integration_enabled=True,
            context_factory=issue_write_context,
            context_admitter=admit_write_context,
            clock=datetime.now,
        ).preview_save_and_adopt(editing["draft_ref"], expected_revision=editing["revision"])
    finally:
        conn.close()

    for checked in (scenario_preview, one_step_preview):
        assert checked["validation"]["can_adopt"] is True, checked["validation"]
    assert downtime_reads == []
