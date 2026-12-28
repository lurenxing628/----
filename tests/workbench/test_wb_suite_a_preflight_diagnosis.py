"""排产预检、沿用保留安排、五大载体超期诊断端到端与暂缓待料快照隔离高杠杆套件。"""

from __future__ import annotations

import csv
import io
import logging
import re
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, List, Mapping, Optional

import pytest
from flask import Blueprint, Flask, g
from openpyxl import load_workbook

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_plan_scope import PlanReadScope
from core.models.workbench_preflight import admit_preflight_input
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.models.workbench_terms import DELAY_DIAGNOSIS_EXPORT_HEADERS
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.calendar_inputs import CAPTURE_CALENDAR_TABLES
from core.services.workbench.facts.preflight_frame import PfOp
from core.services.workbench.facts.system_journal import system_journal_directory
from core.services.workbench.plan.export import export_headers as plan_export_headers
from core.services.workbench.plan.export import write_plan_export
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.run.baseline_retention_seeds import BASELINE_FILL_SEED_SOURCE
from core.services.workbench.run.candidate_export import CSV_HEADERS as CANDIDATE_CSV_HEADERS
from core.services.workbench.run.candidate_export import write_run_candidate_export
from core.services.workbench.run.candidates import (
    WorkbenchRunCandidateQueryService,
    build_candidate_workspace_base,
    project_candidate_workspace_from_base,
)
from core.services.workbench.run.decision_export import BATCH_HEADERS as DECISION_BATCH_HEADERS
from core.services.workbench.run.decision_queries import load_decision_details, normalize_filters
from core.services.workbench.run.decision_source import admit_decision_query
from core.services.workbench.run.jobs import WorkbenchRunService
from core.services.workbench.run.preflight import PreflightService, evaluate_preflight
from core.services.workbench.run.preflight_capacity import _has_reachable_internal_candidate
from core.services.workbench.run.preflight_facts import LivePreflightFacts
from core.services.workbench.run.preflight_result import project_preflight_public_data, public_warnings
from core.services.workbench.run.retained_seed_validation import SOFT_KEEP_MESSAGE, HeldSeedLabel
from core.shared.local_datetime import datetime_to_us
from core.shared.refs import new_ref
from tests._support.sqlite_connection import ensure_schema
from tests._support.workbench_web_contract import boot_payload
from tests.workbench.wb_run_support import CANDIDATE_ADOPT_INTENT as INTENT
from tests.workbench.wb_run_support import JobCase, compute, read_view
from tests.workbench.wb_run_support import candidate_adopt_service as adoption_service
from tests.workbench.wb_run_support import candidate_connect as connect
from tests.workbench.wb_run_support import pf as pf  # noqa: F401
from tests.workbench.wb_run_support import preflight_checked as checked
from tests.workbench.wb_run_support import preflight_payload as pf_payload
from web.public_token_registry import MAX_PREVIEW_SLOTS, PreviewRecord, PreviewRegistry, get_preview_registry
from web.routes.workbench.navigation_metadata import NAVIGATION_RULES
from web.routes.workbench.preflight import (
    INPUT_SCOPE,
    admit_preflight_input_token,
    evaluate_preflight_input,
    issue_preflight_input_token,
    load_preflight_input,
)
from web.routes.workbench.reports import register_report_routes
from web.runtime_host import install_wall_clock

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema.sql"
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


@pytest.fixture(scope="module")
def _diag_template_db(tmp_path_factory):
    tpl = tmp_path_factory.mktemp("wb_suite_a_diag_tpl") / "template.sqlite"
    ensure_schema(str(tpl), logging.getLogger(__name__), schema_path=str(SCHEMA_PATH))
    conn = connect(tpl)
    try:
        conn.execute(
            "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
            ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
        )
        conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Original lathe')")
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Original operator')")
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
        conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Original part')")
        case: Any = JobCase(conn)
        case.batch("B1")
        case.operation()
        conn.commit()
    finally:
        conn.close()
    return tpl


@pytest.fixture
def diag_case(_diag_template_db, tmp_path):
    path = tmp_path / "diag_case.sqlite"
    shutil.copyfile(_diag_template_db, path)
    conn = connect(path)
    obj: Any = JobCase(conn)
    obj.path = path
    obj.op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='B1' ORDER BY id LIMIT 1").fetchone()[0]
    obj.app = Flask("wb-suite-a-diag")
    install_wall_clock(obj.app, datetime.now)
    obj.app.extensions["aps.ensure_request_db"] = lambda: g.db
    obj.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = system_journal_directory(str(path))
    with obj.app.app_context():
        yield obj
    conn.close()


def _matches_restore_when(when: Optional[Mapping[str, Any]], context: Mapping[str, Any]) -> bool:
    if when is None:
        return True
    if "has" in when:
        return any(key in context for key in when["has"])
    return all(
        context.get(key) in expected if isinstance(expected, list) else context.get(key) == expected
        for key, expected in when["is"].items()
    )


