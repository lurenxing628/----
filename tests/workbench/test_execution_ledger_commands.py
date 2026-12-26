"""Atomic receipts, original-intent replay, correction history and dry-run batches."""

import csv
import sqlite3
from io import BytesIO, StringIO

import openpyxl
import pytest
from flask import Blueprint

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_calibration import CalibrationQuery
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.calibration.service import WorkbenchCalibrationService, suggestion_detail
from core.services.workbench.dashboard.execution import actual
from core.services.workbench.dashboard.facts import DashboardFacts
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository, summarize_field_matches
from tests.workbench.wb_catalog_support import LEDGER_END as END
from tests.workbench.wb_catalog_support import LEDGER_START as START
from tests.workbench.wb_catalog_support import NOW, all_rows, publish_official_plan
from tests.workbench.wb_catalog_support import ledger_case as ledger_fixture  # noqa: F401
from tests.workbench.wb_ledger_support import FieldAPI, calibration, instance_for
from tests.workbench.wb_ledger_support import create_lineage_copy as create
from tests.workbench.wb_ledger_support import field_success as success
from tests.workbench.wb_ledger_support import lineage_case as lineage_fixture  # noqa: F401
from web.routes.workbench.calibration import register_calibration_routes
from web.routes.workbench.reports import register_report_routes


def _load_actual_item(conn, task_ref):
    dashboard = WorkbenchDashboardService(conn)
    with dashboard.read_snapshot():
        facts = DashboardFacts(conn, NOW)
        facts.load_plan_item({"category": "actual", "task_ref": task_ref})
    (item,) = actual(facts)
    return item


def test_correct_keeps_stable_number_and_every_original_value(ledger_case):
    case = ledger_case
    task = case.task(1, case.op_id)
    saved = case.command("create", task, case.values(4, remark="original", declared_operator="initial-worker"))["data"][
        "rows"
    ][0]
    original = case.report_projection(saved["report_ref"])
    payload = {
        "completed_quantity": 6,
        "remark": "corrected",
        "original_revision_ref": original.revision_ref,
        "reason": "Checked counter",
        "declared_operator": "declared-foreman",
    }
    case.command("correct", original.report_ref, payload)
    result = case.report_projection(original.report_ref)
    assert result.report_no == original.report_no and result.report_ref == original.report_ref
    assert result.completed_quantity == 6
    history = case.report_history(original.report_ref)["correction_history"]
    assert history[0]["after"]["completed_quantity"] == 4
    assert history[0]["declared_operator"] == "initial-worker"
    assert history[1]["before"]["remark"] == "original"
    assert history[1]["reason"] == "Checked counter"
    assert history[1]["declared_operator"] == "declared-foreman"
    # 顶层始终保留首次登记归属，不随更正覆写。
    assert result.local_operator == "local-os-user" and result.declared_operator == "initial-worker"
    with pytest.raises(WorkbenchCommandRejected) as error:
        case.command("correct", original.report_ref, payload)
    assert error.value.code == "stale_write"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("actual_start", "２０２６-09-09T08:00:00"),
        ("actual_end", "2026-09-09T10:0０:00"),
        ("actual_start", "2026/09/09T08:00:00"),
        ("actual_start", "2026-09-09 08:30"),
        ("actual_end", "   "),
    ],
)
def test_invalid_report_times_are_rejected_before_writing(ledger_case, field, value):
    case = ledger_case
    before = all_rows(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as error:
        case.command("create", case.task(1, case.op_id), case.values(1, **{field: value}))
    assert (error.value.code, error.value.status, error.value.fields) == ("invalid_input", 422, (field,))
    assert all_rows(case.conn) == before


def test_new_report_without_actual_data_is_rejected(ledger_case):
    """表单新增至少要填一项实际数据，只写备注时 422 拒绝且零写入。"""
    case = ledger_case
    before = all_rows(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as error:
        case.command("create", case.task(1, case.op_id), {"remark": "只写了备注"})
    assert (error.value.code, error.value.status, str(error.value)) == (
        "invalid_input",
        422,
        "报工至少要填一项实际数据。",
    )
    assert all_rows(case.conn) == before


@pytest.mark.parametrize(
    "extra",
    [
        {"source": "excel"},
        {"source": "manual"},
        {"report_no": "BG-CLIENT-0001"},
        {"source": "excel", "report_no": "BG-1"},
    ],
    ids=["source-excel", "source-manual", "report-no", "both"],
)
def test_public_json_create_rejects_client_source_and_report_no(ledger_case, extra):
    """契约 A.1 / M03：公开 JSON 新增严禁客户端自传 source 或 report_no，一律 400 拦截且零写入。"""
    case = ledger_case
    before = all_rows(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as error:
        case.command("create", case.task(1, case.op_id), {**case.values(1), **extra})
    assert (error.value.code, error.value.status) == ("invalid_input", 400)
    assert all_rows(case.conn) == before


def test_manual_new_report_with_only_an_actual_machine_is_accepted(ledger_case):
    """表单里的设备人员是现场明确选的，单填设备也算实际数据；只有 Excel 不认模板预填的设备人员。"""
    case = ledger_case
    machine = case.ref("machine", "M1")
    saved = case.command("create", case.task(1, case.op_id), {"actual_machine_ref": machine})["data"]["rows"][0]
    report = case.report_projection(saved["report_ref"])
    assert (report.actual_machine_ref, report.completed_quantity, report.actual_start) == (machine, None, None)


def test_correction_allows_late_finish_without_downstream_actuals_and_rejects_after_downstream_actual_start(
    ledger_case,
):
    """本版后建报工在后道零实际报工时更正晚于后道旧计划起点正常放行；后道录有实际开工后，与实际开工相等交接放行、晚于则 409 拦下并附带正式安排。"""
    case = ledger_case
    downstream = case.op("OP2", seq=2)
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
            {
                "op_id": downstream,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T11:00:00",
                "end_time": "2026-09-09T12:00:00",
            },
        ],
    )
    case.conn.commit()
    saved = case.command("create", case.task(2, case.op_id), case.values(10))["data"]["rows"][0]
    late_without_actuals = case.command(
        "correct",
        saved["report_ref"],
        {
            "original_revision_ref": saved["revision_ref"],
            "actual_end": "2026-09-09T11:30:00",
            "reason": "无后道实绩放行",
        },
    )
    assert late_without_actuals["result"] == "committed"

    restored = case.command(
        "correct",
        saved["report_ref"],
        {
            "original_revision_ref": late_without_actuals["data"]["rows"][0]["revision_ref"],
            "actual_end": END,
            "reason": "恢复原完工时刻",
        },
    )
    assert restored["result"] == "committed"
    case.command(
        "create",
        case.task(2, downstream),
        case.values(
            5, actual_start="2026-09-09T11:30:00", actual_end="2026-09-09T12:00:00", effective_processing_hours=0.5
        ),
    )

    touching = case.command(
        "correct",
        saved["report_ref"],
        {
            "original_revision_ref": restored["data"]["rows"][0]["revision_ref"],
            "actual_end": "2026-09-09T11:30:00",
            "reason": "与后道实际开工平接",
        },
    )
    assert touching["result"] == "committed"
    with pytest.raises(WorkbenchCommandRejected) as error:
        case.command(
            "correct",
            saved["report_ref"],
            {
                "original_revision_ref": touching["data"]["rows"][0]["revision_ref"],
                "actual_end": "2026-09-09T11:45:00",
                "reason": "晚于后道实际开工",
            },
        )
    assert error.value.code == "constraint_conflict"
    (conflict,) = error.value.conflicts
    assert (conflict["code"], conflict["operation_code"]) == ("downstream_time_conflict", "OP2")
    assert conflict["plan"] == {
        "plan_ref": case.plan_ref(2),
        "task_ref": case.task(2, downstream),
        "version": 2,
        "start": "2026-09-09T11:00:00",
        "end": "2026-09-09T12:00:00",
    }


def test_correct_remark_preserves_actual_operator_after_skills_stop_covering_the_work_type(ledger_case):
    case = ledger_case
    task = case.task(1, case.op_id)
    saved = case.command("create", task, case.values(4, remark="original"))["data"]["rows"][0]
    original = case.report_projection(saved["report_ref"])
    # 报工后人员改登记为只会铣削，当前资格已不覆盖车削；只改备注仍原样保留当时的实际人员。
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T2','Milling','internal')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T2')")
    case.conn.commit()
    payload = {"remark": "remark only", "original_revision_ref": original.revision_ref, "reason": "Add note"}
    outcome = case.command("correct", original.report_ref, payload)
    assert outcome["result"] == "committed"
    assert case.report_projection(original.report_ref).remark == "remark only"


