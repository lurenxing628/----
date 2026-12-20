"""Adoption reuses its canonical evidence and current template transaction facts."""

import re
from collections import Counter

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models import workbench_calibration_adoption as evidence_model
from core.models.duration import HOUR_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.calibration import adoption_evidence
from core.services.workbench.calibration.adoption_policy import adopt_checked_quota
from data.repositories.workbench_calibration_adoption_repo import WorkbenchCalibrationAdoptionRepository
from tests.workbench.calibration_adoption_support import INTENT, KEY, service, token
from tests.workbench.calibration_adoption_support import adoption_case as _adoption_case  # noqa: F401
from tests.workbench.calibration_adoption_support import ready_adoption_case as _ready_case  # noqa: F401
from tests.workbench.execution_ledger_support import NOW, publish_official_plan
from tests.workbench.template_lineage_support import calibration, completed, create, instance_for
from tests.workbench.template_lineage_support import ledger_fixture as _ledger_fixture  # noqa: F401
from tests.workbench.template_lineage_support import lineage_case as _lineage_case  # noqa: F401


def test_confirmation_reads_template_and_encodes_audit_once(ready_adoption_case, monkeypatch):
    case = ready_adoption_case
    write_token = token(case)
    calls = Counter()
    original_template = WorkbenchCalibrationAdoptionRepository.template
    original_encode = evidence_model.canonical_json

    def template(repo, ref):
        calls["template"] += 1
        return original_template(repo, ref)

    def encode(value):
        calls["encode"] += 1
        return original_encode(value)

    monkeypatch.setattr(WorkbenchCalibrationAdoptionRepository, "template", template)
    monkeypatch.setattr(evidence_model, "canonical_json", encode)
    result = service(case.conn).confirm(case.template_ref, write_token, KEY, INTENT)
    assert calls == {"template": 1, "encode": 1}
    actual = original_template(service(case.conn).repo, case.template_ref)
    assert actual is not None
    assert actual["unit_us"] == 3 * HOUR_US
    assert result["data"]["new_unit_hours"] == 3.0
    assert type(result["data"]["new_unit_hours"]) is float
    assert actual["template_revision"] == result["data"]["template_revision_after"]


def test_same_quota_keeps_template_revision_and_all_current_facts(ready_adoption_case):
    case = ready_adoption_case
    repo = WorkbenchCalibrationAdoptionRepository(case.conn)
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        template = repo.template(case.template_ref)
        assert template is not None
        before = case.conn.total_changes
        after = adopt_checked_quota(repo, template, template["unit_us"], now=NOW)
        assert after == template
        assert case.conn.total_changes == before
        stored = repo.template(case.template_ref)
        assert stored is not None
        assert stored == after


def test_evidence_limit_still_uses_the_complete_utf8_document(ready_adoption_case, monkeypatch):
    case = ready_adoption_case
    with TransactionManager(case.conn).transaction():
        facts = adoption_evidence.read_evidence_facts(case.conn, service(case.conn).repo,
                                                      case.template_ref, service(case.conn).clock)
    document = adoption_evidence.build_evidence(facts).audit_document()
    byte_size = len(document.encode("utf-8"))
    assert byte_size > len(document)
    monkeypatch.setattr(adoption_evidence, "MAX_EVIDENCE_BYTES", len(document))
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        service(case.conn).preview(case.template_ref)
    assert rejected.value.code == "query_too_large" and rejected.value.status == 413
    monkeypatch.setattr(adoption_evidence, "MAX_EVIDENCE_BYTES", byte_size)
    assert service(case.conn).preview(case.template_ref)["validation"]["can_adopt"]


def test_calibration_report_and_history_reads_do_not_grow_with_samples(adoption_case):
    case = adoption_case

    def correct(report):
        original = case.report_projection(report["report_ref"])
        case.command("correct", original.report_ref,
                     {"remark": "Checked the complete history", "original_revision_ref": original.revision_ref,
                      "reason": "Verified the production record", "declared_operator": "Reviewer"})
        return original.report_ref

    def preview_reads():
        statements = []
        case.conn.set_trace_callback(statements.append)
        try:
            preview = service(case.conn).preview(case.template_ref)
        finally:
            case.conn.set_trace_callback(None)
        selects = [sql for sql in statements if sql.lstrip().upper().startswith(("SELECT", "WITH"))]
        return preview, [sum(1 for sql in selects if re.search(rf"\b{table}\b", sql, re.IGNORECASE))
                         for table in ("WorkbenchProductionReports", "WorkbenchProductionReportRevisions")]

    _, reports = completed(case, [1, 2])
    corrected = [correct(reports[0])]
    small_preview, (small_reports, small_revisions) = preview_reads()
    _, more = completed(case, [3, 4, 5, 6], prefix="MORE", version=3)
    corrected += [correct(report) for report in more[:2]]
    preview, (large_reports, large_revisions) = preview_reads()
    # 2 份样本与 6 份样本（两档都有更正）读报工与更正历史的 SELECT 条数各自相同，不随样本数增长。
    assert (len(small_preview["samples"]), len(preview["samples"])) == (2, 6)
    assert small_reports > 0 and small_revisions > 0
    assert (large_reports, large_revisions) == (small_reports, small_revisions)
    for report_ref in corrected:
        sample = next(row for row in preview["samples"] if report_ref in row["report_refs"])
        assert len(sample["reports"][0]["correction_history"]) == 2
    assert preview["validation"]["can_adopt"]