def _assert_restore_context(view: str, context: Mapping[str, Any]) -> None:
    assert view in NAVIGATION_RULES and isinstance(context, Mapping)
    variant = next(row for row in NAVIGATION_RULES[view]["restore"] if _matches_restore_when(row["when"], context))
    keys = set(context)
    assert keys <= set(variant["fields"]) and set(variant["required"]) <= keys
    for key, others in variant["requires"].items():
        if key in keys:
            assert set(others) <= keys
    for key, others in variant["excludes"].items():
        if key in keys:
            assert not (keys & set(others))


def _assert_public_diagnosis(diag: Optional[Mapping[str, Any]], *, expected_kind: str, expected_basis: str) -> None:
    assert isinstance(diag, Mapping), diag
    assert set(diag.keys()) == _REQUIRED_DIAG_KEYS
    assert "nav_facts" not in diag
    assert diag["kind"] == expected_kind and diag["basis"] == expected_basis
    visible = [diag["summary"], diag["explanation"], diag["gap_text"], diag["suggestion"]]
    for item in diag["confirmed_items"] + diag["possible_clues"]:
        visible.extend((item["label"], item["detail"]))
    for text in visible:
        assert not _HEX48_RE.search(text), text
    check_targets = diag["check_targets"]
    assert check_targets
    for target in check_targets:
        assert target["enabled"] is True and target["reason"] is None
        _assert_restore_context(target["view"], target["context"])


def _attach_unarrived_steel(case, batch_id: str, op_id: int) -> None:
    case.conn.execute("INSERT OR IGNORE INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        op_ref = case.conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_id),)
        ).fetchone()[0]
        batch_ref = case.ref("batch", batch_id)
        steel_ref = case.ref("material", "STEEL")
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day="2026-09-09"),
            command=True,
            mode="single_materials",
            target_ref=batch_ref,
            extra_refs=(steel_ref,),
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            batch_ref,
            normalize_material_changes(
                {
                    "removed_keys": [],
                    "rows": [
                        {
                            "row_key": None,
                            "material_ref": steel_ref,
                            "required_quantity": 3,
                            "available_quantity": 0,
                            "operation_ref": op_ref,
                            "arrivals": [],
                        }
                    ],
                }
            ),
        )


def test_preflight_read_only_strategy_normalization_and_fingerprint(pf):
    assert "material_strategy" not in pf_payload(pf)
    first = checked(pf)
    assert first["normalized_input"]["material_strategy"] == first["effective_config"]["material_strategy"] == "strict"
    assert first["counts"]["ready_tasks"] == 1 and first["counts"]["blocked_tasks"] == 0
    assert first["capabilities"]["scheduling.run"] is False

    second = checked(pf)
    assert second["input_ref"] != first["input_ref"]
    with pf.application.app_context():
        b1 = (
            get_preview_registry(pf.application)
            .resolve(INPUT_SCOPE, first["input_ref"], stale_message="missing")
            .normalized_input
        )
        b2 = (
            get_preview_registry(pf.application)
            .resolve(INPUT_SCOPE, second["input_ref"], stale_message="missing")
            .normalized_input
        )
    assert b1["fingerprint"] == b2["fingerprint"]

    staged = checked(pf, material_strategy="stage")
    assert staged["normalized_input"]["material_strategy"] == staged["effective_config"]["material_strategy"] == "stage"


def test_preflight_rejects_unpadded_due_date_and_tracks_held_arrangements(diag_case):
    case = diag_case
    # 1. 不补零交期在数据库 CHECK 边界直接拒收
    with pytest.raises(sqlite3.IntegrityError):
        case.conn.execute("UPDATE Batches SET due_date='2026-9-9' WHERE batch_id='B1'")

    # 2. 发布正式计划 V1 并钉住 B1 后，单查 B2 预检应把 B1 纳入保留并集（batch_pinned），B2 为正常待排
    case.batch("B2", due_date="2026-09-25")
    case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    _, refs = compute(case, case.settings("B1", "B2", start_date="2026-09-09"), key="suite-held-v1-run-0001")
    adopter = adoption_service(case.conn)
    p = adopter.preview(refs[0])
    assert p["validation"]["can_adopt"] is True
    adopter.adopt(refs[0], "suite-held-v1-adopt-01", INTENT)
    case.conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='B1'")
    case.conn.commit()

    evaluated_at = datetime(2026, 9, 9, 7, 30)
    pf_b2 = project_preflight_public_data(
        PreflightService(case.conn).evaluate_input(
            case.settings("B2", start_date="2026-09-09"),
            material_day=evaluated_at.date().isoformat(),
            evaluated_at=evaluated_at,
        )
    )
    tasks_by_batch = {row["batch_id"]: row for row in pf_b2["tasks"]}
    assert set(tasks_by_batch) == {"B1", "B2"}
    assert tasks_by_batch["B1"]["held"] is not None
    assert tasks_by_batch["B1"]["held"]["basis"] == "batch_pinned"
    assert tasks_by_batch["B2"]["held"] is None
    assert tasks_by_batch["B2"]["status"] == "eligible"