def test_ledger_counts_and_quantities_are_typed_by_their_table_checks(ledger_case):
    """报工条数、修订次数与序号、完成数量是单条计数（整数，下限 0 或 1，至多 2**53-1）；已知完成数量是按条累加的合计，
    只要求非负整数。原来的 ``>= 0`` / ``> 0`` 放行文本与小数（数字 < 文本），现在列上的 CHECK 拦住。"""
    case = ledger_case
    case.plan(2, [case.op_id])
    saved = case.command("create", case.task(2, case.op_id), case.values(2))["data"]["rows"][0]
    report, op_ref = saved["report_ref"], saved["operation_ref"]

    def rejected(sql, *params):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            case.conn.execute(sql, params)

    for column in ("active_report_count", "unknown_quantity_count", "unknown_hour_count"):
        for value in (-1, 1.5, "x", 2**53):
            rejected("UPDATE OperationExecutionStates SET " + column + "=? WHERE operation_ref=?", value, op_ref)
        case.conn.execute(
            "UPDATE OperationExecutionStates SET " + column + "=? WHERE operation_ref=?", (2**53 - 1, op_ref)
        )
    for value in (-1, 1.5, "x"):
        rejected("UPDATE OperationExecutionStates SET known_completed_quantity=? WHERE operation_ref=?", value, op_ref)
    case.conn.execute(
        "UPDATE OperationExecutionStates SET known_completed_quantity=? WHERE operation_ref=?", (2**53, op_ref)
    )
    for value in (0, 1.5, "x", 2**53):
        rejected("UPDATE WorkbenchProductionReports SET revision_count=? WHERE report_ref=?", value, report)
    for value in (-1, 1.5, "x", 2**53):
        rejected("UPDATE WorkbenchProductionReports SET completed_quantity=? WHERE report_ref=?", value, report)
    for value in (None, 0, 2**53 - 1):
        case.conn.execute(
            "UPDATE WorkbenchProductionReports SET completed_quantity=? WHERE report_ref=?", (value, report)
        )
    for value in (0, 1.5, "bad-seq"):
        rejected(
            "INSERT INTO WorkbenchProductionReportRevisions(revision_ref, report_ref, sequence, previous_revision_ref, "
            "action, values_json, reason, local_operator, declared_operator, recorded_at, request_key, receipt_ref) "
            "VALUES (?, ?, ?, ?, 'correct', '{}', 'r', 'op', 'op', '2026-09-09T11:00:00', 'k', ?)",
            "b" * 48,
            report,
            value,
            saved["revision_ref"],
            "c" * 32,
        )
    case.conn.rollback()


_HOUR_PERIODS = (("2026-09-09T08:00:00", "2026-09-09T09:00:00"), ("2026-09-09T09:00:00", "2026-09-09T10:00:00"))


@pytest.mark.parametrize(
    ("reports", "total", "known", "unknown", "hour_reason"),
    [
        (((4, 0.1), (6, 0.2)), 0.3, 0.3, 0, None),
        ((), None, None, 0, "production_reports_missing"),
        (((4, 0.1), (6, None)), None, 0.1, 1, "processing_hours_unknown"),
        (((4, None), (6, None)), None, None, 2, "processing_hours_unknown"),
    ],
    ids=["complete", "empty", "partly_unknown", "all_unknown"],
)
def test_field_report_calibration_and_dashboard_hours_share_exact_totals(
    lineage_case, reports, total, known, unknown, hour_reason
):
    """同一道工序的报工经四个出口：0.1+0.2 精确为 0.3；空集与未知工时都不当 0，合计只在全部已知时给出。"""
    case = lineage_case
    op_id = create(case, "HOURS-001")
    case.plan(2, [op_id])
    task = case.task(2, op_id)
    for (quantity, hours), (start, end) in zip(reports, _HOUR_PERIODS):
        created = case.command(
            "create", task, case.values(quantity, effective_processing_hours=hours, actual_start=start, actual_end=end)
        )
        assert created["result"] == "committed"
    operation_ref = case.conn.execute("SELECT operation_ref FROM Schedule WHERE task_ref = ?", (task,)).fetchone()[0]

    field_matches = WorkbenchFieldQueryRepository(case.conn).field_page_matches(
        2, {}, finish_bounds_us=None, range_bounds_us=None, archived=False
    )
    field, _, _ = summarize_field_matches(field_matches, selected_state=None)
    assert (
        field["effective_processing_hours"],
        field["known_effective_processing_hours"],
        field["unknown_hour_reports"],
    ) == (total, known, unknown)

    api = FieldAPI(case)
    report_routes = Blueprint("hour_exit_reports", __name__)
    register_report_routes(report_routes)
    api.app.register_blueprint(report_routes)
    report = success(api.client.get("/api/workbench/v1/analytics", query_string={"topic": "records"}))["data"][
        "summary"
    ]
    assert (
        report["effective_processing_hours"],
        report["known_effective_processing_hours"],
        report["unknown_hour_events"],
    ) == (total, known, unknown)

    cal_svc = WorkbenchCalibrationService(case.conn)
    cal_eval = calibration(case)
    with cal_svc.read_snapshot() as cal_scope:
        cal_detail = cal_svc.read_detail(
            cal_scope,
            CalibrationQuery(),
            cal_eval.rows[0].template_operation_ref,
            bind_snapshot=lambda _c: {"snapshot_ref": "s", "as_of": NOW.isoformat(timespec="seconds")},
        )
    sample = next(
        item
        for item in suggestion_detail(cal_detail, CalibrationQuery(), as_of=NOW)["samples"]
        if item["sample_ref"] == operation_ref
    )
    assert sample["effective_processing_hours"] == total
    reasons = {row["code"] for row in sample["exclusion_reasons"]}
    assert reasons & {"production_reports_missing", "processing_hours_unknown"} == (
        {hour_reason} if hour_reason else set()
    )

    item = _load_actual_item(case.conn, task)
    assert item["source"]["operation_ref"] == operation_ref
    assert item["source"]["hours"]["effective_processing_hours"] == total


def test_external_reports_without_hours_complete_the_operation_and_count_no_pending_hours_on_any_exit(lineage_case):
    """外协完整只看起止与数量：两次回厂各报一条、不填有效工时，数量达标即完工，台账汇总与读侧四态一致；
    现场汇总、复盘、校准与值班台都只按自制工序算工时，外协不算待补。"""
    case = lineage_case
    conn = case.conn
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
        conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
        conn.execute(
            "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
            "VALUES ('EG1','P1',2,2,'separate',NULL,'S1')"
        )
        conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,ext_us) "
            "VALUES ('P1',2,'EXT','Heat treatment','external','S1','EG1',172800000000)"
        )
    internal_id = create(case, "HOURS-EXT-001")
    external_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='HOURS-EXT-001' AND seq=2").fetchone()[0]
    publish_official_plan(
        conn,
        2,
        [
            {
                "op_id": internal_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
            {
                "op_id": external_id,
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-11T10:00:00",
            },
        ],
    )
    conn.commit()
    case.command("create", case.task(2, internal_id), case.values(10, effective_processing_hours=1.5))
    for quantity, start, end in (
        (4, "2026-09-09T10:00:00", "2026-09-09T12:00:00"),
        (6, "2026-09-09T13:00:00", "2026-09-09T14:00:00"),
    ):
        created = case.command(
            "create",
            case.task(2, external_id),
            {"actual_start": start, "actual_end": end, "completed_quantity": quantity},
        )
        assert created["result"] == "committed"
    external_ref = instance_for(case, external_id)["operation_ref"]

    state = conn.execute("SELECT * FROM OperationExecutionStates WHERE operation_ref=?", (external_ref,)).fetchone()
    assert (state["external_complete_flag"], state["internal_complete_flag"], state["unknown_hour_count"]) == (1, 0, 2)
    projection = case.task_projection(case.task(2, external_id))
    assert (projection.execution_state, projection.records_complete, projection.data_quality) == (
        "complete",
        True,
        "complete",
    )

    field_matches = WorkbenchFieldQueryRepository(conn).field_page_matches(
        2, {}, finish_bounds_us=None, range_bounds_us=None, archived=False
    )
    field, _, _ = summarize_field_matches(field_matches, selected_state=None)
    assert (field["state_counts"]["complete"], field["reports"]) == (2, 3)
    assert (
        field["effective_processing_hours"],
        field["known_effective_processing_hours"],
        field["unknown_hour_reports"],
    ) == (1.5, 1.5, 0)

    api = FieldAPI(case)
    report_routes = Blueprint("external_hour_exit_reports", __name__)
    register_report_routes(report_routes)
    api.app.register_blueprint(report_routes)
    report = success(api.client.get("/api/workbench/v1/analytics", query_string={"topic": "records"}))["data"][
        "summary"
    ]
    assert (report["production_reports"], report["effective_processing_hours"], report["unknown_hour_events"]) == (
        3,
        1.5,
        0,
    )
    delivery = success(api.client.get("/api/workbench/v1/analytics"))["data"]
    (external_row,) = [row for row in delivery["rows"] if row["operation_ref"] == external_ref]
    assert (external_row["effective_processing_hours"], external_row["unknown_hour_events"]) == (None, 0)

    cal_svc = WorkbenchCalibrationService(conn)
    cal_eval = calibration(case)
    ext_suggestion = next(row for row in cal_eval.rows if row.source == "external")
    with cal_svc.read_snapshot() as cal_scope:
        cal_detail = cal_svc.read_detail(
            cal_scope,
            CalibrationQuery(),
            ext_suggestion.template_operation_ref,
            bind_snapshot=lambda _c: {"snapshot_ref": "s", "as_of": NOW.isoformat(timespec="seconds")},
        )
    sample = next(
        item
        for item in suggestion_detail(cal_detail, CalibrationQuery(), as_of=NOW)["samples"]
        if item["sample_ref"] == external_ref
    )
    assert "processing_hours_unknown" not in {row["code"] for row in sample["exclusion_reasons"]}

    item = _load_actual_item(conn, case.task(2, external_id))
    assert item["source"]["operation_ref"] == external_ref
    assert item["source"]["hours"]["effective_processing_hours"] is None


def test_excel_file_import_with_voided_report_no_is_rejected(ledger_case):
    """真实 XLSX 模板预配号导入并撤销后，用同一份（及改备注后的）XLSX 再上传预检稳定按已撤销单号拒绝。"""
    from core.services.workbench.execution.field_report_files_codec import decode_reports, encode_reports

    case = ledger_case
    api = FieldAPI(case)
    reading = api.read()
    tpl = api.client.post(
        "/api/workbench/v1/execution/files/template",
        json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]},
    )
    assert tpl.status_code == 200
    [tpl_row] = [r["values"] for r in decode_reports(tpl.data, parsed_times={})]
    assert str(tpl_row["report_no"]).startswith("BG-T-")

    base_row = {
        **tpl_row,
        "planned_machine_label": "M1",
        "planned_operator_label": "O1",
        "completed_quantity": 2,
        "actual_start": "2026-09-09 08:00:00",
        "actual_end": "2026-09-09 09:00:00",
        "effective_processing_hours": 1.0,
        "machine_label": "M1",
        "operator_label": "O1",
        "remark": "初始导入",
    }
    first_bytes = encode_reports([base_row], summaries=(), metadata=())
    first_preview = success(api.upload(first_bytes))
    assert first_preview["data"]["can_confirm"] is True
    confirmed = success(
        api.client.post("/api/workbench/v1/execution/files/confirm", json=api.confirm_body(first_preview))
    )
    assert confirmed["result"] == "committed"

    detail = api.task()
    (created_report,) = detail["execution"]["reports"]
    assert created_report["report_no"] == tpl_row["report_no"]
    void_payload = {
        "original_revision_ref": created_report["revision_ref"],
        "reason": "误录撤销",
        "declared_operator": "张三",
    }
    vp = success(
        api.client.post(
            f"/api/workbench/v1/execution/reports/{created_report['report_ref']}/void-preview",
            json={"input": void_payload},
        )
    )
    assert vp["data"]["can_confirm"] is True
    vd = success(
        api.client.post(
            f"/api/workbench/v1/execution/reports/{created_report['report_ref']}/void",
            json=api.body(vp["data"]["write_context"], void_payload),
        )
    )
    assert vd["result"] == "committed"

    for content in (first_bytes, encode_reports([{**base_row, "remark": "改备注重提"}], summaries=(), metadata=())):
        re_preview = success(api.upload(content))["data"]
        assert re_preview["can_confirm"] is False
        assert re_preview["rows"][0]["result"] == "rejected"
        assert any(err["code"] == "report_voided" for err in re_preview["rows"][0]["errors"])