def test_calibration_rejects_report_history_over_read_limit(ready_adoption_case, monkeypatch):
    from core.services.execution import ledger_reader

    case = ready_adoption_case
    monkeypatch.setattr(ledger_reader, "MAX_FACT_ROWS", len(case.reports) - 1)
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        service(case.conn).preview(case.template_ref)
    assert rejected.value.code == "query_too_large" and rejected.value.status == 413


def test_calibration_prebinds_snapshot_once_per_part_and_defers_report_dto_until_detail(ready_adoption_case, monkeypatch):
    from core.models.workbench_calibration import CalibrationQuery
    from core.models.workbench_execution import ProductionReport
    from core.services.workbench.calibration.facts import evaluate_calibration
    from core.services.workbench.calibration.service import (
        WorkbenchCalibrationService,
        calibration_workspace,
        export_rows,
        export_suggestions,
        suggestion_detail,
    )
    from data.repositories.workbench_calibration_query_repo import WorkbenchCalibrationQueryRepository
    from tests.workbench.execution_ledger_support import NOW

    case = ready_adoption_case
    part_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='part' AND entity_key='P1' AND active=1"
    ).fetchone()[0]
    calls = Counter()
    orig_part_identity = WorkbenchCalibrationQueryRepository.part_identity
    orig_template_rows = WorkbenchCalibrationQueryRepository.template_rows
    orig_template_row = WorkbenchCalibrationQueryRepository.template_row
    orig_report_to_dict = ProductionReport.to_dict

    monkeypatch.setattr(
        WorkbenchCalibrationQueryRepository,
        "part_identity",
        lambda repo, ref: (calls.__setitem__("part_identity", calls["part_identity"] + 1), orig_part_identity(repo, ref))[1],
    )
    monkeypatch.setattr(
        WorkbenchCalibrationQueryRepository,
        "template_rows",
        lambda repo, *a, **kw: (calls.__setitem__("template_rows", calls["template_rows"] + 1), orig_template_rows(repo, *a, **kw))[1],
    )
    monkeypatch.setattr(
        WorkbenchCalibrationQueryRepository,
        "template_row",
        lambda repo, *a, **kw: (calls.__setitem__("template_row", calls["template_row"] + 1), orig_template_row(repo, *a, **kw))[1],
    )
    monkeypatch.setattr(
        ProductionReport,
        "to_dict",
        lambda self: (calls.__setitem__("report_to_dict", calls["report_to_dict"] + 1), orig_report_to_dict(self))[1],
    )

    from flask import Blueprint, Flask, g

    from web.routes.workbench.calibration import register_calibration_routes
    from web.runtime_host import install_wall_clock

    app = Flask("calibration-stale-short-circuit")
    app.config.update(TESTING=True, SECRET_KEY="calibration-stale-short-circuit")
    install_wall_clock(app, lambda: NOW)
    bp = Blueprint("calibration_stale_short_circuit", __name__)
    register_calibration_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind_db():
        g.db = case.conn

    stale_resp = app.test_client().get(
        "/api/workbench/v1/calibration",
        query_string={"part_ref": part_ref, "snapshot_ref": "stale-token"},
    )
    assert stale_resp.status_code == 409 and stale_resp.get_json()["error"]["code"] == "snapshot_stale"
    assert calls["part_identity"] == 0 and calls["template_rows"] == 0

    cal = WorkbenchCalibrationService(case.conn)

    calls.clear()
    from core.services.execution import projection as exec_projection

    orig_build_history = exec_projection.validated_correction_history
    orig_validate_chain = exec_projection.validate_history_chain
    monkeypatch.setattr(
        exec_projection,
        "validated_correction_history",
        lambda *a, **kw: (calls.__setitem__("correction_history", calls["correction_history"] + 1), orig_build_history(*a, **kw))[1],
    )
    monkeypatch.setattr(
        exec_projection,
        "validate_history_chain",
        lambda *a, **kw: (calls.__setitem__("validate_chain", calls["validate_chain"] + 1), orig_validate_chain(*a, **kw))[1],
    )
    def bind(_content):
        return {"snapshot_ref": "snap-1", "as_of": NOW.isoformat(timespec="seconds")}

    query = CalibrationQuery(part_ref=part_ref)
    with cal.read_snapshot():
        snapshot = bind(cal.source_content())
        read = cal.read(query)
        assert calls["part_identity"] == 1 and calls["template_rows"] == 1
        assert calls["report_to_dict"] == 0 and calls["correction_history"] == 0
    from core.services.workbench.calibration.table import cells as calibration_cells

    facts = evaluate_calibration(read, as_of=NOW)
    cell_cache = {row["suggestion_ref"]: calibration_cells(row) for row in facts["rows"]}
    list_data = calibration_workspace(
        facts,
        query,
        clamp_page=True,
        check_suggestion_ref=None,
        cell_cache=cell_cache,
        generated_at=NOW.isoformat(timespec="seconds"),
    )
    selected = export_suggestions(facts, query, cell_cache=cell_cache)
    with cal.read_snapshot():
        revision_refs = cal.read_selected_reports([ref for row in selected for ref in row["sample_refs"]], bind_snapshot=bind)
    exported = export_rows(facts, selected, revision_refs, snapshot=snapshot)
    assert calls["report_to_dict"] == 0 and calls["correction_history"] == 0 and len(list_data["items"]) == 1
    assert not {"sample_refs", "sample_revisions", "exclusion_reasons", "template_snapshot"}.intersection(
        list_data["items"][0]
    )

    calls.clear()
    insufficient = CalibrationQuery(part_ref=part_ref, status="insufficient_data")
    with cal.read_snapshot() as ledger_scope:
        filtered_detail = cal.read_detail(ledger_scope, insufficient, case.template_ref, bind_snapshot=bind)
    with pytest.raises(WorkbenchCommandRejected) as filtered_out:
        suggestion_detail(filtered_detail, insufficient, as_of=NOW)
    assert filtered_out.value.code == "entity_not_found" and filtered_out.value.status == 404
    assert calls["template_rows"] == 0 and calls["template_row"] == 1
    assert calls["report_to_dict"] == 0 and calls["correction_history"] == 0

    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    # 样本只按报工事实评估：明细装载台账时不读当前正式计划的任务映射。
    monkeypatch.setattr(
        WorkbenchExecutionRepository,
        "in_use_task_rows",
        lambda *_: pytest.fail("calibration samples never need the current plan's tasks"),
    )
    with cal.read_snapshot() as ledger_scope:
        detail = cal.read_detail(
            ledger_scope,
            CalibrationQuery(part_ref=part_ref),
            case.template_ref,
            bind_snapshot=bind,
        )
    detail_data = suggestion_detail(detail, CalibrationQuery(part_ref=part_ref), as_of=NOW)
    assert calls["template_rows"] == 0 and calls["template_row"] == 2
    # 明细样本对外按小时给单件工时，不带内部的整数微秒。
    assert sorted(sample["unit_hours"] for sample in detail_data["samples"] if sample["eligible"]) == [1.0, 2.0, 3.0, 4.0, 5.0]
    assert not any("unit_us" in sample for sample in detail_data["samples"])
    assert {"sample_refs", "sample_revisions", "exclusion_reasons", "template_snapshot"}.issubset(
        detail_data["suggestion"]
    )
    assert detail_data["suggestion"]["sample_revisions"] == exported[0]["sample_revisions"]
    assert detail_data["suggestion"]["template_snapshot"] == exported[0]["template_snapshot"]
    assert calls["report_to_dict"] == sum(len(sample["reports"]) for sample in detail_data["samples"]) > 0
    assert calls["correction_history"] == calls["report_to_dict"]
    # 单模板明细装载投影时只校验 1 遍修订链，样本物化不再重验第 2 遍（前一次 filtered_out + 本次各 1 遍）
    assert calls["validate_chain"] == 2 * calls["report_to_dict"]
    assert all(isinstance(sample["reports"][0], dict) for sample in detail_data["samples"] if sample["reports"])
    assert all(len(report["correction_history"]) >= 1 for sample in detail_data["samples"] for report in sample["reports"])