def test_delay_diagnosis_carriers_exports_and_deferred_snapshot_isolation(diag_case):
    case = diag_case
    assert CANDIDATE_CSV_HEADERS[-4:] == DELAY_DIAGNOSIS_EXPORT_HEADERS
    assert DECISION_BATCH_HEADERS[-4:] == DELAY_DIAGNOSIS_EXPORT_HEADERS

    # B1 交期早于起点 -> planned_overdue；B2 按期 -> None；B3 阶段缺料暂缓
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08', part_name='主体轴' WHERE batch_id='B1'")
    case.operation("B1", seq=2, op_code="OP-2", unit_us=HOUR_US)
    case.batch("B2", due_date="2026-09-25")
    case.operation("B2", op_code="B2-1", unit_us=HOUR_US)
    case.batch("B3", due_date="2026-09-08")
    b3_op = case.operation("B3", op_code="B3-1", unit_us=HOUR_US)
    _attach_unarrived_steel(case, "B3", b3_op)

    run_ref, refs = compute(
        case,
        case.settings("B1", "B2", "B3", start_date="2026-09-09", material_strategy="stage"),
        key="suite-diag-run-000001",
    )
    cand_ref = refs[0]
    b1_ref, b2_ref, b3_ref = case.ref("batch", "B1"), case.ref("batch", "B2"), case.ref("batch", "B3")

    # 1. 候选工作区 + 导出
    cand_reader = WorkbenchRunCandidateQueryService(case.conn)
    with cand_reader.store.snapshot():
        source, cand_dto = cand_reader.load_workspace_source(cand_ref)
    base, _ = build_candidate_workspace_base(source, candidate_dto=cand_dto)
    cand_ws = project_candidate_workspace_from_base(base, RunCandidateReadScope(cand_ref))
    cand_by_ref = {row["batch_ref"]: row for row in cand_ws["delivery_risks"]["items"]}
    b1_cand_diag = cand_by_ref[b1_ref]["delay_diagnosis"]
    _assert_public_diagnosis(b1_cand_diag, expected_kind="planned_overdue", expected_basis="run_admission")
    assert cand_by_ref[b2_ref]["delay_diagnosis"] is None
    assert cand_by_ref[b3_ref]["completion_state"] == "deferred"

    snap = "2026-09-09T08:00:00"
    cand_csv = write_run_candidate_export(cand_ws, snap, "csv")
    with cand_csv.stream as stream:
        cand_csv_bytes = stream.read()
    assert cand_csv.stream.closed
    cand_reader_csv = csv.DictReader(io.StringIO(cand_csv_bytes.decode("utf-8-sig")))
    assert tuple(cand_reader_csv.fieldnames or ())[-4:] == DELAY_DIAGNOSIS_EXPORT_HEADERS
    cand_rows = list(cand_reader_csv)
    assert len(cand_rows) >= 2
    b1_cand_rows = [row for row in cand_rows if row["批次号"] == "B1"]
    b2_cand_rows = [row for row in cand_rows if row["批次号"] == "B2"]
    assert b1_cand_rows and b2_cand_rows
    assert b1_cand_rows[0]["超期概况"] == b1_cand_diag["summary"]
    assert b1_cand_rows[0]["已确认情况与可能线索"] == b1_cand_diag["explanation"]
    assert b1_cand_rows[0]["建议先核对"] == b1_cand_diag["suggestion"]
    assert all(row["超期概况"] == "" for row in b2_cand_rows)
    assert b1_cand_rows[0]["设备名称"] == "M1 · Original lathe"
    assert b1_cand_rows[0]["人员名称"] == "O1 · Original operator"

    cand_xlsx = write_run_candidate_export(cand_ws, snap, "xlsx")
    with cand_xlsx.stream as stream:
        cand_xlsx_bytes = stream.read()
    assert cand_xlsx.stream.closed
    wb = load_workbook(io.BytesIO(cand_xlsx_bytes), read_only=True, data_only=True)
    try:
        assert "批次超期核对" in wb.sheetnames
        diag_sheet_rows = list(wb["批次超期核对"].iter_rows(values_only=True))
        diag_headers = diag_sheet_rows[0]
        assert tuple(diag_headers)[-4:] == DELAY_DIAGNOSIS_EXPORT_HEADERS
        diag_by_batch = {row[0]: dict(zip(diag_headers, row)) for row in diag_sheet_rows[1:]}
        assert diag_by_batch["B1"]["超期概况"] == b1_cand_diag["summary"]
        assert diag_by_batch["B2"]["超期概况"] in ("", None)
        assert diag_by_batch["B3"]["工序安排"] == "因缺料暂未安排"
    finally:
        wb.close()

    # 2. 决策明细批次视角
    official_q = admit_decision_query(selected_candidate_ref=cand_ref, comparison_mode="admission_official")
    dec_batches, _ = read_view(
        load_decision_details,
        case.conn,
        run_ref,
        "batches",
        filters=normalize_filters("batches"),
        admitted_query=official_q,
    )
    dec_by_ref = {row["batch_ref"]: row for row in dec_batches["items"]}
    _assert_public_diagnosis(
        dec_by_ref[b1_ref]["after"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="run_admission"
    )
    assert dec_by_ref[b2_ref]["after"]["delay_diagnosis"] is None

    # 3. 正式采用为 V1 -> 正式计划视角 + 报表超期清单 + 导出 + 暂缓快照隔离
    adopter = adoption_service(case.conn)
    prev = adopter.preview(cand_ref)
    assert prev["validation"]["can_adopt"] is True
    v1 = adopter.adopt(cand_ref, "suite-diag-adopt-0001", INTENT)["data"]["official_plan"]

    plan_svc = WorkbenchPlanQueryService(case.conn)
    with plan_svc.read_snapshot() as rscope:
        plan_load = plan_svc.workspace(rscope, PlanReadScope(v1["plan_ref"]))
    plan_ws = plan_load.project()
    assert plan_export_headers(plan_ws, include_diagnosis=True)[-4:] == DELAY_DIAGNOSIS_EXPORT_HEADERS
    plan_by_ref = {row["batch_ref"]: row for row in plan_ws["projections"]["delivery_risks"]["items"]}
    b1_plan_diag = plan_by_ref[b1_ref]["delay_diagnosis"]
    _assert_public_diagnosis(b1_plan_diag, expected_kind="planned_overdue", expected_basis="official_archive")
    assert plan_by_ref[b2_ref]["delay_diagnosis"] is None
    assert plan_by_ref[b3_ref]["completion_state"] == "deferred"

    plan_csv = write_plan_export(plan_ws, snap, "csv")
    with plan_csv.stream as stream:
        plan_csv_bytes = stream.read()
    assert plan_csv.stream.closed
    plan_reader_csv = csv.DictReader(io.StringIO(plan_csv_bytes.decode("utf-8-sig")))
    assert tuple(plan_reader_csv.fieldnames or ()) == plan_export_headers(plan_ws, include_diagnosis=True)
    plan_rows = list(plan_reader_csv)
    b1_plan_rows = [row for row in plan_rows if row["批次编号"] == "B1"]
    b2_plan_rows = [row for row in plan_rows if row["批次编号"] == "B2"]
    assert b1_plan_rows and b2_plan_rows
    assert b1_plan_rows[0]["超期概况"] == b1_plan_diag["summary"]
    assert b1_plan_rows[0]["已确认情况与可能线索"] == b1_plan_diag["explanation"]
    assert b1_plan_rows[0]["建议先核对"] == b1_plan_diag["suggestion"]
    assert all(row["超期概况"] == "" for row in b2_plan_rows)

    # 报表路由返回超期诊断
    rep_app = Flask("suite-a-diag-reports")
    install_wall_clock(rep_app, lambda: datetime(2026, 9, 10, 12, 0))
    rep_app.config.update(TESTING=True, SECRET_KEY="suite-a-diag-reports")
    bp = Blueprint("suite_a_diag_reports", __name__)
    register_report_routes(bp)
    rep_app.register_blueprint(bp)

    @rep_app.before_request
    def _bind_rep_db():
        g.db = case.conn

    rep_resp = rep_app.test_client().get("/api/workbench/v1/reports/overdue")
    assert rep_resp.status_code == 200, rep_resp.get_json()
    overdue_by_id = {row["batch_label"]: row for row in rep_resp.get_json()["data"]["rows"]}
    assert "B1" in overdue_by_id and "B3" in overdue_by_id and "B2" not in overdue_by_id
    _assert_public_diagnosis(
        overdue_by_id["B1"]["delay_diagnosis"], expected_kind="planned_overdue", expected_basis="official_archive"
    )
    _assert_public_diagnosis(
        overdue_by_id["B3"]["delay_diagnosis"], expected_kind="unscheduled_overdue", expected_basis="report_live"
    )

    # 4. 补齐现场 B3 物料后，回看 V1 暂缓快照仍保持发布时记录的 deferred 状态
    case.conn.execute(
        "UPDATE BatchMaterials SET available_micro=10000000, available_rem=0, available_den=1, ready_status='yes' WHERE batch_id='B3'"
    )
    case.conn.commit()
    with plan_svc.read_snapshot() as rscope:
        plan_load_after = plan_svc.workspace(rscope, PlanReadScope(v1["plan_ref"]))
    plan_ws_after = plan_load_after.project()
    after_by_ref = {row["batch_ref"]: row for row in plan_ws_after["projections"]["delivery_risks"]["items"]}
    assert after_by_ref[b3_ref]["completion_state"] == "deferred"


def test_workbench_host_initial_plan_ref_and_query_boundaries(app_client) -> None:
    plan_ref = new_ref()
    boot = boot_payload(app_client.get(f"/workbench?view=gantt&plan_ref={plan_ref}"))
    assert boot["view"] == "gantt"
    assert boot["initial_plan_ref"] == plan_ref
    assert "navigation" not in boot

    plain = boot_payload(app_client.get("/workbench?view=gantt"))
    assert plain["initial_plan_ref"] is None

    for bad_url in (
        f"/workbench?view=analysis&plan_ref={plan_ref}",
        "/workbench?view=gantt&plan_ref=not-a-valid-ref",
        "/workbench?view=gantt&plan_ref=",
        f"/workbench?view=gantt&plan_ref={plan_ref}&plan_ref={plan_ref}",
        "/workbench?view=gantt&view=dashboard",
        "/workbench/trial?view=gantt",
        '/workbench?view=gantt&nav={"version":1,"view":"gantt","context":{}}',
    ):
        resp = app_client.get(bad_url)
        assert resp.status_code == 400, (bad_url, resp.status_code)

    assert app_client.get("/workbench?view=no_such_view").status_code == 404

    for maint_url in ("/workbench?reference=deadbeef", "/workbench?download=diagnostic"):
        maint = app_client.get(maint_url)
        assert maint.status_code == 400
        assert "维护已结束" in maint.get_data(as_text=True)


def test_rr01_held_without_presets_excluded_from_auto_assign_and_missing_resource(diag_case):
    """RR01：已按正式计划保留且无阻断的行，即使 BatchOperations 缺预设人机，也不计入待自动分配/缺资源且剥除公开缺资源提示；
    但若该保留行本身带阻断（例如停机冲突），仍落入 blocked_tasks 且不计入 ready_tasks。"""
    case = diag_case
    case.batch("B2", due_date="2026-09-25")
    case.operation("B2", unit_us=HOUR_US)
    # 排产前 B1 工序本身无预设设备/人员，通过自动分配排入 V1 并正式采用后再钉死 B1
    case.conn.execute("UPDATE BatchOperations SET machine_id=NULL, operator_id=NULL WHERE batch_id='B1'")
    case.conn.commit()
    _, refs = compute(
        case,
        case.settings("B1", "B2", start_date="2026-09-09", missing_resource_policy="auto_assign"),
        key="rr01-v1-run-000001",
    )
    adopter = adoption_service(case.conn)
    p = adopter.preview(refs[0])
    assert p["validation"]["can_adopt"] is True
    adopter.adopt(refs[0], "rr01-v1-adopt-0001", INTENT)

    case.conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='B1'")
    case.conn.commit()

    evaluated_at = datetime(2026, 9, 9, 7, 30)
    data = project_preflight_public_data(
        PreflightService(case.conn).evaluate_input(
            case.settings("B1", "B2", start_date="2026-09-09", missing_resource_policy="auto_assign"),
            material_day=evaluated_at.date().isoformat(),
            evaluated_at=evaluated_at,
        )
    )
    b1_row = next(row for row in data["tasks"] if row["batch_id"] == "B1")
    assert b1_row["held"] is not None and b1_row["held"]["basis"] == "batch_pinned"
    assert b1_row["blocked"] is False
    assert b1_row["status"] != "protected"
    assert data["counts"]["held_tasks"] == 1
    assert data["counts"]["auto_assign_required"] == 0
    assert data["counts"]["missing_resource_tasks"] == 0
    assert data["counts"]["ready_tasks"] == 2
    assert data["counts"]["eligible_tasks"] == 2
    assert not any(
        item["code"]
        in {"machine_missing", "operator_missing", "operator_skill_missing", "machine_authorization_missing"}
        for item in b1_row["issues"]
    ), b1_row["issues"]

    # 给 B1 原安排时段加上设备停机 -> 保留行带阻断，必须落入 blocked_tasks 且不计入 ready_tasks
    case.conn.execute(
        "INSERT INTO MachineDowntimes(downtime_ref,machine_id,start_time,end_time,start_us,end_us,reason_code) "
        "VALUES (?,'M1',?,?,?,?, 'maintenance')",
        (
            new_ref(),
            "2026-09-09T08:00:00",
            "2026-09-09T12:00:00",
            datetime_to_us(datetime(2026, 9, 9, 8, 0)),
            datetime_to_us(datetime(2026, 9, 9, 12, 0)),
        ),
    )
    case.conn.commit()
    blocked_data = project_preflight_public_data(
        PreflightService(case.conn).evaluate_input(
            case.settings("B1", "B2", start_date="2026-09-09", missing_resource_policy="auto_assign"),
            material_day=evaluated_at.date().isoformat(),
            evaluated_at=evaluated_at,
        )
    )
    b1_blocked = next(row for row in blocked_data["tasks"] if row["batch_id"] == "B1")
    assert b1_blocked["blocked"] is True
    assert blocked_data["counts"]["blocked_tasks"] == 1
    assert blocked_data["counts"]["ready_tasks"] == 1
    assert blocked_data["counts"]["auto_assign_required"] == 0


def test_rr02_hard_retention_conflict_wording_and_blocked_adoption_warnings(diag_case):
    """RR02 + R1-A06：硬保留冲突文案明示「当前无法启动排产」及解除方式，软底盘保持 SOFT_KEEP_MESSAGE；
    严格齐套与按工序齐套在首检与运行确认预览（含 preview 追加原因）均按最终是否无法启动排产统一输出
    summary_title 与 message。"""
    case = diag_case
    case.batch("B2", due_date="2026-09-25")
    b2_op_id = case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    _, refs = compute(case, case.settings("B1", "B2", start_date="2026-09-09"), key="rr02-v1-run-000001")
    adopter = adoption_service(case.conn)
    p = adopter.preview(refs[0])
    assert p["validation"]["can_adopt"] is True
    adopter.adopt(refs[0], "rr02-v1-adopt-0001", INTENT)

    # 软底盘保持 SOFT_KEEP_MESSAGE
    soft_label = HeldSeedLabel(
        {
            "seed_source": BASELINE_FILL_SEED_SOURCE,
            "start_time": datetime(2026, 9, 9, 8, 0),
            "end_time": datetime(2026, 9, 9, 9, 0),
        },
        None,
    )
    assert soft_label.keep_message == SOFT_KEEP_MESSAGE
    assert soft_label.downtime_message == SOFT_KEEP_MESSAGE

    # 钉死 B1 并让 B1 原安排早于本次排产起日（起日硬冲突），同时给 V1 已排工序 B2 挂未到料钢材：
    # strict -> skipped_not_adoptable；stage -> official_deferred_not_adoptable
    case.conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='B1'")
    case.conn.commit()
    _attach_unarrived_steel(case, "B2", b2_op_id)

    expected_titles = {
        ("skipped_not_adoptable", True): "先处理无法启动排产的问题，再核对不符合暂缓条件的跳过工序",
        ("skipped_not_adoptable", False): "存在不符合暂缓条件的跳过工序，结果仅可查看、不能采用",
        ("official_deferred_not_adoptable", True): "先处理无法启动排产的问题，再核对上一版已排工序的等料暂缓",
        ("official_deferred_not_adoptable", False): "上一版正式计划已排工序本次等料暂缓，结果仅可查看、不能采用",
    }

    def assert_adoption_warning(warnings, code: str, *, blocked: bool):
        item = next(w for w in warnings if w["code"] == code)
        assert item["subject_kind"] == "batch"
        assert item["summary_title"] == expected_titles[(code, blocked)]
        if blocked:
            assert "先处理上述无法启动排产的问题后" in item["message"]
        else:
            assert "先处理上述无法启动排产的问题后" not in item["message"]
            assert "排出的结果只能查看、不能采用" in item["message"]

    evaluated_at = datetime(2026, 9, 10, 7, 30)
    blocked_strict_pf = project_preflight_public_data(
        PreflightService(case.conn).evaluate_input(
            case.settings("B1", "B2", start_date="2026-09-10", end_date="2026-09-15", material_strategy="strict"),
            material_day=evaluated_at.date().isoformat(),
            evaluated_at=evaluated_at,
        )
    )
    start_blocker = next(item for item in blocked_strict_pf["blockers"] if item["code"] == "locked_before_run_start")
    assert "当前无法启动排产" in start_blocker["message"]
    assert "先解除该批次钉死" in start_blocker["message"]
    assert "排出的方案都不能采用" not in start_blocker["message"]
    assert_adoption_warning(blocked_strict_pf["warnings"], "skipped_not_adoptable", blocked=True)

    blocked_stage_pf = project_preflight_public_data(
        PreflightService(case.conn).evaluate_input(
            case.settings("B1", "B2", start_date="2026-09-10", end_date="2026-09-15", material_strategy="stage"),
            material_day=evaluated_at.date().isoformat(),
            evaluated_at=evaluated_at,
        )
    )
    assert blocked_stage_pf["blockers"]
    assert_adoption_warning(blocked_stage_pf["warnings"], "official_deferred_not_adoptable", blocked=True)

    # 停机硬冲突同样明示「当前无法启动排产」
    case.conn.execute(
        "INSERT INTO MachineDowntimes(downtime_ref,machine_id,start_time,end_time,start_us,end_us,reason_code) "
        "VALUES (?,'M1',?,?,?,?, 'maintenance')",
        (
            new_ref(),
            "2026-09-09T08:00:00",
            "2026-09-09T12:00:00",
            datetime_to_us(datetime(2026, 9, 9, 8, 0)),
            datetime_to_us(datetime(2026, 9, 9, 12, 0)),
        ),
    )
    case.conn.commit()
    dt_pf = project_preflight_public_data(
        PreflightService(case.conn).evaluate_input(
            case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-15", material_strategy="strict"),
            material_day="2026-09-09",
            evaluated_at=datetime(2026, 9, 9, 7, 30),
        )
    )
    dt_blocker = next(item for item in dt_pf["blockers"] if item["code"] == "locked_downtime_conflict")
    assert "当前无法启动排产" in dt_blocker["message"]
    assert "先解除该批次钉死" in dt_blocker["message"]
    assert "排出的方案都不能采用" not in dt_blocker["message"]

    # 解除首检阻断后：strict 与 stage 在首检与已开通 preview 均走 blocked=False；
    # 在未开通 preview（追加 run_worker_not_connected）均统一切换为 blocked=True。
    case.conn.execute("DELETE FROM MachineDowntimes")
    case.conn.commit()
    preview_now = datetime(2026, 9, 9, 7, 30)
    for strategy, warn_code in (
        ("strict", "skipped_not_adoptable"),
        ("stage", "official_deferred_not_adoptable"),
    ):
        prepared = PreflightService(case.conn).evaluate_input(
            case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-15", material_strategy=strategy),
            material_day="2026-09-09",
            evaluated_at=preview_now,
        )
        unblocked_pf = project_preflight_public_data(prepared)
        assert not unblocked_pf["blockers"]
        assert_adoption_warning(unblocked_pf["warnings"], warn_code, blocked=False)

        token = issue_preflight_input_token(prepared)
        admitted_token = admit_preflight_input_token(token)
        svc_disabled = WorkbenchRunService(
            case.conn,
            integration_enabled=False,
            input_loader=load_preflight_input,
            input_resolver=evaluate_preflight_input,
            input_admitter=admit_preflight_input_token,
            clock=lambda: preview_now,
        )
        preview_blocked = svc_disabled.preview(admitted_token, now=preview_now)
        assert any(reason["code"] == "run_worker_not_connected" for reason in preview_blocked["blocked_reasons"])
        assert_adoption_warning(preview_blocked["warnings"], warn_code, blocked=True)

        svc_enabled = WorkbenchRunService(
            case.conn,
            integration_enabled=True,
            input_loader=load_preflight_input,
            input_resolver=evaluate_preflight_input,
            input_admitter=admit_preflight_input_token,
            clock=lambda: preview_now,
        )
        preview_ok = svc_enabled.preview(admitted_token, now=preview_now)
        assert preview_ok["capabilities"]["scheduling.run"] is True
        assert_adoption_warning(preview_ok["warnings"], warn_code, blocked=False)


def test_s10_continued_preflight_skips_calendar_without_fixed_successor_and_keeps_paused_successor(diag_case):
    """S10：续用检查（continued=True）无固定/暂停后道时不读取 5 张日历表；存在带首开的暂停后道时照常读日历并报出提醒。"""
    case = diag_case
    case.conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=? WHERE id=?", (HOUR_US, case.op_id))
    op2_id = case.operation("B1", seq=2, op_code="OP-2", unit_us=HOUR_US)
    case.conn.commit()

    evaluated_at = datetime(2026, 9, 9, 7, 30)
    admitted = admit_preflight_input(case.settings("B1", start_date="2026-09-09", end_date="2026-09-15"))

    # 1. 无固定后道的续用预检：不读取任何 5 张日历表
    svc = PreflightService(case.conn)
    with LivePreflightFacts.open(case.conn) as facts:
        loaded = svc.load(admitted, facts=facts, expected_scope=(None, ()))
    assert loaded.continued is True
    sql_log: List[str] = []
    case.conn.set_trace_callback(sql_log.append)
    try:
        prepared = evaluate_preflight(loaded, material_day="2026-09-09", evaluated_at=evaluated_at)
    finally:
        case.conn.set_trace_callback(None)
    assert not prepared.blockers
    for cal_table in CAPTURE_CALENDAR_TABLES:
        assert not any(cal_table in stmt for stmt in sql_log), (cal_table, sql_log)

    # 2. 发布 V1，通过真实报工+暂停服务给后道 OP-2 登记 08:30 首开并暂停（前道 OP-1 需 2h 最早 10:00 才完工）
    _, refs = compute(case, case.settings("B1", start_date="2026-09-09"), key="s10-v1-run-000001")
    adopter = adoption_service(case.conn)
    p = adopter.preview(refs[0])
    assert p["validation"]["can_adopt"] is True
    adopter.adopt(refs[0], "s10-v1-adopt-0001", INTENT)

    op2_task_ref = case.conn.execute("SELECT task_ref FROM Schedule WHERE op_id=? AND version=1", (op2_id,)).fetchone()[
        0
    ]
    op2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op2_id),)
    ).fetchone()[0]
    pause_now = datetime(2026, 9, 9, 8, 45)
    writer = WorkbenchProductionReportService(case.conn, clock=lambda: pause_now, actor_provider=lambda: "local-user")
    progress = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: pause_now, actor_provider=lambda: "local-user"
    )
    res_rep = writer.execute(
        "create",
        op2_task_ref,
        {
            "actual_start": "2026-09-09T08:30:00",
            "actual_end": "2026-09-09T08:45:00",
            "completed_quantity": 1,
            "effective_processing_hours": 0.25,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
            "remark": "",
            "expected_summary": {
                "task_ref": op2_task_ref,
                "execution_state": "unreported",
                "active_report_count": 0,
                "known_completed_quantity": 0,
                "unknown_quantity_count": 0,
                "open_pause_ref": None,
            },
        },
        request_key="s10-op2-report-0001",
    )
    assert res_rep["result"] == "committed", res_rep
    res_pause = progress.register_pause(
        op2_ref,
        {
            "task_ref": op2_task_ref,
            "execution_state": "partial",
            "previous_estimated_finish_at": None,
            "reason": "让急单",
            "declared_operator": "班长",
        },
        request_key="s10-op2-pause-0001",
    )
    assert res_pause["result"] == "committed", res_pause

    b1_ref = case.ref("batch", "B1")
    with LivePreflightFacts.open(case.conn) as facts:
        loaded_paused = svc.load(admitted, facts=facts, expected_scope=(1, (b1_ref,)))
    assert loaded_paused.continued is True
    prepared_paused = evaluate_preflight(
        loaded_paused, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 9, 0)
    )
    assert any(item["code"] == "predecessor_window_paused_successor_warning" for item in prepared_paused.notes), (
        prepared_paused.notes
    )
    assert any(
        item["code"] == "predecessor_window_paused_successor_warning"
        for item in public_warnings(prepared_paused, blocked=bool(prepared_paused.blockers))
    )


