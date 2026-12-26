"""排产预检、沿用保留安排、五大载体超期诊断端到端与暂缓待料快照隔离高杠杆套件。"""

from __future__ import annotations

import csv
import io
import logging
import re
import shutil
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any, Mapping, Optional

import pytest
from flask import Blueprint, Flask, g
from openpyxl import load_workbook

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_plan_scope import PlanReadScope
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.models.workbench_terms import DELAY_DIAGNOSIS_EXPORT_HEADERS
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.system_journal import system_journal_directory
from core.services.workbench.plan.export import export_headers as plan_export_headers
from core.services.workbench.plan.export import write_plan_export
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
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
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_result import project_preflight_public_data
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
from web.public_token_registry import resolve_public_token
from web.routes.workbench.navigation_metadata import NAVIGATION_RULES
from web.routes.workbench.preflight import INPUT_SCOPE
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
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day="2026-09-09"), command=True, mode="single_instance", target_ref=batch_ref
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
                            "material_ref": case.ref("material", "STEEL"),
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
    assert first["write_context"]["capabilities"]["scheduling.run"] is False

    second = checked(pf)
    assert second["input_ref"] != first["input_ref"]
    with pf.application.app_context():
        b1 = resolve_public_token(INPUT_SCOPE, first["input_ref"], message="missing", field="input_ref")
        b2 = resolve_public_token(INPUT_SCOPE, second["input_ref"], message="missing", field="input_ref")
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
    adopter.adopt(refs[0], p["write_context"]["write_token"], "suite-held-v1-adopt-01", INTENT)
    case.conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='B1'")
    case.conn.commit()

    pf_b2 = project_preflight_public_data(
        PreflightService(case.conn).evaluate_input(
            case.settings("B2", start_date="2026-09-09"),
            material_day=date.today().isoformat(),
            evaluated_at=datetime(2026, 9, 9, 7, 30),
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

    snap = {"snapshot_ref": "s" * 32, "as_of": "2026-09-09T08:00:00"}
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
        bind_snapshot=lambda _s, state: state,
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
    v1 = adopter.adopt(cand_ref, prev["write_context"]["write_token"], "suite-diag-adopt-0001", INTENT)["data"][
        "official_plan"
    ]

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
    case.conn.execute("UPDATE BatchMaterials SET available_qty=10, ready_status='yes' WHERE batch_id='B3'")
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