def _calibration_client(case):
    from flask import Blueprint, Flask, g

    from tests.workbench.execution_ledger_support import NOW
    from web.routes.workbench.calibration import register_calibration_routes
    from web.runtime_host import install_wall_clock

    app = Flask("calibration-export-follow-up")
    install_wall_clock(app, lambda: NOW)
    app.config.update(TESTING=True, SECRET_KEY="calibration-export-follow-up")
    bp = Blueprint("calibration_export_follow_up", __name__)
    register_calibration_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    client = app.test_client()
    listing = client.get("/api/workbench/v1/calibration")
    assert listing.status_code == 200, listing.get_json()
    return client, listing.get_json()["meta"]["snapshot_ref"]


def test_calibration_list_check_suggestion_ref_reports_scope_membership_without_affecting_snapshot(ready_adoption_case):
    """列表带 check_suggestion_ref 时按分页前的完整筛选结果答 checked_suggestion：跨页仍在界、筛掉即出界、
    未知编号只是不在界；它不进筛选范围、不改快照票，详情与导出不接受它。"""
    case = ready_adoption_case
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('P1',2,'T1','Turning','internal',0,3600000000)"
    )
    case.conn.commit()
    client, _ = _calibration_client(case)
    root = "/api/workbench/v1/calibration"

    base = client.get(root, query_string={"page": 1, "size": 1})
    assert base.status_code == 200, base.get_json()
    base_body = base.get_json()
    assert "checked_suggestion" not in base_body["data"]
    token = base_body["meta"]["snapshot_ref"]
    (first,) = base_body["data"]["items"]
    rows = client.get(root, query_string={"size": 100}).get_json()["data"]["items"]
    (second_page_ref,) = [row["suggestion_ref"] for row in rows if row["suggestion_ref"] != first["suggestion_ref"]]

    checked_in = client.get(root, query_string={"page": 1, "size": 1, "snapshot_ref": token,
                                                "check_suggestion_ref": second_page_ref})
    assert checked_in.status_code == 200, checked_in.get_json()
    checked_in_body = checked_in.get_json()
    assert checked_in_body["meta"]["snapshot_ref"] == token
    assert "check_suggestion_ref" not in checked_in_body["data"]["scope"]
    assert [row["suggestion_ref"] for row in checked_in_body["data"]["items"]] == [first["suggestion_ref"]]
    assert checked_in_body["data"]["checked_suggestion"] == {"suggestion_ref": second_page_ref, "in_scope": True}

    # 已有建议的模板在“数据不足”筛选下不在界；新读取照常签票，与不带核对编号时同一筛选范围。
    filtered_out = client.get(root, query_string={"status": "insufficient_data", "check_suggestion_ref": case.template_ref})
    assert filtered_out.status_code == 200, filtered_out.get_json()
    assert filtered_out.get_json()["data"]["checked_suggestion"] == {"suggestion_ref": case.template_ref, "in_scope": False}
    assert filtered_out.get_json()["data"]["scope"] == client.get(
        root, query_string={"status": "insufficient_data"}).get_json()["data"]["scope"]

    unknown_ref = "f" * 48
    missing = client.get(root, query_string={"check_suggestion_ref": unknown_ref})
    assert missing.status_code == 200, missing.get_json()
    assert missing.get_json()["data"]["checked_suggestion"] == {"suggestion_ref": unknown_ref, "in_scope": False}
    for bad in ("", "not-a-ref", "A" * 48):
        invalid = client.get(root, query_string={"check_suggestion_ref": bad})
        assert invalid.status_code == 400 and invalid.get_json()["error"]["code"] == "invalid_input"
    for path, extra in ((root + "/" + case.template_ref, {}), (root + "/export", {"format": "csv"})):
        refused = client.get(path, query_string={"snapshot_ref": token, "check_suggestion_ref": case.template_ref, **extra})
        assert refused.status_code == 400, refused.get_json()
        assert refused.get_json()["error"]["message"].startswith("工时校准的筛选条件有重复或不支持的项")