def test_rr11_has_reachable_internal_candidate_short_circuits_fixed_and_external():
    """RR11：全固定或全外协输入入口直接短路返回 False；有可达非固定自制行仍返回 True。"""
    pf_ops = [PfOp(1, 1, "a" * 48, "B1", None, ()), PfOp(2, 2, "b" * 48, "B1", None, (0,))]
    rows = [{"status": "eligible", "issues": []}, {"status": "eligible", "issues": []}]

    assert (
        _has_reachable_internal_candidate(pf_ops, rows, external=[False, False], fixed=[True, True], auto_assign=True)
        is False
    )
    assert (
        _has_reachable_internal_candidate(pf_ops, rows, external=[True, True], fixed=[False, False], auto_assign=True)
        is False
    )
    assert (
        _has_reachable_internal_candidate(pf_ops, rows, external=[False, False], fixed=[True, False], auto_assign=True)
        is True
    )


def test_preview_registry_lru_128_eviction_and_seal_and_clear():
    """PreviewRegistry 严格按 128 槽 LRU 淘汰，resolve 刷新热点，seal_and_clear 清空且封禁后续注册。"""
    assert MAX_PREVIEW_SLOTS == 128
    registry = PreviewRegistry()
    tokens = [
        registry.register(PreviewRecord("test-scope", ("id", idx), {"idx": idx}, f"digest-{idx}"))
        for idx in range(MAX_PREVIEW_SLOTS)
    ]
    # Touch oldest token (0) so token (1) becomes the LRU victim.
    assert registry.resolve("test-scope", tokens[0], stale_message="stale").normalized_input == {"idx": 0}
    extra = registry.register(PreviewRecord("test-scope", ("id", 128), {"idx": 128}, "digest-128"))

    assert registry.resolve("test-scope", tokens[0], stale_message="stale").normalized_input == {"idx": 0}
    assert registry.resolve("test-scope", extra, stale_message="stale").normalized_input == {"idx": 128}
    with pytest.raises(WorkbenchCommandRejected) as evicted:
        registry.resolve("test-scope", tokens[1], stale_message="stale")
    assert evicted.value.code == "stale_write" and evicted.value.status == 409

    registry.seal_and_clear()
    with pytest.raises(WorkbenchCommandRejected) as cleared:
        registry.resolve("test-scope", extra, stale_message="stale")
    assert cleared.value.code == "stale_write" and cleared.value.status == 409
    with pytest.raises(WorkbenchCommandRejected) as sealed:
        registry.register(PreviewRecord("test-scope", ("id", 129), {"idx": 129}, "digest-129"))
    assert sealed.value.code == "maintenance_active" and sealed.value.status == 503