def test_field_summary_hours_follow_selected_state_and_report_applicability_on_current_and_archived_plans(lineage_case):
    """hrs-1 & hrs-2：现场汇总工时指标、已知小计、待补条数与工时适用性同所选状态范围一致（当前版与归档版共用），
    状态按钮计数保持全范围；严格区分空范围、有自制未报工与纯外协；列表与详情任务/有效报工/已撤销报工均交出适用性。"""
    case = lineage_case
    conn = case.conn
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
        conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
        conn.execute(
            "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
            "VALUES ('EG1','P1',2,2,'separate',NULL,'S1')"
        )
        conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,ext_us) "
            "VALUES ('P1',2,'EXT','Heat treatment','external','S1','EG1',172800000000)"
        )
    b1_internal = create(case, "HRS-SCOPE-01")
    b1_external = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='HRS-SCOPE-01' AND seq=2").fetchone()[0]
    b2_internal = create(case, "HRS-SCOPE-02")
    b2_external = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='HRS-SCOPE-02' AND seq=2").fetchone()[0]
    publish_official_plan(
        conn,
        2,
        [
            {
                "op_id": b1_internal,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
            {
                "op_id": b1_external,
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-10T10:00:00",
            },
            {
                "op_id": b2_internal,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T12:00:00",
            },
            {
                "op_id": b2_external,
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T12:00:00",
                "end_time": "2026-09-10T12:00:00",
            },
        ],
    )
    # 再发布 v3 作为当前正式计划，使 v2 成为历史归档版，验证两套范围共用同一口径。
    publish_official_plan(
        conn,
        3,
        [
            {
                "op_id": b1_internal,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
            {
                "op_id": b1_external,
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-10T10:00:00",
            },
            {
                "op_id": b2_internal,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T12:00:00",
            },
            {
                "op_id": b2_external,
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T12:00:00",
                "end_time": "2026-09-10T12:00:00",
            },
        ],
    )
    conn.commit()
    # b1_internal：自制已完工 10 件、1.5h；b2_internal：自制部分完成 4 件、工时未填；
    # b1_external：外协已完工 10 件（另有一笔撤销记录）；b2_external：外协待报工。
    assert (
        case.command("create", case.task(3, b1_internal), case.values(10, effective_processing_hours=1.5))["result"]
        == "committed"
    )
    assert (
        case.command(
            "create",
            case.task(3, b2_internal),
            case.values(
                4, effective_processing_hours=None, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T11:00:00"
            ),
        )["result"]
        == "committed"
    )
    ext_void_target = case.command(
        "create",
        case.task(3, b1_external),
        {"actual_start": "2026-09-09T10:00:00", "actual_end": "2026-09-09T11:00:00", "completed_quantity": 2},
    )["data"]["rows"][0]
    assert (
        case.command(
            "report_void",
            ext_void_target["report_ref"],
            {
                "original_revision_ref": ext_void_target["revision_ref"],
                "reason": "重录外协",
                "declared_operator": "张三",
            },
        )["result"]
        == "committed"
    )
    assert (
        case.command(
            "create",
            case.task(3, b1_external),
            {"actual_start": "2026-09-09T10:00:00", "actual_end": "2026-09-09T12:00:00", "completed_quantity": 10},
        )["result"]
        == "committed"
    )

    api = FieldAPI(case)
    v2_ref = conn.execute("SELECT plan_ref FROM ScheduleHistory WHERE version=2").fetchone()[0]
    v3_ref = conn.execute("SELECT plan_ref FROM ScheduleHistory WHERE version=3").fetchone()[0]

    for plan_ref in (v3_ref, v2_ref):
        # 全范围：1 自制完工 1.5h + 1 外协完工 + 1 自制部分缺工时 + 1 外协待报工
        all_resp = success(api.client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref}))
        s_all = all_resp["data"]["summary"]
        assert s_all["state_counts"] == {"unreported": 1, "started": 0, "partial": 1, "complete": 2}
        assert s_all["state_scope_tasks"] == 4
        assert (
            s_all["tasks"],
            s_all["effective_processing_hours"],
            s_all["known_effective_processing_hours"],
            s_all["unknown_hour_reports"],
            s_all["processing_hours_applicable"],
        ) == (4, None, 1.5, 1, True)

        # 筛“已完工”：仅含自制 1.5h + 外协，待补变为 0、累计 1.5h；状态按钮保持全范围
        s_complete = success(
            api.client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref, "state": "complete"})
        )["data"]["summary"]
        assert s_complete["state_counts"] == {"unreported": 1, "started": 0, "partial": 1, "complete": 2}
        assert s_complete["state_scope_tasks"] == 4
        assert (
            s_complete["tasks"],
            s_complete["effective_processing_hours"],
            s_complete["known_effective_processing_hours"],
            s_complete["unknown_hour_reports"],
            s_complete["processing_hours_applicable"],
        ) == (2, 1.5, 1.5, 0, True)

        # 筛“部分完成”：仅含自制缺工时，已知小计变为 None，不再串入已完工的 1.5h
        s_partial = success(
            api.client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref, "state": "partial"})
        )["data"]["summary"]
        assert (
            s_partial["tasks"],
            s_partial["effective_processing_hours"],
            s_partial["known_effective_processing_hours"],
            s_partial["unknown_hour_reports"],
            s_partial["processing_hours_applicable"],
        ) == (1, None, None, 1, True)

        # 筛“待报工”：仅含外协工序，纯外协范围 -> processing_hours_applicable=False
        s_unreported = success(
            api.client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref, "state": "unreported"})
        )["data"]["summary"]
        assert (
            s_unreported["tasks"],
            s_unreported["effective_processing_hours"],
            s_unreported["known_effective_processing_hours"],
            s_unreported["unknown_hour_reports"],
            s_unreported["processing_hours_applicable"],
        ) == (1, None, None, 0, False)

        # 筛“已开工”：0 工序空范围 -> processing_hours_applicable=None（不翻成不适用）
        s_empty = success(
            api.client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref, "state": "started"})
        )["data"]["summary"]
        assert (
            s_empty["tasks"],
            s_empty["effective_processing_hours"],
            s_empty["known_effective_processing_hours"],
            s_empty["unknown_hour_reports"],
            s_empty["processing_hours_applicable"],
        ) == (0, None, None, 0, None)

        # 仅搜外协工序：纯外协非空范围（含外协报工）-> processing_hours_applicable=False
        s_ext_only = success(
            api.client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref, "query": "Heat treatment"})
        )["data"]["summary"]
        assert (
            s_ext_only["tasks"],
            s_ext_only["reports"],
            s_ext_only["effective_processing_hours"],
            s_ext_only["unknown_hour_reports"],
            s_ext_only["processing_hours_applicable"],
        ) == (2, 1, None, 0, False)

    # 列表与详情里任务、有效报工、已撤销报工均带 processing_hours_applicable
    listing = success(api.client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": v3_ref}))
    snap = listing["meta"]["snapshot_ref"]
    tasks_by_ref = {row["task_ref"]: row for row in listing["data"]["tasks"]}
    ext_task_ref = case.task(3, b1_external)
    int_task_ref = case.task(3, b1_internal)
    assert tasks_by_ref[int_task_ref]["processing_hours_applicable"] is True
    assert all(r["processing_hours_applicable"] is True for r in tasks_by_ref[int_task_ref]["execution"]["reports"])
    assert tasks_by_ref[ext_task_ref]["processing_hours_applicable"] is False
    assert all(r["processing_hours_applicable"] is False for r in tasks_by_ref[ext_task_ref]["execution"]["reports"])

    ext_detail = success(
        api.client.post(
            f"/api/workbench/v1/execution/tasks/{ext_task_ref}", json={"plan_ref": v3_ref, "snapshot_ref": snap}
        )
    )["data"]["task"]
    assert ext_detail["processing_hours_applicable"] is False
    assert len(ext_detail["execution"]["reports"]) == 1
    assert ext_detail["execution"]["reports"][0]["processing_hours_applicable"] is False
    assert len(ext_detail["execution"]["voided_reports"]) == 1
    assert ext_detail["execution"]["voided_reports"][0]["report"]["processing_hours_applicable"] is False


def test_report_analytics_and_exports_mark_external_hours_not_applicable_and_distinguish_empty_and_unreported_internal(
    lineage_case,
):
    """hrs-2（复盘）：投影与导出统一按工序来源交出工时适用性；区分空范围、有自制未报工与纯外协；
    交付与逐次报工两专题的 CSV/XLSX（含摘要与完整更正历史）外协工时均写“不适用”。"""
    case = lineage_case
    conn = case.conn
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Plating','external')")
        conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
        conn.execute(
            "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
            "VALUES ('EG1','P1',2,2,'separate',NULL,'S1')"
        )
        conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,ext_us) "
            "VALUES ('P1',2,'EXT','Plating','external','S1','EG1',172800000000)"
        )
    internal_id = create(case, "HRS-REP-01")
    external_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='HRS-REP-01' AND seq=2").fetchone()[0]
    publish_official_plan(
        conn,
        2,
        [
            {
                "op_id": internal_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
            {
                "op_id": external_id,
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-10T10:00:00",
            },
        ],
    )
    conn.commit()
    # 自制未报工；外协报满 10 件后做一次更正（改备注），产生完整更正历史。
    created = case.command(
        "create",
        case.task(2, external_id),
        {
            "actual_start": "2026-09-09T10:00:00",
            "actual_end": "2026-09-09T12:00:00",
            "completed_quantity": 10,
            "remark": "初录",
        },
    )["data"]["rows"][0]
    assert (
        case.command(
            "correct",
            created["report_ref"],
            {
                "original_revision_ref": created["revision_ref"],
                "remark": "核对后备注",
                "reason": "补写回厂单号",
                "declared_operator": "张三",
            },
        )["result"]
        == "committed"
    )

    external_ref = instance_for(case, external_id)["operation_ref"]
    api = FieldAPI(case)
    bp = Blueprint("hrs_report_test", __name__)
    register_report_routes(bp)
    api.app.register_blueprint(bp)
    url = "/api/workbench/v1/analytics"

    # 1. 混合范围（自制未报工 + 外协已报工）：有自制工序 -> processing_hours_applicable=True（不误判为不适用）
    mixed = success(api.client.get(url))["data"]
    assert mixed["summary"]["processing_hours_applicable"] is True
    assert (mixed["summary"]["effective_processing_hours"], mixed["summary"]["unknown_hour_events"]) == (None, 0)
    by_ref = {row["operation_ref"]: row for row in mixed["rows"]}
    assert by_ref[external_ref]["processing_hours_applicable"] is False
    internal_ref = next(ref for ref in by_ref if ref != external_ref)
    assert by_ref[internal_ref]["processing_hours_applicable"] is True

    # 2. 仅筛自制未报工：processing_hours_applicable=True
    unreported = success(api.client.get(url, query_string={"focus": "unreported"}))["data"]
    assert unreported["summary"]["operations"] == 1
    assert unreported["summary"]["processing_hours_applicable"] is True

    # 3. 空范围（搜索无命中）：processing_hours_applicable=None
    empty = success(api.client.get(url, query_string={"query": "NO-SUCH-OP-XYZ"}))["data"]
    assert empty["summary"]["operations"] == 0
    assert empty["summary"]["processing_hours_applicable"] is None

    # 4. 纯外协筛选（query="Plating"）：summary 与明细、详情均 processing_hours_applicable=False
    ext_delivery_resp = success(api.client.get(url, query_string={"topic": "delivery", "query": "Plating"}))
    assert ext_delivery_resp["data"]["summary"]["processing_hours_applicable"] is False
    assert ext_delivery_resp["data"]["rows"][0]["processing_hours_applicable"] is False
    ext_records_resp = success(api.client.get(url, query_string={"topic": "records", "query": "Plating"}))
    assert ext_records_resp["data"]["summary"]["processing_hours_applicable"] is False
    assert ext_records_resp["data"]["rows"][0]["processing_hours_applicable"] is False
    detail_resp = success(
        api.client.get(
            f"{url}/operations/{external_ref}",
            query_string={
                "topic": "delivery",
                "query": "Plating",
                "snapshot_ref": ext_delivery_resp["meta"]["snapshot_ref"],
            },
        )
    )["data"]["detail"]
    assert detail_resp["operation"]["processing_hours_applicable"] is False
    assert detail_resp["records"][0]["processing_hours_applicable"] is False

    # 5. 导出“交付”“逐次报工”两专题 × CSV/XLSX
    def download(topic, fmt, snap, **extra):
        resp = api.client.get(
            url + "/export", query_string={"topic": topic, "format": fmt, "snapshot_ref": snap, **extra}
        )
        assert resp.status_code == 200, resp.get_json()
        return resp.data

    deliv_csv = list(
        csv.DictReader(
            StringIO(
                download("delivery", "csv", ext_delivery_resp["meta"]["snapshot_ref"], query="Plating").decode(
                    "utf-8-sig"
                )
            )
        )
    )
    assert len(deliv_csv) == 1
    assert (
        deliv_csv[0]["有效工时（小时）"],
        deliv_csv[0]["已知工时小计（小时）"],
        deliv_csv[0]["工时未知记录"],
    ) == ("不适用", "不适用", "0")

    deliv_wb = openpyxl.load_workbook(
        BytesIO(download("delivery", "xlsx", ext_delivery_resp["meta"]["snapshot_ref"], query="Plating"))
    )
    summary_map = {row[0]: row[1] for row in deliv_wb["范围与计算方式"].iter_rows(values_only=True) if row[0]}
    assert summary_map["有效工时（小时）"] == "不适用"
    assert summary_map["已知工时小计（小时）"] == "不适用"
    assert summary_map["工时未知记录（条）"] == 0
    deliv_headers = [cell.value for cell in deliv_wb["范围全部结果"][1]]
    deliv_row = dict(zip(deliv_headers, [cell.value for cell in deliv_wb["范围全部结果"][2]]))
    assert (deliv_row["有效工时（小时）"], deliv_row["已知工时小计（小时）"], deliv_row["工时未知记录"]) == (
        "不适用",
        "不适用",
        0,
    )

    rec_csv = list(
        csv.DictReader(
            StringIO(
                download("records", "csv", ext_records_resp["meta"]["snapshot_ref"], query="Plating").decode(
                    "utf-8-sig"
                )
            )
        )
    )
    assert len(rec_csv) == 1
    assert rec_csv[0]["有效工时（小时）"] == "不适用"
    assert "有效加工工时（小时）：不适用" in rec_csv[0]["完整更正记录"]
    assert "有效加工工时（小时）：不适用 → 不适用" in rec_csv[0]["完整更正记录"]
    assert "有效加工工时（小时）：未知" not in rec_csv[0]["完整更正记录"]

    rec_wb = openpyxl.load_workbook(
        BytesIO(download("records", "xlsx", ext_records_resp["meta"]["snapshot_ref"], query="Plating"))
    )
    rec_headers = [cell.value for cell in rec_wb["范围全部结果"][1]]
    rec_row = dict(zip(rec_headers, [cell.value for cell in rec_wb["范围全部结果"][2]]))
    assert rec_row["有效工时（小时）"] == "不适用"
    assert "有效加工工时（小时）：不适用" in rec_row["完整更正记录"]
    assert "有效加工工时（小时）：不适用 → 不适用" in rec_row["完整更正记录"]
    assert "有效加工工时（小时）：未知" not in rec_row["完整更正记录"]


def test_calibration_detail_and_dashboard_execution_expose_external_hours_applicability(lineage_case):
    """hrs-2（校准 & 值班台）：校准样本按实例真实来源交出 processing_hours_applicable（不从模板倒推未关联样本），
    其下每条报工同步带出；值班台外协晚完工 2 小时保留晚完工偏差并以 basis=not_currently_evaluated 表达工时不评估。"""
    case = lineage_case
    conn = case.conn
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Anodize','external')")
        conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
        conn.execute(
            "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
            "VALUES ('EG1','P1',2,2,'separate',NULL,'S1')"
        )
        conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,ext_us) "
            "VALUES ('P1',2,'EXT','Anodize','external','S1','EG1',172800000000)"
        )
    internal_id = create(case, "HRS-CAL-01")
    external_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='HRS-CAL-01' AND seq=2").fetchone()[0]
    # 另建一批带未关联（无模板溯源）外协工序的同零件批次，核对不从自制模板倒推适用性。
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('HRS-CAL-UNBOUND','P1',10)")
        unbound_external_id = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
            "VALUES ('HRS-CAL-UNBOUND_02','HRS-CAL-UNBOUND',2,'EXT','Anodize','external','S1',172800000000)"
        ).lastrowid
    publish_official_plan(
        conn,
        2,
        [
            {
                "op_id": internal_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
            {
                "op_id": external_id,
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T12:00:00",
            },
            {
                "op_id": unbound_external_id,
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T14:00:00",
                "end_time": "2026-09-09T16:00:00",
            },
        ],
    )
    conn.commit()
    # 自制完工 1.5h；外协晚完工 2 小时（计划 12:00，实际 14:00）；未关联外协也报完工。
    assert (
        case.command("create", case.task(2, internal_id), case.values(10, effective_processing_hours=1.5))["result"]
        == "committed"
    )
    assert (
        case.command(
            "create",
            case.task(2, external_id),
            {"actual_start": "2026-09-09T10:00:00", "actual_end": "2026-09-09T14:00:00", "completed_quantity": 10},
        )["result"]
        == "committed"
    )
    assert (
        case.command(
            "create",
            case.task(2, unbound_external_id),
            {"actual_start": "2026-09-09T14:00:00", "actual_end": "2026-09-09T15:00:00", "completed_quantity": 10},
        )["result"]
        == "committed"
    )

    internal_ref = instance_for(case, internal_id)["operation_ref"]
    external_ref = instance_for(case, external_id)["operation_ref"]
    unbound_external_ref = instance_for(case, unbound_external_id)["operation_ref"]

    api = FieldAPI(case)
    bp = Blueprint("hrs_calib_test", __name__)
    register_calibration_routes(bp)
    api.app.register_blueprint(bp)
    cal_list = success(api.client.get("/api/workbench/v1/calibration"))
    cal_snap = cal_list["meta"]["snapshot_ref"]
    int_tpl = next(row for row in cal_list["data"]["items"] if row["source"] == "internal")
    ext_tpl = next(row for row in cal_list["data"]["items"] if row["source"] == "external")

    # 自制模板详情：含自制样本（适用）+ 同零件未关联外协样本（不适用，证明不从模板倒推！）
    int_detail = success(
        api.client.get(
            f"/api/workbench/v1/calibration/{int_tpl['suggestion_ref']}", query_string={"snapshot_ref": cal_snap}
        )
    )["data"]["samples"]
    by_sample = {s["sample_ref"]: s for s in int_detail}
    assert by_sample[internal_ref]["processing_hours_applicable"] is True
    assert by_sample[internal_ref]["reports"][0]["processing_hours_applicable"] is True
    assert by_sample[unbound_external_ref]["template_operation_ref"] is None
    assert by_sample[unbound_external_ref]["processing_hours_applicable"] is False
    assert by_sample[unbound_external_ref]["reports"][0]["processing_hours_applicable"] is False

    # 外协模板详情：已关联但剔除的外协样本及报工均 processing_hours_applicable=False
    ext_detail = success(
        api.client.get(
            f"/api/workbench/v1/calibration/{ext_tpl['suggestion_ref']}", query_string={"snapshot_ref": cal_snap}
        )
    )["data"]["samples"]
    ext_sample = next(s for s in ext_detail if s["sample_ref"] == external_ref)
    assert ext_sample["processing_hours_applicable"] is False
    assert ext_sample["reports"][0]["processing_hours_applicable"] is False

    # 值班台执行偏差：外协晚完工 2 小时保留 finish_late 与 120 分钟偏差，hours.basis 为 not_currently_evaluated
    ext_item = _load_actual_item(conn, case.task(2, external_id))
    assert ext_item["source"]["operation_ref"] == external_ref
    assert ext_item["source"]["risk_codes"] == ["finish_late"]
    assert ext_item["source"]["finish_deviation_minutes"] == 120.0
    assert ext_item["source"]["hours"]["basis"] == "not_currently_evaluated"
    assert ext_item["source"]["hours"]["effective_processing_hours"] is None
    assert ext_item["source"]["hours"]["overrun"] is None


def test_dashboard_external_risk_summary_distinguishes_partial_incomplete_late_and_missing(ledger_case):
    """值班台执行风险以有效报工集合为唯一“有无报工”事实源：
    只填完成数量未填起止时间的报工归入数据缺口（绝不误报 feedback_pending/暂无报工记录），
    未到计划开工时间且零报工单列说明，外协正常部分报工/缺口/真零报工/按时/晚完工与自制对照分别准确。"""
    case = ledger_case
    conn = case.conn
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Anodize','external')")
        conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Vendor 1')")
        for bid, qty in (
            ("EXT-PARTIAL", 10),
            ("EXT-INCOMPLETE", 10),
            ("EXT-MISSING", 10),
            ("EXT-UPCOMING", 10),
            ("EXT-ONTIME", 10),
            ("EXT-LATE", 10),
            ("INT-PARTIAL", 10),
            ("INT-INCOMPLETE", 10),
        ):
            conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES (?,'P1',?)", (bid, qty))
        ext_ops = {}
        for bid in ("EXT-PARTIAL", "EXT-INCOMPLETE", "EXT-MISSING", "EXT-UPCOMING", "EXT-ONTIME", "EXT-LATE"):
            ext_ops[bid] = conn.execute(
                "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
                "VALUES (?, ?, 1, 'EXT', 'Anodize', 'external', 'S1', 172800000000)",
                (bid + "_01", bid),
            ).lastrowid
        int_partial_op = case.op("INT-PARTIAL_01", batch="INT-PARTIAL")
        int_incomplete_op = case.op("INT-INCOMPLETE_01", batch="INT-INCOMPLETE")
        conn.execute(
            "UPDATE BatchOperations SET unit_us = 3600000000 WHERE id IN (?, ?)", (int_partial_op, int_incomplete_op)
        )

    publish_official_plan(
        conn,
        2,
        [
            {
                "op_id": ext_ops["EXT-PARTIAL"],
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-10T18:00:00",
            },
            {
                "op_id": ext_ops["EXT-INCOMPLETE"],
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-10T18:00:00",
            },
            {
                "op_id": ext_ops["EXT-MISSING"],
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T12:00:00",
            },
            {
                "op_id": ext_ops["EXT-UPCOMING"],
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-11T08:00:00",
                "end_time": "2026-09-11T12:00:00",
            },
            {
                "op_id": ext_ops["EXT-ONTIME"],
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T12:00:00",
            },
            {
                "op_id": ext_ops["EXT-LATE"],
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T12:00:00",
            },
            {
                "op_id": int_partial_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-10T18:00:00",
            },
            {
                "op_id": int_incomplete_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-10T18:00:00",
            },
        ],
    )
    conn.commit()

    # 正常部分报工 4/10 件
    assert (
        case.command(
            "create",
            case.task(2, ext_ops["EXT-PARTIAL"]),
            {
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T10:00:00",
                "completed_quantity": 4,
            },
        )["result"]
        == "committed"
    )
    # 外协只填完成数量、不填起止时间 -> 有有效报工且 data_quality='incomplete'，绝不误报 feedback_pending
    assert (
        case.command(
            "create",
            case.task(2, ext_ops["EXT-INCOMPLETE"]),
            {
                "completed_quantity": 6,
            },
        )["result"]
        == "committed"
    )
    # 外协按时完工 10/10 件
    assert (
        case.command(
            "create",
            case.task(2, ext_ops["EXT-ONTIME"]),
            {
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T12:00:00",
                "completed_quantity": 10,
            },
        )["result"]
        == "committed"
    )
    # 外协晚完工 2 小时
    assert (
        case.command(
            "create",
            case.task(2, ext_ops["EXT-LATE"]),
            {
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T14:00:00",
                "completed_quantity": 10,
            },
        )["result"]
        == "committed"
    )
    # 对照：自制正常部分报工 4/10 件（工时未超定额）；自制只填完成数量不填起止时间
    assert (
        case.command("create", case.task(2, int_partial_op), case.values(4, effective_processing_hours=0.5))["result"]
        == "committed"
    )
    assert (
        case.command(
            "create",
            case.task(2, int_incomplete_op),
            {
                "completed_quantity": 4,
            },
        )["result"]
        == "committed"
    )

    all_op_ids = (*ext_ops.values(), int_partial_op, int_incomplete_op)
    by_batch = {
        item["source"]["batch_id"]: item
        for item in (_load_actual_item(conn, case.task(2, op_id)) for op_id in all_op_ids)
    }
    assert len(by_batch) == 8

    partial = by_batch["EXT-PARTIAL"]
    assert partial["risk"] == {
        "active": False,
        "code": "no_deviation",
        "message": "在制报工正常，目前未发现偏差。",
    }
    assert partial["source"]["data_quality"] == "complete"
    assert partial["source"]["hours"]["basis"] == "not_currently_evaluated"

    incomplete = by_batch["EXT-INCOMPLETE"]
    assert len(incomplete["source"]["report_refs"]) == 1
    assert incomplete["source"]["execution_state"] == "partial"
    assert incomplete["source"]["data_quality"] == "incomplete"
    assert incomplete["source"]["risk_codes"] == []
    assert incomplete["source"]["hours"]["basis"] == "not_currently_evaluated"
    assert incomplete["risk"] == {
        "active": None,
        "code": "execution_report_incomplete",
        "message": "存在未填齐的报工记录，部分偏差暂时无法完整核算。",
    }

    int_incomplete = by_batch["INT-INCOMPLETE"]
    assert len(int_incomplete["source"]["report_refs"]) == 1
    assert int_incomplete["source"]["execution_state"] == "partial"
    assert int_incomplete["source"]["data_quality"] == "incomplete"
    assert int_incomplete["source"]["risk_codes"] == []
    assert int_incomplete["risk"] == {
        "active": None,
        "code": "execution_report_incomplete",
        "message": "存在未填齐的报工记录，部分偏差暂时无法完整核算。",
    }

    missing = by_batch["EXT-MISSING"]
    assert missing["source"]["report_refs"] == []
    assert missing["source"]["risk_codes"] == ["feedback_pending"]
    assert missing["risk"] == {
        "active": True,
        "code": "feedback_pending",
        "message": "暂无报工记录。",
    }

    upcoming = by_batch["EXT-UPCOMING"]
    assert upcoming["source"]["report_refs"] == []
    assert upcoming["source"]["risk_codes"] == []
    assert upcoming["risk"] == {
        "active": False,
        "code": "no_deviation",
        "message": "尚未到计划开工时间，暂无报工记录。",
    }

    ontime = by_batch["EXT-ONTIME"]
    assert ontime["risk"] == {
        "active": False,
        "code": "no_deviation",
        "message": "已读取报工记录，这次检查没发现偏差。",
    }

    late = by_batch["EXT-LATE"]
    assert late["risk"] == {
        "active": True,
        "code": "finish_late",
        "message": "已确认完工，晚于计划完工时间超过 10 分钟。",
    }

    int_partial = by_batch["INT-PARTIAL"]
    assert int_partial["risk"] == {
        "active": False,
        "code": "no_deviation",
        "message": "在制报工正常，目前未发现偏差。",
    }


def _progress_basis_for_task(case, task_ref: str) -> dict:
    proj = case.task_projection(task_ref)
    return {
        "task_ref": task_ref,
        "execution_state": proj.execution_state,
        "previous_estimated_finish_at": proj.finish_estimate,
    }


def test_w1a_wip_continuation_cross_version_lifecycle_supplement_and_correction(ledger_case):
    """W1A 闭环 1：仅填开工 → 换版(wip_continuation) → 解绑人员设备授权后补完工(早于/等于/晚于预计) → v2 新增分次
    → 再更正 v1 原单退回 partial → 后道实际开工依赖冲突拦截 & 禁撤销唯一开工锚点 & 禁改原单开工时刻/人机。"""
    from datetime import datetime

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService

    case = ledger_case
    conn = case.conn
    op2 = case.op("OP2", seq=2)
    publish_official_plan(
        conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
            {
                "op_id": op2,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T11:30:00",
                "end_time": "2026-09-09T13:00:00",
            },
        ],
    )
    conn.commit()
    v1_task1 = case.task(2, case.op_id)
    op1_ref = conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")

    # 1) 旧版(v2) 仅填开工（开放原单），设预计完工 11:00
    r1 = case.command(
        "create",
        v1_task1,
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_machine_ref": m1_ref,
            "actual_operator_ref": o1_ref,
            "remark": "v1仅开工",
        },
    )["data"]["rows"][0]
    progress = WorkbenchExecutionProgressService(conn, clock=lambda: datetime(2026, 9, 9, 9, 0))
    eta = progress.set_finish_estimate(
        op1_ref,
        {
            **_progress_basis_for_task(case, v1_task1),
            "estimated_finish_at": "2026-09-09T11:00:00",
            "declared_operator": "调度员",
        },
        request_key="w1a-wip-eta-0001",
    )
    assert eta["result"] == "committed"

    # 2) 换版发布新版(v3)：OP1 作为 wip_continuation（08:00-11:00），OP2 安排 11:30-13:00
    publish_official_plan(
        conn,
        3,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
                "retention_reason": "wip_continuation",
            },
            {
                "op_id": op2,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T11:30:00",
                "end_time": "2026-09-09T13:00:00",
            },
        ],
    )
    # 开工后人员 O1 解绑 M1 授权（实体仍有效），验证 M01 补齐/更正终点与数量沿用登记时资格；
    # 同时验证 Schedule.continuation_report_ref 冻结了开放尾单，且删除全部老命令回执后跨版开放尾单仍能多轮更正。
    assert (
        conn.execute(
            "SELECT continuation_report_ref FROM Schedule WHERE version=3 AND op_id=?", (case.op_id,)
        ).fetchone()[0]
        == r1["report_ref"]
    )
    conn.execute("DELETE FROM WorkbenchCommandReceipts")
    conn.execute("DELETE FROM OperatorMachine WHERE operator_id='O1' AND machine_id='M1'")
    conn.commit()
    v2_task1 = case.task(3, case.op_id)
    v2_task2 = case.task(3, op2)

    # 3) 先误把 actual_end 也补成与开工相同的 08:00（qty=4, 工时留空）通过 → 立即更正为早于预计 10:00(6件, 2h)
    # → 更正等于预计(11:00, 10件) → 更正晚于预计(11:15, 10件)
    mis_s1 = case.command(
        "supplement",
        r1["report_ref"],
        {
            "original_revision_ref": r1["revision_ref"],
            "actual_end": "2026-09-09T08:00:00",
            "completed_quantity": 4,
            "reason": "误补与开工相同的完工时刻",
        },
    )["data"]["rows"][0]
    s1 = case.command(
        "correct",
        r1["report_ref"],
        {
            "original_revision_ref": mis_s1["revision_ref"],
            "actual_end": "2026-09-09T10:00:00",
            "completed_quantity": 6,
            "effective_processing_hours": 2.0,
            "reason": "修正误补完工并补早于预计完工",
        },
    )["data"]["rows"][0]
    assert case.task_projection(v2_task1).execution_state == "partial"

    c_eq = case.command(
        "correct",
        r1["report_ref"],
        {
            "original_revision_ref": s1["revision_ref"],
            "actual_end": "2026-09-09T11:00:00",
            "completed_quantity": 10,
            "effective_processing_hours": 3.0,
            "reason": "更正等于预计完工",
        },
    )["data"]["rows"][0]
    assert case.task_projection(v2_task1).execution_state == "complete"

    c_late = case.command(
        "correct",
        r1["report_ref"],
        {
            "original_revision_ref": c_eq["revision_ref"],
            "actual_end": "2026-09-09T11:15:00",
            "reason": "更正晚于预计完工",
        },
    )["data"]["rows"][0]
    assert case.report_projection(r1["report_ref"]).actual_end == "2026-09-09T11:15:00"

    # 4) 再更正 v1 原单改数量 10 → 6 退回 partial，在 v2 新增分次 4 件重新完工
    c_back = case.command(
        "correct",
        r1["report_ref"],
        {
            "original_revision_ref": c_late["revision_ref"],
            "completed_quantity": 6,
            "reason": "数量核减退回在制",
        },
    )["data"]["rows"][0]
    assert case.task_projection(v2_task1).execution_state == "partial"

    # 新增 v2 分次需要当前有效授权，给另一位合格人员或恢复 M1 授权用于 v2 新单
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator 2')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M1')")
    conn.commit()
    r2 = case.command(
        "create",
        v2_task1,
        {
            "actual_start": "2026-09-09T11:15:00",
            "actual_end": "2026-09-09T11:30:00",
            "completed_quantity": 4,
            "effective_processing_hours": 0.25,
            "actual_machine_ref": m1_ref,
            "actual_operator_ref": case.ref("operator", "O2"),
            "remark": "v2续补4件",
        },
    )["data"]["rows"][0]
    assert r2["report_ref"] != r1["report_ref"]
    assert case.task_projection(v2_task1).execution_state == "complete"

    # 5) 后道 OP2 录入实际开工前（且恢复 O1/M1 授权消除授权遮挡），验证禁改 v1 续占原单 actual_start 与禁撤销唯一开工锚点 r1
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
    conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as start_err:
        case.command(
            "correct",
            r1["report_ref"],
            {
                "original_revision_ref": c_back["revision_ref"],
                "actual_start": "2026-09-09T08:10:00",
                "reason": "篡改原开工时刻",
            },
        )
    assert start_err.value.code == "constraint_conflict"
    assert {c["code"] for c in start_err.value.conflicts} == {
        "adopted_execution_basis_changed",
        "adopted_actual_period_changed",
    }

    with pytest.raises(WorkbenchCommandRejected) as void_err:
        case.command(
            "report_void",
            r1["report_ref"],
            {
                "original_revision_ref": c_back["revision_ref"],
                "reason": "尝试撤销开工锚点",
                "declared_operator": "调度员",
            },
        )
    assert void_err.value.code == "constraint_conflict"
    assert {c["code"] for c in void_err.value.conflicts} == {
        "adopted_execution_basis_changed",
        "adopted_actual_period_changed",
        "adopted_actual_resource_changed",
    }

    # 6) 后道 OP2 录入实际开工 11:30；更正尾单 r2 终点到 11:45 越过后道实开 → 409 downstream_time_conflict
    r_op2 = case.command(
        "create",
        v2_task2,
        {
            "actual_start": "2026-09-09T11:30:00",
            "actual_end": "2026-09-09T12:00:00",
            "completed_quantity": 5,
            "effective_processing_hours": 0.5,
            "actual_machine_ref": m1_ref,
            "actual_operator_ref": case.ref("operator", "O2"),
            "remark": "后道开工",
        },
    )["data"]["rows"][0]
    with pytest.raises(WorkbenchCommandRejected) as downstream_err:
        case.command(
            "correct",
            r2["report_ref"],
            {
                "original_revision_ref": r2["revision_ref"],
                "actual_end": "2026-09-09T11:45:00",
                "reason": "越过后道实开",
            },
        )
    assert downstream_err.value.code == "constraint_conflict"
    assert any(c["code"] == "downstream_time_conflict" for c in downstream_err.value.conflicts)

    # 7) 先撤后道 OP2，再撤销 v3 新建分次 r2 并清空全部命令回执后，r1 全部多轮修订历史与 r2 撤销历史及各自 receipt_ref 仍完整读回
    from core.services.execution.ledger_reader import project_loaded_operation
    from core.services.execution.projection import history_view

    void_op2 = case.command(
        "report_void",
        r_op2["report_ref"],
        {
            "original_revision_ref": r_op2["revision_ref"],
            "reason": "先撤后道再验前道尾单回执自持",
            "declared_operator": "调度员",
        },
    )
    assert void_op2["result"] == "committed"
    void_r2 = case.command(
        "report_void",
        r2["report_ref"],
        {"original_revision_ref": r2["revision_ref"], "reason": "核销尾单验证回执自持", "declared_operator": "调度员"},
    )
    assert void_r2["result"] == "committed"
    conn.execute("DELETE FROM WorkbenchCommandReceipts")
    conn.commit()
    with case.ledger.read_snapshot() as scope:
        loaded = case.ledger.load(scope, [op1_ref], comparison_task_refs={op1_ref: v2_task1})
        view = history_view(project_loaded_operation(loaded, op1_ref), loaded["reports"][op1_ref], loaded["voids"])
    r1_hist = next(row for row in view["reports"] if row["report_ref"] == r1["report_ref"])["correction_history"]
    assert len(r1_hist) == 6 and all(len(entry["receipt_ref"]) == 32 for entry in r1_hist)
    (voided_r2,) = view["voided_reports"]
    assert voided_r2["report"]["report_ref"] == r2["report_ref"]
    assert len(voided_r2["report"]["correction_history"]) == 1
    assert len(voided_r2["report"]["correction_history"][0]["receipt_ref"]) == 32
    assert voided_r2["void_fact"]["receipt_ref"] == void_r2["receipt_ref"]