def test_export_without_selected_samples_uses_only_the_first_read(lineage_case, monkeypatch):
    """命中的建议都没有选中样本：第一段读取已按快照编号核对过，导出不再开续读、不点查报工版本。"""
    import csv
    import io

    from core.services.workbench.calibration.facts import CalibrationFacts
    from data.repositories.workbench_calibration_query_repo import WorkbenchCalibrationQueryRepository
    from web.read_cache import get_read_cache

    case = lineage_case
    client, token = _calibration_client(case)
    snapshots, original = [], CalibrationFacts.read_snapshot
    monkeypatch.setattr(CalibrationFacts, "read_snapshot", lambda reader: (snapshots.append(1), original(reader))[1])
    monkeypatch.setattr(WorkbenchCalibrationQueryRepository, "selected_report_refs",
                        lambda *_args, **_kwargs: pytest.fail("no selected sample needs a report version"))
    exported = client.get("/api/workbench/v1/calibration/export", query_string={"snapshot_ref": token, "format": "csv"})
    assert exported.status_code == 200, exported.get_json()
    header, *rows = list(csv.reader(io.StringIO(exported.data.decode("utf-8-sig"))))
    assert [row[header.index("完工记录版本")] for row in rows] == ["[]"]
    assert snapshots == []
    get_read_cache(client.application).clear()
    exported_cold = client.get("/api/workbench/v1/calibration/export", query_string={"snapshot_ref": token, "format": "csv"})
    assert exported_cold.status_code == 200, exported_cold.get_json()
    assert snapshots == [1]


def test_export_follow_up_read_is_bounded_and_refused_inside_the_read(lineage_case, monkeypatch):
    """续读只多读一行判断是否超过整份导出能装下的报工条数，超了在读事务里当场拒绝，不往下编码。"""
    from core.models.workbench_calibration import EXPORT_TOO_LARGE_MESSAGE
    from core.services.workbench.calibration import facts as calibration_facts
    from data.repositories.workbench_calibration_query_repo import WorkbenchCalibrationQueryRepository
    from tests.workbench.template_lineage_support import completed
    from web.routes.workbench import calibration as calibration_routes

    case = lineage_case
    completed(case, [1, 2, 3, 4, 5])
    client, token = _calibration_client(case)
    reads, original = [], WorkbenchCalibrationQueryRepository.selected_report_refs

    def bounded(repo, refs, *, limit):
        rows = original(repo, refs, limit=limit)
        reads.append((len(refs), limit, len(rows), case.conn.in_transaction))
        return rows

    # 5 条选中样本各有一条报工；把上限压到 2 条，续读只读 3 行就拒绝。
    monkeypatch.setattr(calibration_facts, "MAX_EXPORT_REPORTS", 2)
    monkeypatch.setattr(WorkbenchCalibrationQueryRepository, "selected_report_refs", bounded)
    monkeypatch.setattr(calibration_routes, "export_calibration",
                        lambda *_args: pytest.fail("an export over its limit is never encoded"))
    refused = client.get("/api/workbench/v1/calibration/export", query_string={"snapshot_ref": token, "format": "csv"})
    error = refused.get_json()["error"]
    assert (refused.status_code, error["code"], error["message"]) == (413, "export_too_large", EXPORT_TOO_LARGE_MESSAGE)
    assert reads == [(5, 2, 3, True)]


