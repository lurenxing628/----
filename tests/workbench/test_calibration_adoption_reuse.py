"""Adoption reuses its canonical evidence and current template transaction facts."""

from collections import Counter

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models import workbench_calibration_adoption as evidence_model
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.calibration import adoption_evidence
from core.services.workbench.calibration.adoption_policy import adopt_checked_quota
from data.repositories.workbench_calibration_adoption_repo import WorkbenchCalibrationAdoptionRepository
from tests.workbench.calibration_adoption_support import INTENT, KEY, PREVIEW_INTENT, service, token
from tests.workbench.calibration_adoption_support import adoption_case as _adoption_case  # noqa: F401
from tests.workbench.calibration_adoption_support import ready_adoption_case as _ready_case  # noqa: F401
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.template_lineage_support import calibration, create, instance_for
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
    assert actual["unit_hours"] == result["data"]["new_unit_hours"] == 3.0
    assert type(actual["unit_hours"]) is type(result["data"]["new_unit_hours"]) is float
    assert actual["template_revision"] == result["data"]["template_revision_after"]


def test_same_quota_keeps_template_revision_and_all_current_facts(ready_adoption_case):
    case = ready_adoption_case
    repo = WorkbenchCalibrationAdoptionRepository(case.conn)
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        template = repo.template(case.template_ref)
        assert template is not None
        before = case.conn.total_changes
        after = adopt_checked_quota(repo, template, template["unit_hours"])
        assert after == template
        assert case.conn.total_changes == before
        stored = repo.template(case.template_ref)
        assert stored is not None
        assert stored == after


def test_evidence_limit_still_uses_the_complete_utf8_document(ready_adoption_case, monkeypatch):
    case = ready_adoption_case
    intent = {**PREVIEW_INTENT, "reason": "核对完工记录后采用"}
    with TransactionManager(case.conn).transaction():
        facts = adoption_evidence.read_evidence_facts(case.conn, service(case.conn).repo,
                                                      case.template_ref, service(case.conn).clock)
    document = adoption_evidence.build_evidence(facts, intent).audit_document()
    byte_size = len(document.encode("utf-8"))
    assert byte_size > len(document)
    monkeypatch.setattr(adoption_evidence, "MAX_EVIDENCE_BYTES", len(document))
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        service(case.conn).preview(case.template_ref, intent)
    assert rejected.value.code == "query_too_large" and rejected.value.status == 413
    monkeypatch.setattr(adoption_evidence, "MAX_EVIDENCE_BYTES", byte_size)
    assert service(case.conn).preview(case.template_ref, intent)["validation"]["can_adopt"]


def test_calibration_reads_reports_and_complete_history_in_one_join(ready_adoption_case):
    case = ready_adoption_case
    original = case.report_projection(case.reports[0]["report_ref"])
    case.command("correct", original.report_ref,
                 {"remark": "Checked the complete history", "original_revision_ref": original.revision_ref,
                  "reason": "Verified the production record", "declared_operator": "Reviewer"})
    statements = []
    case.conn.set_trace_callback(statements.append)
    try:
        preview = service(case.conn).preview(case.template_ref, PREVIEW_INTENT)
    finally:
        case.conn.set_trace_callback(None)
    reads = [sql for sql in statements if "FROM WorkbenchProductionReports" in sql]
    assert len(reads) == 1
    assert "JOIN WorkbenchProductionReportRevisions" in reads[0]
    assert "LEFT JOIN WorkbenchProductionReportRevisions" not in reads[0]
    sample = next(row for row in preview["samples"] if original.report_ref in row["report_refs"])
    assert len(sample["reports"][0]["correction_history"]) == 2
    assert preview["validation"]["can_adopt"]


def test_calibration_rejects_report_history_over_read_limit(ready_adoption_case, monkeypatch):
    from core.services.execution import ledger_reader

    case = ready_adoption_case
    monkeypatch.setattr(ledger_reader, "MAX_FACT_ROWS", len(case.reports) - 1)
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        service(case.conn).preview(case.template_ref, PREVIEW_INTENT)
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

    cal = WorkbenchCalibrationService(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as stale:
        with cal.read_snapshot():
            cal.read_bound(
                CalibrationQuery(part_ref=part_ref),
                bind_snapshot=lambda _content: (_ for _ in ()).throw(
                    WorkbenchCommandRejected("snapshot_stale", "stale", 409)
                ),
            )
    assert stale.value.code == "snapshot_stale"
    assert calls["part_identity"] == 0 and calls["template_rows"] == 0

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
        snapshot, read = cal.read_bound(query, bind_snapshot=bind)
        assert calls["part_identity"] == 1 and calls["template_rows"] == 1
        assert calls["report_to_dict"] == 0 and calls["correction_history"] == 0
    facts = evaluate_calibration(read, as_of=NOW)
    list_data = calibration_workspace(facts, query, clamp_page=True)
    selected = export_suggestions(facts, query)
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
    monkeypatch.setattr(WorkbenchExecutionRepository, "task_rows",
                        lambda *_: pytest.fail("calibration samples never need the current plan's tasks"))
    with cal.read_snapshot() as ledger_scope:
        detail = cal.read_detail(
            ledger_scope,
            CalibrationQuery(part_ref=part_ref),
            case.template_ref,
            bind_snapshot=bind,
        )
    detail_data = suggestion_detail(detail, CalibrationQuery(part_ref=part_ref), as_of=NOW)
    assert calls["template_rows"] == 0 and calls["template_row"] == 2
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


def test_export_without_selected_samples_uses_only_the_first_read(lineage_case, monkeypatch):
    """命中的建议都没有选中样本：第一段读取已按快照编号核对过，导出不再开续读、不点查报工版本。"""
    import csv
    import io

    from core.services.workbench.calibration.facts import CalibrationFacts
    from data.repositories.workbench_calibration_query_repo import WorkbenchCalibrationQueryRepository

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
            "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_days,supplier_id) "
            "VALUES ('EG1','P1',2,2,'separate',NULL,'S1')"
        )
        ext_template_id = conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,ext_days) "
            "VALUES ('P1',2,'EXT','Heat treatment','external','S1','EG1',2)"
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
        case.values(
            10,
            effective_processing_hours=None,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-10T08:00:00",
            actual_machine_ref=None,
            actual_operator_ref=None,
        ),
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
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_hours,unit_hours) "
        "VALUES ('P1',?,'T1','Turning','internal',0,1)",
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

    # 3) 同一零件 10 道模板在 candidate_instance_rows 只传 1 个去重后的 'P1'。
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