def test_w1a_pause_settlement_orthogonal_matrix_and_calibration_eligibility(lineage_case):
    """W1A 闭环 2（契约 C.1 11 格正交表）：覆盖暂停/复工/多复工单/撤销恢复暂停(含钉死拦截与 void-preview)/
    全撤取消全部有效暂停(含钉死放行)/重开仅报数量不复活旧暂停/完工具备校准资格/取消后暂停不遮挡前有效暂停/
    暂停态改暂停前旧单直接完工无条件关暂停为 completed。"""
    from datetime import datetime

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService

    case = lineage_case
    conn = case.conn
    op_a = create(case, "PAUSE-MTX-A")
    op_b = create(case, "PAUSE-MTX-B")
    op_c = create(case, "PAUSE-MTX-C")
    publish_official_plan(
        conn,
        2,
        [
            {"op_id": op_a, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
            {"op_id": op_b, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
            {"op_id": op_c, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
        ],
    )
    conn.commit()
    api = FieldAPI(case)
    ref_a = instance_for(case, op_a)["operation_ref"]
    ref_b = instance_for(case, op_b)["operation_ref"]
    ref_c = instance_for(case, op_c)["operation_ref"]
    task_a, task_b, task_c = case.task(2, op_a), case.task(2, op_b), case.task(2, op_c)
    progress = WorkbenchExecutionProgressService(conn, clock=lambda: datetime(2026, 9, 9, 9, 30))

    # --- 工序 A：暂停 → 双复工单 → 撤一留一保持关闭 → 设预计 → 钉死拦恢复暂停 → 解钉撤销最后复工单恢复暂停并清预计 → 全撤取消暂停(含钉死放行) → 仅报数量不复活 → 完工入校准 ---
    ra1 = case.command(
        "create",
        task_a,
        case.values(
            2, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1
        ),
    )["data"]["rows"][0]
    p_a1 = progress.register_pause(
        ref_a,
        {**_progress_basis_for_task(case, task_a), "reason": "让急单A1", "declared_operator": "班长"},
        request_key="w1a-mtx-a-pause-0001",
    )
    assert p_a1["result"] == "committed"
    # 两条复工报工（均 >= paused_at 09:30）
    ra2 = case.command(
        "create",
        task_a,
        case.values(
            2, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T10:30:00", effective_processing_hours=0.5
        ),
    )["data"]["rows"][0]
    ra3 = case.command(
        "create",
        task_a,
        case.values(
            2, actual_start="2026-09-09T11:00:00", actual_end="2026-09-09T11:30:00", effective_processing_hours=0.5
        ),
    )["data"]["rows"][0]
    assert case.task_projection(task_a).open_pause is None
    assert case.task_projection(task_a).has_effective_pause is True

    # 撤掉 ra3（仍有 ra2 >= paused_at）：保持暂停已关闭
    case.command(
        "report_void",
        ra3["report_ref"],
        {"original_revision_ref": ra3["revision_ref"], "reason": "撤第二复工单", "declared_operator": "班长"},
    )
    assert case.task_projection(task_a).open_pause is None

    # 设预计完工，再检查 void-preview 撤最后复工单 ra2：预览应展示恢复暂停且清空预计
    eta_a = progress.set_finish_estimate(
        ref_a,
        {
            **_progress_basis_for_task(case, task_a),
            "estimated_finish_at": "2026-09-09T16:00:00",
            "declared_operator": "班长",
        },
        request_key="w1a-mtx-a-eta-0001",
    )
    assert eta_a["result"] == "committed"
    vp_a = success(
        api.client.post(
            f"/api/workbench/v1/execution/reports/{ra2['report_ref']}/void-preview",
            json={
                "input": {
                    "original_revision_ref": ra2["revision_ref"],
                    "reason": "撤最后复工单",
                    "declared_operator": "班长",
                }
            },
        )
    )["data"]
    assert vp_a["before"]["open_pause"] is None and vp_a["after"]["open_pause"] is not None
    assert vp_a["before"]["finish_estimate"] == "2026-09-09T16:00:00" and vp_a["after"]["finish_estimate"] is None

    # 批次钉死时撤销最后复工单 ra2 恢复暂停：void-preview 必 409 拦截，且钉死前签出的旧票确认时 409 stale_write 拦截
    conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='PAUSE-MTX-A'")
    conn.commit()
    pinned_prev = api.client.post(
        f"/api/workbench/v1/execution/reports/{ra2['report_ref']}/void-preview",
        json={
            "input": {
                "original_revision_ref": ra2["revision_ref"],
                "reason": "钉死下撤复工",
                "declared_operator": "班长",
            }
        },
    )
    assert pinned_prev.status_code == 409 and pinned_prev.get_json()["error"]["code"] == "constraint_conflict"
    pinned_stale = api.client.post(
        f"/api/workbench/v1/execution/reports/{ra2['report_ref']}/void",
        json=api.body(
            vp_a["write_context"],
            {
                "original_revision_ref": ra2["revision_ref"],
                "reason": "撤最后复工单",
                "declared_operator": "班长",
            },
        ),
    )
    assert pinned_stale.status_code == 409 and pinned_stale.get_json()["error"]["code"] == "stale_write"

    # 解除钉死后撤销 ra2：恢复暂停且清预计
    conn.execute("UPDATE Batches SET pinned=0 WHERE batch_id='PAUSE-MTX-A'")
    conn.commit()
    case.command(
        "report_void",
        ra2["report_ref"],
        {"original_revision_ref": ra2["revision_ref"], "reason": "撤最后复工单", "declared_operator": "班长"},
    )
    proj_reopened = case.task_projection(task_a)
    assert proj_reopened.open_pause is not None and proj_reopened.finish_estimate is None

    # 再复工并设钉死，然后连续撤销全部报工退回 unreported：绝不被钉死误拦，且全部暂停转 cancelled、has_effective_pause=False
    ra4 = case.command(
        "create",
        task_a,
        case.values(
            2, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T10:30:00", effective_processing_hours=0.5
        ),
    )["data"]["rows"][0]
    case.command(
        "report_void",
        ra1["report_ref"],
        {"original_revision_ref": ra1["revision_ref"], "reason": "先撤首单", "declared_operator": "班长"},
    )
    conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='PAUSE-MTX-A'")
    conn.commit()
    vp_clear = success(
        api.client.post(
            f"/api/workbench/v1/execution/reports/{ra4['report_ref']}/void-preview",
            json={
                "input": {
                    "original_revision_ref": ra4["revision_ref"],
                    "reason": "全撤退回未报工",
                    "declared_operator": "班长",
                }
            },
        )
    )["data"]
    assert vp_clear["before"]["has_effective_pause"] is True and vp_clear["after"]["has_effective_pause"] is False
    case.command(
        "report_void",
        ra4["report_ref"],
        {"original_revision_ref": ra4["revision_ref"], "reason": "全撤退回未报工", "declared_operator": "班长"},
    )
    proj_unrep = case.task_projection(task_a)
    assert (
        proj_unrep.execution_state,
        proj_unrep.open_pause,
        proj_unrep.finish_estimate,
        proj_unrep.has_effective_pause,
    ) == (
        "unreported",
        None,
        None,
        False,
    )
    pause_kinds = [
        row[0]
        for row in conn.execute("SELECT closed_kind FROM OperationExecutionPauses WHERE operation_ref=?", (ref_a,))
    ]
    assert pause_kinds and all(k == "cancelled" for k in pause_kinds)

    # 解除钉死后重新仅报数量首报（无 actual_start），不复活旧暂停；随后补齐完工，校准样本不含暂停剔除
    conn.execute("UPDATE Batches SET pinned=0 WHERE batch_id='PAUSE-MTX-A'")
    conn.commit()
    ra_fresh = case.command("create", task_a, {"completed_quantity": 4})["data"]["rows"][0]
    proj_fresh = case.task_projection(task_a)
    assert (proj_fresh.execution_state, proj_fresh.open_pause, proj_fresh.has_effective_pause) == (
        "partial",
        None,
        False,
    )
    case.command(
        "supplement",
        ra_fresh["report_ref"],
        {
            "original_revision_ref": ra_fresh["revision_ref"],
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-09T10:00:00",
            "effective_processing_hours": 1.5,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
            "reason": "补齐时间工时",
        },
    )
    case.command(
        "create",
        task_a,
        case.values(
            6, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T12:00:00", effective_processing_hours=2.0
        ),
    )
    cal_svc = WorkbenchCalibrationService(conn)
    cal_eval = calibration(case)
    with cal_svc.read_snapshot() as cal_scope:
        cal_detail = cal_svc.read_detail(
            cal_scope,
            CalibrationQuery(),
            cal_eval.rows[0].template_operation_ref,
            bind_snapshot=lambda _c: {"snapshot_ref": "s", "as_of": NOW.isoformat(timespec="seconds")},
        )
    sample_a = next(
        s for s in suggestion_detail(cal_detail, CalibrationQuery(), as_of=NOW)["samples"] if s["sample_ref"] == ref_a
    )
    assert sample_a["eligible"] is True and not sample_a["exclusion_reasons"]

    # --- 工序 B：暂停 P1 → 复工关闭 → 暂停 P2 → 取消 P2（cancelled）→ 不遮挡前一条有效暂停 P1 ---
    case.command(
        "create",
        task_b,
        case.values(
            3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1
        ),
    )
    progress.register_pause(
        ref_b,
        {**_progress_basis_for_task(case, task_b), "reason": "P1暂停", "declared_operator": "班长"},
        request_key="w1a-mtx-b-pause-0001",
    )
    case.command(
        "create",
        task_b,
        case.values(
            3, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T10:30:00", effective_processing_hours=0.5
        ),
    )
    p_b2 = WorkbenchExecutionProgressService(conn, clock=lambda: datetime(2026, 9, 9, 11, 0)).register_pause(
        ref_b,
        {**_progress_basis_for_task(case, task_b), "reason": "P2误登记", "declared_operator": "班长"},
        request_key="w1a-mtx-b-pause-0002",
    )
    WorkbenchExecutionProgressService(conn, clock=lambda: datetime(2026, 9, 9, 11, 5)).cancel_pause(
        ref_b, {"pause_ref": p_b2["data"]["pause_ref"]}, request_key="w1a-mtx-b-p2-cancel-01"
    )
    proj_b = case.task_projection(task_b)
    assert proj_b.open_pause is None and proj_b.has_effective_pause is True

    # --- 工序 C：暂停态无暂停后开工，靠更正暂停前旧单直接完工 → 无条件关闭活跃暂停为 completed ---
    rc1 = case.command(
        "create",
        task_c,
        case.values(
            5, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1
        ),
    )["data"]["rows"][0]
    p_c = progress.register_pause(
        ref_c,
        {**_progress_basis_for_task(case, task_c), "reason": "C暂停后发现其实已满件", "declared_operator": "班长"},
        request_key="w1a-mtx-c-pause-0001",
    )
    case.command(
        "correct",
        rc1["report_ref"],
        {"original_revision_ref": rc1["revision_ref"], "completed_quantity": 10, "reason": "实清10件直接完工"},
    )
    proj_c = case.task_projection(task_c)
    assert (proj_c.execution_state, proj_c.open_pause, proj_c.has_effective_pause) == ("complete", None, True)
    c_kind = conn.execute(
        "SELECT closed_kind FROM OperationExecutionPauses WHERE pause_ref=?", (p_c["data"]["pause_ref"],)
    ).fetchone()[0]
    assert c_kind == "completed"


def test_w1a_zero_remaining_pause_block_preflight_guard_and_input_boundaries(ledger_case):
    """W1A 闭环 2（B01 + 边界）：零剩余件数禁登记暂停；先暂停后补满数量走 PreflightService 返 execution_review_required 不抛 KeyError；
    更正禁清空全部 6 实绩字段；撤销空经办人 422。"""
    from datetime import datetime

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.run.preflight import PreflightService

    case = ledger_case
    conn = case.conn
    op_zero = case.op("OP-ZERO-REM", seq=2)
    publish_official_plan(
        conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
            {
                "op_id": op_zero,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": END,
                "end_time": "2026-09-09T11:00:00",
            },
        ],
    )
    conn.commit()
    task_zero = case.task(2, op_zero)
    op_zero_ref = conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_zero),)
    ).fetchone()[0]
    progress = WorkbenchExecutionProgressService(conn, clock=lambda: datetime(2026, 9, 9, 9, 30))

    # 1) 零剩余件数（10/10 件但未填完工时间，仍处于 partial）禁登记暂停
    r_zero = case.command(
        "create",
        task_zero,
        {
            "actual_start": "2026-09-09T09:00:00",
            "completed_quantity": 10,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
            "remark": "满件待补完工时刻",
        },
    )["data"]["rows"][0]
    assert case.task_projection(task_zero).remaining_quantity == 0
    with pytest.raises(WorkbenchCommandRejected) as pause_zero_err:
        progress.register_pause(
            op_zero_ref,
            {**_progress_basis_for_task(case, task_zero), "reason": "零余量尝试暂停", "declared_operator": "班长"},
            request_key="w1a-zero-rem-pause-01",
        )
    assert (pause_zero_err.value.status, pause_zero_err.value.code) == (409, "constraint_conflict")

    # 2) 更正禁清空全部 6 实绩字段；撤销空经办人 422
    with pytest.raises(WorkbenchCommandRejected) as clear_all_err:
        case.command(
            "correct",
            r_zero["report_ref"],
            {
                "original_revision_ref": r_zero["revision_ref"],
                "actual_start": None,
                "completed_quantity": None,
                "actual_machine_ref": None,
                "actual_operator_ref": None,
                "reason": "试图全清空实绩",
            },
        )
    assert (clear_all_err.value.status, clear_all_err.value.code) == (422, "invalid_input")

    for blank_operator in ("", "   "):
        with pytest.raises(WorkbenchCommandRejected) as void_op_err:
            case.command(
                "report_void",
                r_zero["report_ref"],
                {
                    "original_revision_ref": r_zero["revision_ref"],
                    "reason": "误录",
                    "declared_operator": blank_operator,
                },
            )
        assert (void_op_err.value.status, void_op_err.value.code, void_op_err.value.fields) == (
            422,
            "invalid_input",
            ("declared_operator",),
        )

    # 3) 单一开放原单暂停后更正至满件零余量（完工时间仍为空）→ 排产预检精确命中零余量提示及 disposition_target
    from core.services.scheduler.execution.execution_ledger_guard import PAUSED_ZERO_REMAINING_MESSAGE

    task1 = case.task(2, case.op_id)
    op1_ref = conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    r_open = case.command(
        "create",
        task1,
        {
            "actual_start": "2026-09-09T08:00:00",
            "completed_quantity": 5,
            "effective_processing_hours": 1.0,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )["data"]["rows"][0]
    progress.register_pause(
        op1_ref,
        {**_progress_basis_for_task(case, task1), "reason": "暂停后再更正满件", "declared_operator": "班长"},
        request_key="w1a-b01-pause-0001",
    )
    case.command(
        "correct",
        r_open["report_ref"],
        {"original_revision_ref": r_open["revision_ref"], "completed_quantity": 10, "reason": "核清满件未补完工时刻"},
    )
    proj1 = case.task_projection(task1)
    assert proj1.open_pause is not None and proj1.remaining_quantity == 0

    b1_ref = case.ref("batch", "B1")
    prepared = PreflightService(conn).evaluate_input(
        {
            "batch_refs": [b1_ref],
            "start_date": "2026-09-09",
            "end_date": "2026-09-20",
            "ready_check": False,
            "missing_resource_policy": "auto_assign",
            "completed_policy": "preserve_actuals",
            "material_strategy": "strict",
        },
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 10, 0),
    )
    op1_blockers = [b for b in prepared.blockers if b.get("operation_ref") == op1_ref]
    assert len(op1_blockers) == 1, prepared.blockers
    assert op1_blockers[0]["code"] == "execution_review_required"
    assert PAUSED_ZERO_REMAINING_MESSAGE in op1_blockers[0]["message"]
    assert op1_blockers[0]["disposition_target"]["operation_ref"] == op1_ref