def test_internal_partial_report_excludes_by_incomplete_without_basis_unconfirmed(lineage_case):
    """MIN-3 + OD-24：自制工序部分报工（4/10）仅因未完工报 operation_not_complete，不误报 processing_basis_unconfirmed。"""
    case = lineage_case
    op_id = create(case, "PARTIAL-001", quantity=10)
    case.plan(2, [op_id])
    reported = case.command(
        "create",
        case.task(2, op_id),
        case.values(
            4,
            effective_processing_hours=4.0,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T12:00:00",
        ),
    )
    assert reported["result"] == "committed"
    sample_ref = instance_for(case, op_id)["operation_ref"]
    template_ref = case.ref("template_operation", str(case.template_id))

    state_facts = calibration(case)
    state_sample = state_facts["samples_by_ref"][sample_ref]
    state_codes = [item["code"] for item in state_sample["exclusion_reasons"]]
    assert state_sample["eligible"] is False
    assert "operation_not_complete" in state_codes
    assert "processing_basis_unconfirmed" not in state_codes

    client, snapshot_ref = _calibration_client(case)
    detail_resp = client.get(
        f"/api/workbench/v1/calibration/{template_ref}",
        query_string={"snapshot_ref": snapshot_ref},
    )
    assert detail_resp.status_code == 200, detail_resp.get_json()
    detail = detail_resp.get_json()["data"]
    detail_sample = next(row for row in detail["samples"] if row["sample_ref"] == sample_ref)
    detail_codes = [item["code"] for item in detail_sample["exclusion_reasons"]]
    assert detail_sample["eligible"] is False
    assert "operation_not_complete" in detail_codes
    assert "processing_basis_unconfirmed" not in detail_codes
    summary_codes = {item["code"] for item in detail["suggestion"]["exclusion_reasons"]}
    assert "operation_not_complete" in summary_codes
    assert "processing_basis_unconfirmed" not in summary_codes


def test_external_completed_report_emits_processing_basis_unconfirmed_once(lineage_case):
    """MIN-3 + OD-24：外协模板产生的外协完工样本，模板归属与执行侧不重复追加第二条 processing_basis_unconfirmed。"""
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
        ext_template_id = conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,ext_us) "
            "VALUES ('P1',2,'EXT','Heat treatment','external','S1','EG1',172800000000)"
        ).lastrowid
    create(case, "EXT-DONE-001", quantity=10)
    ext_op_id = conn.execute(
        "SELECT id FROM BatchOperations WHERE batch_id='EXT-DONE-001' AND seq=2"
    ).fetchone()[0]
    publish_official_plan(
        conn,
        2,
        [
            {
                "op_id": ext_op_id,
                "machine_id": None,
                "operator_id": None,
                "supplier_id": "S1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-11T08:00:00",
            }
        ],
    )
    conn.commit()
    reported = case.command(
        "create",
        case.task(2, ext_op_id),
        case.external_values(10, actual_start="2026-09-09T08:00:00", actual_end="2026-09-10T08:00:00"),
    )
    assert reported["result"] == "committed"
    ext_sample_ref = instance_for(case, ext_op_id)["operation_ref"]
    ext_template_ref = case.ref("template_operation", str(ext_template_id))

    state_facts = calibration(case)
    state_sample = state_facts["samples_by_ref"][ext_sample_ref]
    state_codes = [item["code"] for item in state_sample["exclusion_reasons"]]
    assert state_codes.count("processing_basis_unconfirmed") == 1

    client, snapshot_ref = _calibration_client(case)
    detail_resp = client.get(
        f"/api/workbench/v1/calibration/{ext_template_ref}",
        query_string={"snapshot_ref": snapshot_ref},
    )
    assert detail_resp.status_code == 200, detail_resp.get_json()
    detail = detail_resp.get_json()["data"]
    detail_sample = next(row for row in detail["samples"] if row["sample_ref"] == ext_sample_ref)
    detail_codes = [item["code"] for item in detail_sample["exclusion_reasons"]]
    assert detail_codes.count("processing_basis_unconfirmed") == 1


def test_calibration_first_read_failures_issue_no_orphan_tokens_and_deduplicate_part_numbers(
    lineage_case, monkeypatch
):
    """R4-MIN-6 + R4-OD-11e：校准首读 404/413 零签发孤儿票，续读旧票优先返回 409；
    同一零件多道模板向 candidate_instance_rows 只传去重后的零件号列表。"""
    from core.services.workbench.calibration import facts as cal_facts_mod
    from data.repositories.workbench_calibration_query_repo import WorkbenchCalibrationQueryRepository
    from web.public_token_registry import _EXTENSION_KEY
    from web.routes.workbench import calibration as calibration_route

    case = lineage_case
    case.conn.executemany(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('P1',?,'T1','Turning','internal',0,3600000000)",
        [(seq,) for seq in range(2, 11)],
    )
    case.conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P-DEL','TempPart')")
    case.conn.commit()
    del_part_ref = case.ref("part", "P-DEL")

    client, _ = _calibration_client(case)
    ok_part = client.get("/api/workbench/v1/calibration", query_string={"part_ref": del_part_ref})
    assert ok_part.status_code == 200
    old_part_token = ok_part.get_json()["meta"]["snapshot_ref"]

    case.conn.execute("DELETE FROM Parts WHERE part_no='P-DEL'")
    case.conn.commit()

    # 1) 旧票续读优先返回 409 snapshot_stale。
    stale_resp = client.get(
        "/api/workbench/v1/calibration",
        query_string={"part_ref": del_part_ref, "snapshot_ref": old_part_token},
    )
    assert stale_resp.status_code == 409 and stale_resp.get_json()["error"]["code"] == "snapshot_stale"

    # 2) 首读 404（失效 part_ref）、413（MAX_TEMPLATES）与 413（MAX_RESPONSE_BYTES）均零签票。
    read_tokens = client.application.extensions[_EXTENSION_KEY]["workbench-read-v1"]["tokens"]
    before_tokens = set(read_tokens)
    r404 = client.get("/api/workbench/v1/calibration", query_string={"part_ref": del_part_ref})
    assert r404.status_code == 404
    with monkeypatch.context() as mp_tpl:
        mp_tpl.setattr(cal_facts_mod, "MAX_TEMPLATES", 2)
        r413_tpl = client.get("/api/workbench/v1/calibration")
    assert r413_tpl.status_code == 413
    with monkeypatch.context() as mp_bytes:
        mp_bytes.setattr(calibration_route, "MAX_RESPONSE_BYTES", 64)
        r413_bytes = client.get("/api/workbench/v1/calibration")
    assert r413_bytes.status_code == 413
    assert set(read_tokens) == before_tokens

    # 3) 同一零件 10 道模板在冷读 candidate_instance_rows 只传 1 个去重后的 'P1'。
    from web.read_cache import get_read_cache

    get_read_cache(client.application).clear()
    seen_part_lists = []
    orig_candidates = WorkbenchCalibrationQueryRepository.candidate_instance_rows
    with monkeypatch.context() as mp_dedup:
        mp_dedup.setattr(
            WorkbenchCalibrationQueryRepository,
            "candidate_instance_rows",
            lambda repo, part_numbers, template_refs, limit: (
                seen_part_lists.append(list(part_numbers)),
                orig_candidates(repo, part_numbers, template_refs, limit),
            )[1],
        )
        ok_list = client.get("/api/workbench/v1/calibration")
    assert ok_list.status_code == 200
    assert seen_part_lists == [["P1"]]

    # 4) 精确 32 字节占位票：临界精确响应长度下首读与带票续读均为 200，少 1 字节首读 413 且零签票。
    exact_len = len(ok_list.data)
    client.application.extensions.pop(_EXTENSION_KEY, None)
    with monkeypatch.context() as mp_exact:
        mp_exact.setattr(calibration_route, "MAX_RESPONSE_BYTES", exact_len)
        first_exact = client.get("/api/workbench/v1/calibration")
        assert first_exact.status_code == 200 and len(first_exact.data) == exact_len
        follow_exact = client.get(
            "/api/workbench/v1/calibration",
            query_string={"snapshot_ref": first_exact.get_json()["meta"]["snapshot_ref"]},
        )
        assert follow_exact.status_code == 200 and len(follow_exact.data) == exact_len
    client.application.extensions.pop(_EXTENSION_KEY, None)
    with monkeypatch.context() as mp_tight:
        mp_tight.setattr(calibration_route, "MAX_RESPONSE_BYTES", exact_len - 1)
        tight_resp = client.get("/api/workbench/v1/calibration")
    assert tight_resp.status_code == 413
    assert "workbench-read-v1" not in client.application.extensions.get(_EXTENSION_KEY, {})