def test_command_replay_coordinates_in_flight_same_key_without_write_lock(tmp_path):
    """R-08：同键正在最终写事务中提交时，过期票重试只等待同键提交落定后执行纯 SELECT 重放（零 BEGIN IMMEDIATE）；
    同键提交成功则重放、回滚则保留原拒绝、同键异意图则报 request_key_conflict，异键不阻塞。"""
    import logging
    from contextlib import closing
    from threading import Event, Thread

    from core.infrastructure.database import ensure_schema_on_connection, get_connection
    from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
    from core.services.workbench.commands import WorkbenchCommandService, admit_command_intent

    db_path = str(tmp_path / "replay_coord.sqlite")
    with closing(get_connection(db_path)) as conn_a, closing(get_connection(db_path)) as conn_b:
        ensure_schema_on_connection(conn_a, logging.getLogger("test.replay_coord"))
        svc_b = WorkbenchCommandService(conn_b)
        for mode in ("success", "rollback", "mismatch"):
            key = f"coord-replay-key-{mode}"
            kw = dict(action="calendar.confirm", context_ref="ctx-ref", normalized_input={"preview_ref": "p1"})
            intent = admit_command_intent(**kw)
            entered, rejected_started, release = Event(), Event(), Event()
            owner_out = {}
            loser_out = {}
            trace = []

            def after_receipt(_ref, _ts):
                entered.set()
                assert release.wait(timeout=5)
                if mode == "rollback":
                    raise WorkbenchCommandRejected("stale_write", "forced rollback")

            def run_owner():
                try:
                    owner_out["result"] = WorkbenchCommandService(conn_a).execute(
                        request_key=key,
                        **kw,
                        admit_ticket=lambda: "ticket",
                        guard=lambda t: t,
                        mutate=lambda _: WorkbenchCommandOutcome("unchanged", {}, after_receipt=after_receipt),
                    )
                except WorkbenchCommandRejected as exc:
                    owner_out["error"] = exc.code

            def fail_expired():
                rejected_started.set()
                raise WorkbenchCommandRejected("stale_write", "expired")

            def run_loser():
                check_intent = (
                    intent
                    if mode != "mismatch"
                    else admit_command_intent(**{**kw, "normalized_input": {"preview_ref": "other"}})
                )
                try:
                    loser_out["result"] = svc_b.admit_ticket_or_replay(
                        request_key=key,
                        intent=check_intent,
                        admit_ticket=fail_expired,
                    )
                except WorkbenchCommandRejected as exc:
                    loser_out["error"] = exc.code

            t_owner = Thread(target=run_owner)
            t_loser = Thread(target=run_loser)
            t_owner.start()
            try:
                assert entered.wait(timeout=5)
                conn_b.set_trace_callback(trace.append)
                # 异键过期票不因同进程另一键在途提交而阻塞，且只执行纯 SELECT
                other_intent = admit_command_intent(**kw)
                with pytest.raises(WorkbenchCommandRejected) as other_rej:
                    svc_b.admit_ticket_or_replay(
                        request_key="coord-other-key-not-writing",
                        intent=other_intent,
                        admit_ticket=lambda: (_ for _ in ()).throw(WorkbenchCommandRejected("stale_write", "expired")),
                    )
                assert other_rej.value.code == "stale_write"
                t_loser.start()
                assert rejected_started.wait(timeout=5)
            finally:
                release.set()
                t_owner.join(timeout=5)
                t_loser.join(timeout=5)
            conn_b.set_trace_callback(None)
            assert not t_owner.is_alive() and not t_loser.is_alive()
            assert trace and all(sql.lstrip().upper().startswith("SELECT") for sql in trace), trace
            assert "BEGIN IMMEDIATE" not in trace
            if mode == "success":
                assert loser_out["result"]["replayed"] is True
                assert loser_out["result"]["receipt_ref"] == owner_out["result"]["receipt_ref"]
            elif mode == "rollback":
                assert owner_out["error"] == "stale_write" and loser_out["error"] == "stale_write"
            else:
                assert loser_out["error"] == "request_key_conflict"