def test_calibration_base_set_summary_and_status_filters_with_method_params(ready_adoption_case):
    """底集卡片计数（保留除 status 外其他筛选）+ collecting/has_samples 状态扩展 + 动态参数与差额文案。"""
    import csv
    import io

    from core.models.workbench_calibration import MAX_SAMPLES, METHOD_VERSION, MIN_SAMPLES
    from core.services.process.workflow_settlement import settle_part_workflows

    case = ready_adoption_case
    # 模板 1（seq=1, Turning）已有 5 条合格完工记录（suggested，且偏差 > 20%）
    # 新增模板 2（seq=2, Milling）：给它造 2 条合格完工记录 -> insufficient_data 且属于 collecting / has_samples
    # 新增模板 3（seq=3, Drilling）：0 条完工记录 -> insufficient_data 但不属于 collecting / has_samples
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        case.conn.execute("INSERT INTO OpTypes(op_type_id, name) VALUES ('T2', 'Milling')")
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'T2')")
        case.conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
            "VALUES ('P1', 2, 'T2', 'Milling', 'internal', 0, 5400000000)"
        )
        case.conn.execute("INSERT INTO OpTypes(op_type_id, name) VALUES ('T3', 'Drilling')")
        case.conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
            "VALUES ('P1', 3, 'T3', 'Drilling', 'internal', 0, 3600000000)"
        )
        settle_part_workflows(case.conn, ["P1"], now=NOW)
    tpl2_id = case.conn.execute("SELECT id FROM PartOperations WHERE part_no='P1' AND seq=2").fetchone()["id"]
    tpl2_ref = case.ref("template_operation", str(tpl2_id))
    # 通过真实模板复制路径造 2 个批次，并只给它们的 seq=2（Milling）完整报工
    milling_ops = []
    for idx in (1, 2):
        create(case, f"COL-{idx}", quantity=10)
        op_id = case.conn.execute(
            "SELECT id FROM BatchOperations WHERE batch_id=? AND seq=2", (f"COL-{idx}",)
        ).fetchone()[0]
        milling_ops.append(op_id)
    case.plan(10, milling_ops)
    for op_id in milling_ops:
        case.command(
            "create",
            case.task(10, op_id),
            case.values(
                10,
                effective_processing_hours=2.0,
                actual_start="2026-09-09T08:00:00",
                actual_end="2026-09-09T10:00:00",
            ),
        )
    client, _ = _calibration_client(case)

    # 1. 全量列表：方法参数由 method 单源交付（顶层与行级不重复 min_samples/max_samples），保留 method_version
    all_resp = client.get("/api/workbench/v1/calibration")
    assert all_resp.status_code == 200
    all_data = all_resp.get_json()["data"]
    assert "min_samples" not in all_data and "max_samples" not in all_data
    assert all_data["method_version"] == METHOD_VERSION
    assert all_data["method"]["version"] == METHOD_VERSION
    assert all_data["method"]["min_samples"] == MIN_SAMPLES
    assert all_data["method"]["max_samples"] == MAX_SAMPLES
    assert all("min_samples" not in row and "max_samples" not in row for row in all_data["items"])
    assert str(MIN_SAMPLES) in all_data["method"]["rule_summary"]
    assert str(MAX_SAMPLES) in all_data["method"]["rule_summary"]
    assert all_data["summary"] == {
        "total": 3,
        "suggested": 1,
        "collecting": 1,
        "insufficient_data": 2,
        "over_20_percent": 1,
    }
    assert all_data["page"]["total"] == 3
    by_label = {row["operation_label"]: row for row in all_data["items"]}
    assert by_label["Turning"]["sample_gap_message"] is None
    assert by_label["Turning"]["missing_sample_count"] == 0
    assert by_label["Milling"]["missing_sample_count"] == MIN_SAMPLES - 2
    assert "已有 2 条" in by_label["Milling"]["sample_gap_message"]
    assert f"还差 {MIN_SAMPLES - 2} 条" in by_label["Milling"]["sample_gap_message"]
    assert by_label["Drilling"]["missing_sample_count"] == MIN_SAMPLES
    assert f"还差 {MIN_SAMPLES} 条" in by_label["Drilling"]["sample_gap_message"]

    # 2. 按 status=collecting 快筛：表格仅 1 条（page.total == 1），顶部底集卡片不归零！
    col_resp = client.get("/api/workbench/v1/calibration", query_string={"status": "collecting"})
    assert col_resp.status_code == 200
    col_body = col_resp.get_json()
    col_data = col_body["data"]
    assert col_data["page"]["total"] == 1
    assert [row["operation_label"] for row in col_data["items"]] == ["Milling"]
    assert col_data["summary"] == all_data["summary"]
    col_exp = client.get(
        "/api/workbench/v1/calibration/export",
        query_string={"status": "collecting", "format": "csv", "snapshot_ref": col_body["meta"]["snapshot_ref"]},
    )
    assert col_exp.status_code == 200
    assert col_exp.headers["X-Workbench-Row-Count"] == "1"
    col_rows = list(csv.DictReader(io.StringIO(col_exp.data.decode("utf-8-sig"))))
    assert len(col_rows) == 1 and col_rows[0]["工序名称"] == "Milling"
    assert "状态：积累中" in col_rows[0]["筛选范围"]

    # 3. 按 status=has_samples 快筛：命中 Turning + Milling（page.total == 2），底集不归零
    has_resp = client.get("/api/workbench/v1/calibration", query_string={"status": "has_samples"})
    assert has_resp.status_code == 200
    has_body = has_resp.get_json()
    assert has_body["data"]["page"]["total"] == 2
    assert {row["operation_label"] for row in has_body["data"]["items"]} == {"Turning", "Milling"}
    assert has_body["data"]["summary"] == all_data["summary"]
    has_exp = client.get(
        "/api/workbench/v1/calibration/export",
        query_string={"status": "has_samples", "format": "csv", "snapshot_ref": has_body["meta"]["snapshot_ref"]},
    )
    assert has_exp.status_code == 200
    assert has_exp.headers["X-Workbench-Row-Count"] == "2"
    has_rows = list(csv.DictReader(io.StringIO(has_exp.data.decode("utf-8-sig"))))
    assert "状态：已有可用记录" in has_rows[0]["筛选范围"]

    # 4. 详情接口携带 method 与动态差额文案
    detail_resp = client.get(
        "/api/workbench/v1/calibration/" + tpl2_ref,
        query_string={"status": "collecting", "snapshot_ref": col_body["meta"]["snapshot_ref"]},
    )
    assert detail_resp.status_code == 200
    detail_data = detail_resp.get_json()["data"]
    assert "min_samples" not in detail_data and "max_samples" not in detail_data
    assert detail_data["method"]["min_samples"] == MIN_SAMPLES
    assert detail_data["suggestion"]["sample_gap_message"] == by_label["Milling"]["sample_gap_message"]
    assert all("execution_operation_ref" not in sample and sample["sample_ref"] for sample in detail_data["samples"])

    # 5. 叠加 query 筛选后底集随之收缩，再点 status=collecting 仍保持收缩后的底集计数
    narrow = client.get("/api/workbench/v1/calibration", query_string={"query": "Milling", "status": "collecting"})
    assert narrow.status_code == 200
    assert narrow.get_json()["data"]["summary"]["total"] == 1
    assert narrow.get_json()["data"]["summary"]["collecting"] == 1
    assert narrow.get_json()["data"]["summary"]["suggested"] == 0
    assert narrow.get_json()["data"]["page"]["total"] == 1


def test_calibration_qualification_single_source_for_external_unknown_and_internal_shortfall(lineage_case):
    """定额校准资格单源：外协与来源未确认模板直接定型来源不可校准（missing_sample_count/sample_gap_message 置空），
    列表、详情与采用预检共用 build_suggestion 产出的同一份 blocked_reasons。"""
    from core.models.workbench_calibration import MIN_SAMPLES

    case = lineage_case
    conn = case.conn
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','电镀','external')")
        conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','外协厂')")
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
        conn.execute(
            "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
            "VALUES ('EG-QUAL','P1',2,2,'separate',NULL,'S1')"
        )
        ext_tpl_id = conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,ext_us) "
            "VALUES ('P1',2,'EXT','电镀','external','S1','EG-QUAL',172800000000)"
        ).lastrowid
        unk_tpl_id = conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES ('P1',3,'T1','未确认工序',NULL,0,3600000000)"
        ).lastrowid
        short_tpl_id = conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES ('P1',4,'T1','待积累自制','internal',0,3600000000)"
        ).lastrowid
    ext_ref = case.ref("template_operation", str(ext_tpl_id))
    unk_ref = case.ref("template_operation", str(unk_tpl_id))
    short_ref = case.ref("template_operation", str(short_tpl_id))

    client, snapshot_ref = _calibration_client(case)
    listing = client.get("/api/workbench/v1/calibration").get_json()["data"]
    by_ref = {row["template_operation_ref"]: row for row in listing["items"]}
    adopt_svc = service(conn)

    # 1. 外协与来源未确认模板：先判来源资格，不生成「还差 N 条」差额，列表/详情/预检/确认同一 blocked_reasons
    for ref, expected_fragment in ((ext_ref, "外协"), (unk_ref, "自制加工工序")):
        list_row = by_ref[ref]
        assert list_row["missing_sample_count"] is None
        assert list_row["sample_gap_message"] is None
        assert [item["code"] for item in list_row["blocked_reasons"]] == ["processing_basis_unconfirmed"]
        assert expected_fragment in list_row["blocked_reasons"][0]["message"]
        assert "还差" not in list_row["blocked_reasons"][0]["message"]

        detail = client.get(
            f"/api/workbench/v1/calibration/{ref}", query_string={"snapshot_ref": snapshot_ref}
        ).get_json()["data"]["suggestion"]
        assert detail["missing_sample_count"] is None
        assert detail["sample_gap_message"] is None
        assert detail["blocked_reasons"] == list_row["blocked_reasons"]

        preview = adopt_svc.preview(ref)
        assert preview["validation"] == {"can_adopt": False, "issues": list_row["blocked_reasons"]}
        assert preview["write_context"]["blocked_reasons"] == list_row["blocked_reasons"]

    # 2. 自制但记录不足模板：列表/详情/预检共用同一 insufficient_samples 与动态差额文案
    short_row = by_ref[short_ref]
    assert short_row["missing_sample_count"] == MIN_SAMPLES
    assert short_row["sample_gap_message"] == short_row["blocked_reasons"][0]["message"]
    assert [item["code"] for item in short_row["blocked_reasons"]] == ["insufficient_samples"]
    short_preview = adopt_svc.preview(short_ref)
    assert short_preview["validation"] == {"can_adopt": False, "issues": short_row["blocked_reasons"]}
