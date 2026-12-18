"""HTTP method/input boundaries, three-timepoint fidelity, idempotent replay and adoption history."""

import sqlite3
from datetime import date, datetime

import pytest
from flask import Blueprint, g

from core.errors import AppError, ErrorCode
from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.trial.adoption import WorkbenchTrialAdoptionService
from core.services.workbench.trial.adoption_history import WorkbenchTrialAdoptionHistoryService
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.trial_adoption_support import BASE, INTENT, KEY, api, preview, saved_scenario
from tests.workbench.trial_adoption_support import service as adoption_service
from tests.workbench.trial_adoption_support import trial_case as trial_case
from tests.workbench.trial_support import (
    candidate,
    changed,
    create,
    official,
    read_scenario,
    snapshot,
    written_scenario,
)
from tests.workbench.trial_support import service as trial_service
from web.routes.workbench.read_context import bind_read_snapshot


def test_real_http_preview_confirm_and_receipt(trial_case):
    case = trial_case
    saved = saved_scenario(case)
    client = api(case)
    path = BASE + saved["scenario_ref"]
    before = snapshot(case.conn)
    response = client.post(path + "/adopt-preview", json={})
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    preview_payload = response.get_json()
    assert preview_payload["meta"]["snapshot_ref"] is None and "." not in preview_payload["meta"]["as_of"]
    preview_data = preview_payload["data"]
    assert preview_data["scenario_ref"] == saved["scenario_ref"] and preview_data["draft_ref"] == saved["draft_ref"]
    assert preview_data["impact_summary"] == saved["impact_summary"] == {
        "red": 0, "orange": 0, "yellow": 1, "green": 0, "neutral": 0,
    }
    assert preview_data["validation"]["can_adopt"] and snapshot(case.conn) == before
    body = {"write_token": preview_data["write_context"]["write_token"], "request_key": KEY, "input": INTENT}
    response = client.post(path + "/adopt", json=body)
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert "data_context_ref" not in preview_data
    replay_resp = client.post(path + "/adopt", json={**body, "write_token": "expired"})
    assert replay_resp.status_code == 200 and replay_resp.get_json() == {**result, "replayed": True}
    history_entry = case.conn.execute(
        "SELECT entry_ref, timeline, source_kind, scenario_ref, draft_ref, plan_ref, plan_version, receipt_ref "
        "FROM WorkbenchHistoryEntries WHERE request_key=?",
        (KEY,),
    ).fetchone()
    assert history_entry is not None
    assert history_entry["entry_ref"] == "adoption:" + result["receipt_ref"]
    assert history_entry["timeline"] == "official"
    assert history_entry["source_kind"] == "trial_adoption"
    assert history_entry["scenario_ref"] == saved["scenario_ref"]
    assert history_entry["draft_ref"] == saved["draft_ref"]
    assert history_entry["plan_ref"] == result["data"]["official_plan"]["plan_ref"]
    assert history_entry["plan_version"] == result["data"]["official_plan"]["version"]
    assert history_entry["receipt_ref"] == result["receipt_ref"]

    before, changes = snapshot(case.conn), case.conn.total_changes
    history, history_state = WorkbenchTrialAdoptionHistoryService(case.conn).read(
        saved["scenario_ref"], status="all", page=1, size=20, bind_snapshot=lambda _scope, content: content
    )
    assert snapshot(case.conn) == before and case.conn.total_changes == changes
    with case.app.app_context():
        assert bind_read_snapshot(history["scope"], history_state, as_of=datetime(2026, 10, 18, 4, 0))["snapshot_ref"]
    entry = history["items"][0]
    assert entry["adoption"]["reason"] == INTENT["reason"]
    assert entry["adoption"]["declared_operator"] == INTENT["declared_operator"]
    assert "evidence_gaps" not in entry
    history_row = case.conn.execute(
        "SELECT source_kind, source_ref, draft_ref FROM ScheduleHistory WHERE version=?",
        (result["data"]["official_plan"]["version"],),
    ).fetchone()
    assert history_row["source_kind"] == "trial_adoption"
    assert history_row["source_ref"] == saved["scenario_ref"]
    assert history_row["draft_ref"] == saved["draft_ref"]
    assert client.get(path + "/adopt").status_code == 405


@pytest.mark.parametrize(("field", "value"), [("reason", ""), ("declared_operator", "a\x00b")])
def test_http_trial_adopt_rejection_points_at_the_reason_or_operator_field(trial_case, field, value):
    case = trial_case
    saved = saved_scenario(case)
    client = api(case)
    path = BASE + saved["scenario_ref"]
    token = client.post(path + "/adopt-preview", json={}).get_json()["data"]["write_context"]["write_token"]
    before = snapshot(case.conn)
    response = client.post(path + "/adopt", json={"write_token": token, "request_key": KEY, "input": {**INTENT, field: value}})
    assert response.status_code == 422, response.get_json()
    error = response.get_json()["error"]
    message = "采用原因或声明操作人为空、过长或含无效字符。"
    assert (error["code"], error["message"], error["fields"]) == ("invalid_input", message, [{"path": field, "message": message}])
    assert snapshot(case.conn) == before


def test_http_trial_adopt_without_reason_records_one_default_note_in_receipt_and_history(trial_case):
    import json

    case = trial_case
    saved = saved_scenario(case)
    client = api(case)
    path = BASE + saved["scenario_ref"]
    token = client.post(path + "/adopt-preview", json={}).get_json()["data"]["write_context"]["write_token"]
    response = client.post(path + "/adopt", json={"write_token": token, "request_key": KEY,
                                                  "input": {"declared_operator": "计划员"}})
    assert response.status_code == 200, response.get_json()
    admitted = {"reason": "正式采用试调方案", "declared_operator": "计划员"}
    stored = case.conn.execute("SELECT input_json FROM WorkbenchCommandReceipts WHERE request_key=?", (KEY,)).fetchone()[0]
    assert json.loads(stored) == admitted
    head = case.conn.execute("SELECT reason, declared_operator FROM ScheduleHistory WHERE request_key=?", (KEY,)).fetchone()
    assert tuple(head) == (admitted["reason"], admitted["declared_operator"])
    history, _state = WorkbenchTrialAdoptionHistoryService(case.conn).read(
        saved["scenario_ref"], status="all", page=1, size=20, bind_snapshot=lambda _scope, content: content
    )
    adoption = history["items"][0]["adoption"]
    assert (adoption["reason"], adoption["declared_operator"]) == (admitted["reason"], admitted["declared_operator"])


def test_http_trial_adopt_rejects_the_retired_confirm_key(trial_case):
    case = trial_case
    saved = saved_scenario(case)
    client = api(case)
    path = BASE + saved["scenario_ref"]
    token = client.post(path + "/adopt-preview", json={}).get_json()["data"]["write_context"]["write_token"]
    before = snapshot(case.conn)
    response = client.post(path + "/adopt", json={"write_token": token, "request_key": KEY,
                                                  "input": {**INTENT, "confirm": True}})
    assert response.status_code == 400, response.get_json()
    assert response.get_json()["error"]["code"] == "invalid_input"
    assert snapshot(case.conn) == before


def test_trial_adoption_preserves_three_timepoint_resource_labels(trial_case):
    """Source (T1), draft admission (T2) and scenario save (T3) labels remain distinct across post-save renames."""
    case = trial_case
    case.conn.execute("UPDATE OpTypes SET category='both', name='Turning T1' WHERE op_type_id='T1'")
    case.conn.execute("UPDATE Machines SET name='Lathe 1 T1' WHERE machine_id='M1'")
    case.conn.execute("UPDATE Machines SET name='Lathe 2 T1' WHERE machine_id='M2'")
    case.conn.execute("UPDATE Operators SET name='Operator 1 T1' WHERE operator_id='O1'")
    case.conn.execute("UPDATE Operators SET name='Operator 2 T1' WHERE operator_id='O2'")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES ('S1','Supplier T1',86400000000)")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    op2_id = case.operation(seq=2, setup_us=0, unit_us=HOUR_US)
    with TransactionManager(case.conn).transaction():
        writer = TemplateLineageWriter(case.conn)
        cursor = case.conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,"
            "ext_us,setup_us,unit_us) VALUES ('P1',3,'T1','Turning','external','S1',86400000000,0,0)"
        )
        facts = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat())).load()
        rows = [row for row in facts["PartOperations"] if row["id"] == cursor.lastrowid]
        groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == "P1"}
        prepared_tpl = writer.prepare_templates(rows, facts=facts, groups=groups)
        writer.copy_prepared_templates([TemplateCopyTarget("B1", prepared_tpl)])
        ext_op_id = case.conn.execute("SELECT id FROM BatchOperations WHERE batch_id='B1' AND seq=3").fetchone()[0]
    case.conn.commit()

    # T1: Run and persist immutable candidate under T1 labels.
    base_intent = candidate(case)

    # Between T1 and T2: rename resources before creating the trial draft.
    case.conn.execute("UPDATE OpTypes SET name='Turning T2' WHERE op_type_id='T1'")
    case.conn.execute("UPDATE Machines SET name='Lathe 1 T2' WHERE machine_id='M1'")
    case.conn.execute("UPDATE Machines SET name='Lathe 2 T2' WHERE machine_id='M2'")
    case.conn.execute("UPDATE Operators SET name='Operator 1 T2' WHERE operator_id='O1'")
    case.conn.execute("UPDATE Operators SET name='Operator 2 T2' WHERE operator_id='O2'")
    case.conn.execute("UPDATE Suppliers SET name='Supplier T2' WHERE supplier_id='S1'")
    case.conn.commit()

    # T2: Create trial draft; move op2 onto M2/O2 (new_slot=True) while keeping op1 and ext_op unchanged.
    draft = create(case, base_intent, key="three-timepoint-create-01")
    op2_index = next(idx for idx, task in enumerate(draft["tasks"]) if task["sequence"] == 2)
    adjusted = changed(
        case,
        draft,
        task=op2_index,
        start="2026-09-09T11:00:00",
        machine="M2",
        operator="O2",
        key="three-timepoint-change-01",
    )
    ext_index = next(idx for idx, task in enumerate(adjusted["tasks"]) if task["sequence"] == 3)
    adjusted = changed(
        case,
        adjusted,
        task=ext_index,
        start="2026-09-09T14:00:00",
        machine=None,
        operator=None,
        key="three-timepoint-change-02",
    )
    assert adjusted["validation"]["constraints_status"] == "valid", adjusted["validation"]

    # T3: Save scenario and adopt into Official Plan.
    saved = trial_service(case.conn).save(
        adjusted["draft_ref"],
        {"name": "Three-timepoint scenario"},
        adjusted["write_context"]["write_token"],
        "three-timepoint-save-01",
    )["data"]
    token = preview(case, saved)
    adopted = adoption_service(case.conn).adopt(
        saved["scenario_ref"], token, "three-timepoint-adopt-01", INTENT
    )
    version = adopted["data"]["official_plan"]["version"]
    by_op = {
        row["op_id"]: dict(row)
        for row in case.conn.execute(
            "SELECT op_id, machine_label, operator_label, supplier_label, op_type_label "
            "FROM Schedule WHERE version=?",
            (version,),
        ).fetchall()
    }
    # Retained internal op1: T2 draft machine/operator labels + T1 source op_type label.
    assert by_op[case.op_id]["machine_label"] == "Lathe 1 T2"
    assert by_op[case.op_id]["operator_label"] == "Operator 1 T2"
    assert by_op[case.op_id]["op_type_label"] == "Turning T1"
    # Newly scheduled internal op2: T3 scenario save resources_json labels.
    assert by_op[op2_id]["machine_label"] == "Lathe 2 T2"
    assert by_op[op2_id]["operator_label"] == "Operator 2 T2"
    assert by_op[op2_id]["op_type_label"] == "Turning T2"
    # External op3: supplier_id unchanged, freezes T1 source supplier label.
    assert by_op[ext_op_id]["supplier_label"] == "Supplier T1"

    # T4: Post-save renames do not drift reopened saved scenario resources.
    case.conn.execute("UPDATE Machines SET name='Lathe 2 T4' WHERE machine_id='M2'")
    case.conn.execute("UPDATE Operators SET name='Operator 2 T4' WHERE operator_id='O2'")
    case.conn.commit()
    reopened = read_scenario(case.conn, saved["scenario_ref"])
    machines_by_code = {item["business_code"]: item["label"] for item in reopened["resources"]["machines"]}
    operators_by_code = {item["business_code"]: item["label"] for item in reopened["resources"]["operators"]}
    assert machines_by_code["M2"] == "Lathe 2 T2"
    assert operators_by_code["O2"] == "Operator 2 T2"

    # Official-plan-based trial: rename OpTypes(T1) and Suppliers(S1) before creating draft from v1;
    # unchanged operations in v2 must retain v1's frozen source-time op_type_label and supplier_label.
    case.conn.execute("UPDATE OpTypes SET name='Turning T4' WHERE op_type_id='T1'")
    case.conn.execute("UPDATE Suppliers SET name='Supplier T4' WHERE supplier_id='S1'")
    case.conn.commit()
    official_draft = create(
        case,
        {"base": {"plan_ref": adopted["data"]["official_plan"]["plan_ref"]}},
        key="three-timepoint-create-02",
    )
    official_saved = trial_service(case.conn).save(
        official_draft["draft_ref"],
        {"name": "Official-base three-timepoint scenario"},
        official_draft["write_context"]["write_token"],
        "three-timepoint-save-02",
    )["data"]
    official_token = preview(case, official_saved)
    adopted_v2 = adoption_service(case.conn).adopt(
        official_saved["scenario_ref"], official_token, "three-timepoint-adopt-02", INTENT
    )
    version_v2 = adopted_v2["data"]["official_plan"]["version"]
    by_op_v2 = {
        row["op_id"]: dict(row)
        for row in case.conn.execute(
            "SELECT op_id, machine_label, operator_label, supplier_ref, supplier_label, op_type_label "
            "FROM Schedule WHERE version=?",
            (version_v2,),
        ).fetchall()
    }
    assert by_op_v2[case.op_id]["op_type_label"] == "Turning T1"
    assert by_op_v2[op2_id]["op_type_label"] == "Turning T2"
    # The external operation's type is its archived operation's too, frozen at the source time like the others.
    assert by_op_v2[ext_op_id]["op_type_label"] == "Turning T1"
    assert by_op_v2[ext_op_id]["supplier_label"] == "Supplier T1"
    assert by_op_v2[ext_op_id]["supplier_ref"] == case.ref("supplier", "S1")


def test_trial_adoption_history_stale_snapshot_short_circuits_without_decoding_scenario_rows(trial_case):
    from web.routes.workbench.trial_adoption_history import register_trial_adoption_history_routes

    case = trial_case
    case.app.config["SECRET_KEY"] = "temporary-trial-adoption-history"
    saved = saved_scenario(case)
    client = api(case)
    history_bp = Blueprint("trial_adoption_history_routes", __name__)
    register_trial_adoption_history_routes(history_bp)
    case.app.register_blueprint(history_bp)

    statements = []

    @case.app.before_request
    def trace_db():
        g.db.set_trace_callback(statements.append)

    path = BASE + saved["scenario_ref"]
    token = client.post(path + "/adopt-preview", json={}).get_json()["data"]["write_context"]["write_token"]
    adopted = client.post(path + "/adopt", json={"write_token": token, "request_key": KEY, "input": INTENT})
    assert adopted.status_code == 200

    first = client.get(path + "/adoption-history")
    assert first.status_code == 200, first.get_json()
    assert client.get(path + "/adoption-history", query_string={"status": "unavailable"}).status_code == 400
    stale_snapshot_ref = first.get_json()["meta"]["snapshot_ref"]
    assert stale_snapshot_ref

    statements.clear()
    beyond_page = client.get(path + "/adoption-history", query_string={"snapshot_ref": stale_snapshot_ref, "page": "2"})
    assert beyond_page.status_code == 400
    assert beyond_page.get_json()["error"]["code"] == "invalid_input"
    beyond_queries = [sql.upper() for sql in statements if sql.upper().startswith("SELECT")]
    assert beyond_queries, statements
    assert not any("SNAPSHOT_JSON" in sql or "RESOURCES_JSON" in sql for sql in beyond_queries)

    case.plan(3, [case.op_id])
    case.conn.commit()

    statements.clear()
    stale = client.get(path + "/adoption-history", query_string={"snapshot_ref": stale_snapshot_ref, "page": "2"})
    assert stale.status_code == 409
    assert stale.get_json()["error"]["code"] == "snapshot_stale"
    stale_queries = [sql.upper() for sql in statements if sql.upper().startswith("SELECT")]
    assert stale_queries, statements
    assert sum("WORKBENCHTRIALSCENARIOROWS" in sql for sql in stale_queries) == 0
    assert not any("SNAPSHOT_JSON" in sql or "RESOURCES_JSON" in sql for sql in stale_queries)
    assert not any("ADMISSION_JSON" in sql or "VALIDATION_JSON" in sql for sql in stale_queries)


@pytest.mark.parametrize("injected", [AppError(ErrorCode.DB_QUERY_ERROR, "注入的存储失败"), RuntimeError("注入的未预期失败")])
def test_http_adopt_unexpected_failure_returns_500_storage_failure(trial_case, monkeypatch, injected):
    case = trial_case
    saved = saved_scenario(case)
    client = api(case)
    path = BASE + saved["scenario_ref"]
    token = client.post(path + "/adopt-preview", json={}).get_json()["data"]["write_context"]["write_token"]

    def fail(*_args, **_kwargs):
        raise injected

    monkeypatch.setattr(WorkbenchTrialAdoptionService, "preview", fail)
    read = client.post(path + "/adopt-preview", json={})
    assert read.status_code == 500
    assert read.get_json()["committed"] is False and "request_key" not in read.get_json()["error"]
    monkeypatch.setattr(WorkbenchTrialAdoptionService, "adopt", fail)
    response = client.post(path + "/adopt", json={"write_token": token, "request_key": KEY, "input": INTENT})
    assert response.status_code == 500
    error = response.get_json()["error"]
    assert response.get_json()["committed"] is False and error["code"] == "storage_failure" and error["retryable"] is True
    assert "result_target" not in error


def test_official_point_event_trial_adopts_after_batch_priority_updated(trial_case):
    """正式计划含普通自制工序与零工时点事件工序，经批次接口改优先级为 urgent 后建试调草稿、保存并正式采用成功。"""
    from tests.workbench.execution_ledger_support import publish_official_plan
    from web.routes.workbench.batches import register_batch_routes

    case = trial_case
    point_op = case.operation(seq=2, setup_us=0, unit_us=0)
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": point_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T11:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
        ],
    )
    case.conn.commit()

    batch_bp = Blueprint("cq_trial_adoption_batches", __name__)
    register_batch_routes(batch_bp)
    case.app.register_blueprint(batch_bp)
    client = api(case)

    batch_ref = case.ref("batch", "B1")
    batch_detail = client.get(f"/api/workbench/v1/entities/batch/{batch_ref}")
    assert batch_detail.status_code == 200, batch_detail.get_json()
    detail_data = batch_detail.get_json()["data"]
    updated = client.post(
        f"/api/workbench/v1/entities/batch/{batch_ref}/update",
        json={
            "request_key": "batch-priority-urgent-0001",
            "write_token": detail_data["write_context"]["write_token"],
            "input": {"fields": {"priority": "urgent"}},
        },
    )
    assert updated.status_code == 200, updated.get_json()
    assert updated.get_json()["result"] == "committed"

    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="trial-point-urgent-create-01")
    normal_idx = next(idx for idx, task in enumerate(draft["tasks"]) if task["start"] != task["end"])
    point_idx = next(idx for idx, task in enumerate(draft["tasks"]) if task["start"] == task["end"])
    assert all(task["priority"] == "urgent" for task in draft["tasks"])
    moved = changed(
        case,
        draft,
        task=normal_idx,
        start="2026-09-09T09:00:00",
        machine="M2",
        operator="O2",
        key="trial-point-urgent-change-01",
    )
    moved = changed(
        case,
        moved,
        task=point_idx,
        start="2026-09-09T12:00:00",
        machine="M2",
        operator="O2",
        key="trial-point-urgent-change-02",
    )
    saved = trial_service(case.conn).save(
        moved["draft_ref"],
        {"name": "Point priority urgent"},
        moved["write_context"]["write_token"],
        "trial-point-urgent-save-01",
    )["data"]

    path = BASE + saved["scenario_ref"]
    preview_resp = client.post(path + "/adopt-preview", json={})
    assert preview_resp.status_code == 200, preview_resp.get_json()
    preview_data = preview_resp.get_json()["data"]
    assert preview_data["validation"]["can_adopt"] is True, preview_data["validation"]

    adopt_resp = client.post(
        path + "/adopt",
        json={
            "write_token": preview_data["write_context"]["write_token"],
            "request_key": "trial-point-urgent-adopt-01",
            "input": INTENT,
        },
    )
    assert adopt_resp.status_code == 200, adopt_resp.get_json()
    assert adopt_resp.get_json()["result"] == "committed"


def test_save_and_adopt_preview_revision_gate_and_discarded_behavior(trial_case):
    """A01：草稿 GET 返回递增正整数 revision；save-and-adopt-preview 严格校验 expected_revision，落后报 409 stale_write，
    同修订已放弃草稿仍返回 200 can_adopt=False 且 blocked_code='draft_closed'。"""
    from web.routes.workbench.trial import register_trial_routes

    case = trial_case
    trial_bp = Blueprint("a01_trial_read", __name__)
    register_trial_routes(trial_bp)
    case.app.register_blueprint(trial_bp)
    client = api(case)

    draft = create(case, key="a01-rev-create-01")
    draft_ref = draft["draft_ref"]
    draft_path = f"/api/workbench/v1/trial/drafts/{draft_ref}"

    got_1 = client.get(draft_path)
    assert got_1.status_code == 200, got_1.get_json()
    assert got_1.get_json()["data"]["revision"] == 1

    # 缺 expected_revision 或非正整数（含 bool、0、字符串）一律 400 invalid_input。
    for bad_body in ({}, {"expected_revision": True}, {"expected_revision": 0}, {"expected_revision": "1"}):
        bad = client.post(draft_path + "/save-and-adopt-preview", json=bad_body)
        assert bad.status_code == 400, (bad_body, bad.get_json())
        assert bad.get_json()["error"]["code"] == "invalid_input"

    # 另一标签页执行一次 change 使修订升至 2；旧 expected_revision=1 必须直接 409 stale_write（绝不签票）。
    moved = changed(case, draft, start="2026-09-09T13:00:00", key="a01-rev-change-01")
    got_2 = client.get(draft_path)
    assert got_2.status_code == 200
    assert got_2.get_json()["data"]["revision"] == 2
    assert moved["revision"] == 2

    stale_after_change = client.post(draft_path + "/save-and-adopt-preview", json={"expected_revision": 1})
    assert stale_after_change.status_code == 409, stale_after_change.get_json()
    assert stale_after_change.get_json()["error"]["code"] == "stale_write"
    assert "write_context" not in stale_after_change.get_json()

    # 跨标签页随后放弃草稿（修订再升至 3）：旧 expected_revision=2 仍返回 409 stale_write（不签票）。
    trial_service(case.conn).discard(
        draft_ref, {"confirm": True}, moved["write_context"]["write_token"], "a01-rev-discard-01"
    )
    got_3 = client.get(draft_path)
    assert got_3.status_code == 200
    assert got_3.get_json()["data"]["revision"] == 3

    stale_after_discard = client.post(draft_path + "/save-and-adopt-preview", json={"expected_revision": 2})
    assert stale_after_discard.status_code == 409, stale_after_discard.get_json()
    assert stale_after_discard.get_json()["error"]["code"] == "stale_write"

    # 传匹配的当前修订 3 预检已放弃草稿：返回 200、can_adopt=False、draft_closed。
    closed_preview = client.post(draft_path + "/save-and-adopt-preview", json={"expected_revision": 3})
    assert closed_preview.status_code == 200, closed_preview.get_json()
    closed_data = closed_preview.get_json()["data"]
    assert closed_data["validation"]["can_adopt"] is False
    assert [item["code"] for item in closed_data["validation"]["issues"]] == ["draft_closed"]
    assert closed_data["write_context"]["write_token"] is None
    assert [item["code"] for item in closed_data["write_context"]["blocked_reasons"]] == ["draft_closed"]


def test_stale_save_and_adopt_short_circuits_before_heavy_build_and_adopt_skips_capacity(trial_case, monkeypatch):
    """R2-A13：持旧票提交 save-and-adopt 在标量核票阶段即返回 409 stale_write，零调用 draft_archives/draft_rows；
    正式采用已有方案期间零调用 trial_capacity。"""
    from core.services.workbench.trial import adoption as trial_adoption_mod
    from core.services.workbench.trial import capacity as trial_capacity_mod
    from core.services.workbench.trial import projection as trial_projection_mod
    from core.services.workbench.trial import scenario_view as trial_scenario_view_mod
    from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

    case = trial_case
    client = api(case)
    draft = create(case, key="a14-sa-create-01")
    draft_path = f"/api/workbench/v1/trial/drafts/{draft['draft_ref']}"

    prev = client.post(draft_path + "/save-and-adopt-preview", json={"expected_revision": draft["revision"]})
    assert prev.status_code == 200, prev.get_json()
    old_token = prev.get_json()["data"]["write_context"]["write_token"]

    # 草稿发生新修改推进修订且外部又发布新正式版：必须优先返回 409 stale_write（而非 snapshot_stale），且 0 次读归档/行。
    moved = changed(case, draft, start="2026-09-09T13:00:00", key="a14-sa-change-01")
    sibling_prev = client.post(draft_path + "/save-and-adopt-preview", json={"expected_revision": moved["revision"]})
    assert sibling_prev.status_code == 200, sibling_prev.get_json()
    current_rev_token = sibling_prev.get_json()["data"]["write_context"]["write_token"]
    saved = trial_service(case.conn).save(
        moved["draft_ref"],
        {"name": "A14 正式采用方案"},
        moved["write_context"]["write_token"],
        "a14-adopt-save-01",
    )["data"]
    scenario_path = BASE + saved["scenario_ref"]

    def forbid_capacity(*_args, **_kwargs):
        raise AssertionError("正式采用已保存方案不应调用 trial_capacity")

    with monkeypatch.context() as mp:
        for mod in (trial_capacity_mod, trial_projection_mod, trial_scenario_view_mod):
            mp.setattr(mod, "trial_capacity", forbid_capacity)
        adopt_prev = client.post(scenario_path + "/adopt-preview", json={})
        assert adopt_prev.status_code == 200, adopt_prev.get_json()
        adopt_tok = adopt_prev.get_json()["data"]["write_context"]["write_token"]
        adopt_resp = client.post(
            scenario_path + "/adopt",
            json={"write_token": adopt_tok, "request_key": "a14-adopt-commit-01", "input": INTENT},
        )
    assert adopt_resp.status_code == 200, adopt_resp.get_json()
    assert adopt_resp.get_json()["result"] == "committed"

    def forbid_heavy(*_args, **_kwargs):
        raise AssertionError("旧票或异版提交 save-and-adopt 不应在标量核票/基准短路前读取 draft_archives/draft_rows 或构建方案")

    with monkeypatch.context() as mp:
        mp.setattr(WorkbenchTrialRepository, "draft_archives", forbid_heavy)
        mp.setattr(WorkbenchTrialRepository, "draft_rows", forbid_heavy)
        mp.setattr(trial_adoption_mod, "load_draft", forbid_heavy)
        mp.setattr(trial_adoption_mod, "prepare_scenario_for_adopt", forbid_heavy)
        mp.setattr(trial_adoption_mod, "encode_prepared_scenario", forbid_heavy)
        # 1) 旧修订票叠加外部新正式版：先核五标量写票，必报 409 stale_write。
        stale = client.post(
            draft_path + "/save-and-adopt",
            json={
                "write_token": old_token,
                "request_key": "a14-sa-stale-commit-01",
                "input": {"name": "旧票不应构建", "declared_operator": "计划员"},
            },
        )
        # 2) 当前修订票但正式版已前进：五标量写票通过后由 admitted_draft_scalars 定点读出的基准短路 409 snapshot_stale。
        stale_base = client.post(
            draft_path + "/save-and-adopt",
            json={
                "write_token": current_rev_token,
                "request_key": "a14-sa-stale-base-01",
                "input": {"name": "异版不应构建", "declared_operator": "计划员"},
            },
        )
    assert stale.status_code == 409, stale.get_json()
    assert stale.get_json()["error"]["code"] == "stale_write"
    assert stale_base.status_code == 409, stale_base.get_json()
    assert stale_base.get_json()["error"]["code"] == "snapshot_stale"


def test_saved_scenario_adoption_enforces_three_timepoint_execution_fidelity(trial_case):
    """A01：已存方案采用强制建稿 A == 保存 B == 现场 C 三时点执行语义一致，防止排程数量与工时账分裂。"""
    case = trial_case
    draft = create(case, official(case), key="a01-3tp-create-01")
    moved = changed(
        case, draft, start="2026-09-09T13:00:00", machine="M2", operator="O2", key="a01-3tp-change-01"
    )
    client = api(case)

    # 建稿 A(未报工 3 件) -> 现场报完 3 件(B) -> 普通保存方案 B；现场仍为 B 时由建稿门拦下 snapshot_stale。
    rep1 = case.command(
        "create",
        case.task(1, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=3.0,
        ),
    )["data"]["rows"][0]
    saved_b = trial_service(case.conn).save(
        moved["draft_ref"],
        {"name": "报完后保存的方案"},
        moved["write_context"]["write_token"],
        "a01-3tp-save-b-01",
    )["data"]
    path_b = BASE + saved_b["scenario_ref"]
    prev_at_b = client.post(path_b + "/adopt-preview", json={})
    assert prev_at_b.status_code == 200, prev_at_b.get_json()
    data_at_b = prev_at_b.get_json()["data"]
    assert data_at_b["validation"]["can_adopt"] is False
    assert "impact_summary" not in data_at_b
    assert data_at_b["validation"]["issues"][0]["code"] == "snapshot_stale"
    assert data_at_b["write_context"]["write_token"] is None

    # 撤销误报回到建稿状态 A(C == A != B)：建稿门通过，保存门必须阻断 snapshot_stale 且不发 write_token。
    voided = case.command(
        "report_void",
        rep1["report_ref"],
        {"original_revision_ref": rep1["revision_ref"], "reason": "撤销误报", "declared_operator": "班长"},
    )
    assert voided["result"] == "committed", voided
    prev_after_void = client.post(path_b + "/adopt-preview", json={})
    assert prev_after_void.status_code == 200, prev_after_void.get_json()
    data_after_void = prev_after_void.get_json()["data"]
    assert data_after_void["validation"]["can_adopt"] is False
    assert "impact_summary" not in data_after_void
    assert data_after_void["validation"]["issues"][0]["code"] == "snapshot_stale"
    assert data_after_void["validation"]["issues"][0]["message"] == (
        "保存试调方案之后现场执行数据已变化，请重新保存方案后再核对采用。"
    )
    assert data_after_void["write_context"]["write_token"] is None

    # 重新在建稿=现场=A 状态保存方案 A 并取得合法绿票 -> 现场再次报工变化 -> 持原票 adopt 写事务内阻断 409 snapshot_stale。
    saved_a = trial_service(case.conn).save(
        moved["draft_ref"],
        {"name": "回退后重新保存方案"},
        moved["write_context"]["write_token"],
        "a01-3tp-save-a-01",
    )["data"]
    path_a = BASE + saved_a["scenario_ref"]
    prev_a = client.post(path_a + "/adopt-preview", json={}).get_json()["data"]
    assert prev_a["validation"]["can_adopt"] is True, prev_a["validation"]
    token_a = prev_a["write_context"]["write_token"]
    assert token_a

    rep2 = case.command(
        "create",
        case.task(1, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=3.0,
        ),
    )["data"]["rows"][0]
    before_commit = snapshot(case.conn)
    rejected = client.post(
        path_a + "/adopt",
        json={"write_token": token_a, "request_key": "a01-3tp-adopt-stale-01", "input": INTENT},
    )
    assert rejected.status_code == 409, rejected.get_json()
    assert rejected.get_json()["error"]["code"] == "snapshot_stale"
    assert snapshot(case.conn) == before_commit
    assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == 1

    # 撤销误报回到 A == A == A 后，持原有效票采用成功。
    case.command(
        "report_void",
        rep2["report_ref"],
        {"original_revision_ref": rep2["revision_ref"], "reason": "再次撤销误报", "declared_operator": "班长"},
    )
    adopted = client.post(
        path_a + "/adopt",
        json={"write_token": token_a, "request_key": "a01-3tp-adopt-ok-01", "input": INTENT},
    )
    assert adopted.status_code == 200, adopted.get_json()
    assert adopted.get_json()["result"] == "committed"


def test_save_and_adopt_blocks_before_constructing_archive_artifacts(trial_case, monkeypatch):
    """Non-A #6：一步采用命中 snapshot_stale / scenario_constraint_unproven / scenario_nothing_to_adopt 时，
    阻断前零调用交付双侧、影响账单、资源快照、prepare_scenario_for_adopt 与 encode_prepared_scenario。"""
    from core.services.workbench.trial import adoption as trial_adoption_mod
    from core.services.workbench.trial import scenario_build as scenario_build_mod

    case = trial_case
    base = official(case)
    client = api(case)
    save_adopt_input = {"name": "阻断不应构造归档", "reason": "核对门前零构造", "declared_operator": "计划员"}

    # 草稿 1：有效改槽 -> 先取得合法绿票供 commit 阶段验证。
    moved_draft = create(case, base, key="nona6-moved-create-01")
    moved = changed(
        case, moved_draft, start="2026-09-09T13:00:00", machine="M2", operator="O2", key="nona6-moved-change-01"
    )
    moved_path = f"/api/workbench/v1/trial/drafts/{moved['draft_ref']}"
    ok_prev = client.post(
        moved_path + "/save-and-adopt-preview", json={"expected_revision": moved["revision"]}
    ).get_json()["data"]
    assert ok_prev["validation"]["can_adopt"] is True, ok_prev["validation"]
    valid_token = ok_prev["write_context"]["write_token"]

    # 草稿 2：钉死批次原样建稿（零自由待排工序、与当前正式版完全一致）-> 命中 scenario_nothing_to_adopt。
    case.conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='B1'")
    case.conn.commit()
    unchanged_draft = create(case, base, key="nona6-noop-create-01")
    unchanged_path = f"/api/workbench/v1/trial/drafts/{unchanged_draft['draft_ref']}"

    def forbid_archive(*_args, **_kwargs):
        raise AssertionError("一步采用阻断前不应构造交付双侧、影响账单、资源快照或归档编码")

    with monkeypatch.context() as mp:
        for attr in ("delivery_sides", "build_trial_impacts", "resources_projection"):
            mp.setattr(scenario_build_mod, attr, forbid_archive)
        mp.setattr(trial_adoption_mod, "prepare_scenario_for_adopt", forbid_archive)
        mp.setattr(trial_adoption_mod, "encode_prepared_scenario", forbid_archive)

        # 1) scenario_nothing_to_adopt：前置门通过后算一次工时账即拦截，零构造归档资料。
        noop_prev = client.post(
            unchanged_path + "/save-and-adopt-preview", json={"expected_revision": unchanged_draft["revision"]}
        )
        assert noop_prev.status_code == 200, noop_prev.get_json()
        noop_data = noop_prev.get_json()["data"]
        assert noop_data["validation"]["can_adopt"] is False
        assert [item["code"] for item in noop_data["validation"]["issues"]] == ["scenario_nothing_to_adopt"]

        # 取消钉死，切回草稿 1 验证其余两道阻断门。
        case.conn.execute("UPDATE Batches SET pinned=0 WHERE batch_id='B1'")
        case.conn.commit()

        # 2) scenario_constraint_unproven：停用 O2，preview 与 commit 均在门前零构造阻断。
        case.conn.execute("UPDATE Operators SET status='inactive' WHERE operator_id='O2'")
        case.conn.commit()
        blocker_prev = client.post(
            moved_path + "/save-and-adopt-preview", json={"expected_revision": moved["revision"]}
        )
        blocker_commit = client.post(
            moved_path + "/save-and-adopt",
            json={"write_token": valid_token, "request_key": "nona6-blocker-commit-01", "input": save_adopt_input},
        )
        assert blocker_prev.status_code == 200
        assert blocker_prev.get_json()["data"]["validation"]["can_adopt"] is False
        assert blocker_commit.status_code == 409
        assert blocker_commit.get_json()["error"]["code"] == "scenario_constraint_unproven"

        # 3) 恢复 O2 并现场报工 -> snapshot_stale：preview 与 commit 均在门前零构造阻断。
        case.conn.execute("UPDATE Operators SET status='active' WHERE operator_id='O2'")
        case.conn.commit()
        case.command(
            "create",
            case.task(1, case.op_id),
            case.values(
                1,
                actual_start="2026-09-09T08:00:00",
                actual_end="2026-09-09T09:00:00",
                effective_processing_hours=1.0,
            ),
        )
        stale_prev = client.post(
            moved_path + "/save-and-adopt-preview", json={"expected_revision": moved["revision"]}
        )
        stale_commit = client.post(
            moved_path + "/save-and-adopt",
            json={"write_token": valid_token, "request_key": "nona6-stale-commit-01", "input": save_adopt_input},
        )
        assert stale_prev.status_code == 200
        stale_data = stale_prev.get_json()["data"]
        assert stale_data["validation"]["can_adopt"] is False
        assert stale_data["validation"]["issues"][0]["code"] == "snapshot_stale"
        assert stale_commit.status_code == 409
        assert stale_commit.get_json()["error"]["code"] == "snapshot_stale"


def test_trial_adoption_blocks_stale_slot_quantity_mismatch_across_public_adoption_previews(trial_case):
    """R5-A1：3 件自制工序（setup=1, unit=0）未报工建稿 -> 报 1 件并暂停 -> 移槽确认 2 件 -> 取消暂停并撤销误报回 3 件：
    公开两类预览均拒签写票并精准定位错量 task_ref；重新确认 3 件后正式采用全为 3/3。"""
    import json

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.trial_adoption_support import op_ref

    case = trial_case
    case.conn.execute("UPDATE BatchOperations SET setup_us=3600000000, unit_us=0 WHERE id=?", (case.op_id,))
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T09:00:00",
            }
        ],
    )
    case.conn.commit()
    client = api(case)

    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r5-a1-slot-create-01")
    draft_ref = draft["draft_ref"]
    draft_task_ref = draft["tasks"][0]["task_ref"]
    draft_path = f"/api/workbench/v1/trial/drafts/{draft_ref}"

    # 报 1 件并登记暂停（剩 2 件），在暂停态下移槽锁定 slot_quantity=2。
    rep = case.command(
        "create",
        case.task(1, case.op_id),
        case.values(
            1,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:00:00",
            effective_processing_hours=1.0,
        ),
    )["data"]["rows"][0]
    operation_ref = op_ref(case.conn, case.op_id)
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 10, 0))
    paused = progress.register_pause(
        operation_ref,
        {"reason": "临时让机", "declared_operator": "班长"},
        request_key="r5-a1-slot-pause-01",
    )
    assert paused["result"] == "committed", paused
    pause_ref = paused["data"]["pause_ref"]

    moved_2 = changed(
        case,
        draft,
        start="2026-09-09T13:00:00",
        machine="M2",
        operator="O2",
        key="r5-a1-slot-move-2pcs-01",
    )
    assert moved_2["validation"]["constraints_status"] == "valid", moved_2["validation"]

    # 取消暂停并撤销误报，现场回到未报工 3 件（与建稿时执行态一致，但编辑槽仍锁定 2 件）。
    cancelled = progress.cancel_pause(operation_ref, {"pause_ref": pause_ref}, request_key="r5-a1-cancel-pause-01")
    assert cancelled["result"] == "committed", cancelled
    voided = case.command(
        "report_void",
        rep["report_ref"],
        {"original_revision_ref": rep["revision_ref"], "reason": "撤销误报", "declared_operator": "班长"},
    )
    assert voided["result"] == "committed", voided

    # 1) 公开一步 save-and-adopt-preview：返回 200、can_adopt=False、拒签写票，issues 与 blocked_reasons 均定位草稿 task_ref 并提示重新确认。
    sa_prev = client.post(draft_path + "/save-and-adopt-preview", json={"expected_revision": moved_2["revision"]})
    assert sa_prev.status_code == 200, sa_prev.get_json()
    sa_prev_data = sa_prev.get_json()["data"]
    assert sa_prev_data["validation"]["can_adopt"] is False
    assert sa_prev_data["write_context"]["write_token"] is None
    assert sa_prev_data["write_context"]["capabilities"] == {"trial.save_and_adopt": False}
    for bucket in (sa_prev_data["validation"]["issues"], sa_prev_data["write_context"]["blocked_reasons"]):
        assert bucket[0]["code"] == "scenario_constraint_unproven"
        assert bucket[0]["task_ref"] == draft_task_ref
        assert "重新确认" in bucket[0]["message"]

    # 2) 普通保存方案后，公开已存方案 adopt-preview：返回 200、can_adopt=False、拒签写票，issues 与 blocked_reasons 均定位方案 task_ref 并提示重新确认。
    saved_bad = written_scenario(trial_service(case.conn), trial_service(case.conn).save(
        draft_ref,
        {"name": "错量已存方案"},
        moved_2["write_context"]["write_token"],
        "r5-a1-slot-save-bad-01",
    ))
    saved_bad_ref = saved_bad["scenario_ref"]
    saved_task_ref = saved_bad["tasks"][0]["task_ref"]
    scenario_path = BASE + saved_bad_ref
    adopt_prev = client.post(scenario_path + "/adopt-preview", json={})
    assert adopt_prev.status_code == 200, adopt_prev.get_json()
    adopt_prev_data = adopt_prev.get_json()["data"]
    assert adopt_prev_data["validation"]["can_adopt"] is False
    assert adopt_prev_data["write_context"]["write_token"] is None
    assert adopt_prev_data["write_context"]["capabilities"] == {"trial.scenario.adopt": False}
    for bucket in (adopt_prev_data["validation"]["issues"], adopt_prev_data["write_context"]["blocked_reasons"]):
        assert bucket[0]["code"] == "scenario_constraint_unproven"
        assert bucket[0]["task_ref"] == saved_task_ref
        assert "重新确认" in bucket[0]["message"]

    # 3) 在当前 3 件现场下重新确认调整槽位后，一步预览通过并正式采用成功，Schedule 与 operation_effort_json 全为 3/3。
    reconfirmed = changed(
        case,
        moved_2,
        start="2026-09-09T14:00:00",
        machine="M2",
        operator="O2",
        key="r5-a1-reconfirm-3pcs-01",
    )
    ok_prev = client.post(draft_path + "/save-and-adopt-preview", json={"expected_revision": reconfirmed["revision"]})
    assert ok_prev.status_code == 200, ok_prev.get_json()
    ok_prev_data = ok_prev.get_json()["data"]
    assert ok_prev_data["validation"]["can_adopt"] is True, ok_prev_data["validation"]
    ok_token = ok_prev_data["write_context"]["write_token"]
    assert ok_token

    committed = client.post(
        draft_path + "/save-and-adopt",
        json={
            "write_token": ok_token,
            "request_key": "r5-a1-sa-commit-ok-01",
            "input": {"name": "重新确认3件方案", "reason": "重新确认后正式采用", "declared_operator": "计划员"},
        },
    )
    assert committed.status_code == 200, committed.get_json()
    assert committed.get_json()["result"] == "committed"
    new_version = committed.get_json()["data"]["official_plan"]["version"]
    sched_qty = case.conn.execute(
        "SELECT quantity, remaining_quantity FROM Schedule WHERE version=? AND op_id=?",
        (new_version, case.op_id),
    ).fetchone()
    assert tuple(sched_qty) == (3, 3)
    effort_doc = json.loads(
        case.conn.execute("SELECT operation_effort_json FROM ScheduleHistory WHERE version=?", (new_version,)).fetchone()[0]
    )
    op_effort = next(item for item in effort_doc["items"] if item["op_id"] == case.op_id)
    assert (op_effort["slot_quantity"], op_effort["remaining_quantity"]) == (3, 3)


def test_trial_adoption_previews_skip_commit_only_provenance_and_labels(trial_case, monkeypatch):
    """Non-A #2 + R6-B：已存方案 adopt-preview 与一步 save-and-adopt-preview 绿灯返回时，
    零调用仅提交消费的 _provenance_and_snapshots 与 _adoption_labels，且 adopt-preview 0 次读取/解码 resources_json。"""
    from core.services.workbench.facts import trial_scenario_archive as scenario_archive_mod
    from core.services.workbench.trial import adoption_validation as adoption_validation_mod
    from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

    case = trial_case
    client = api(case)
    draft = create(case, official(case), key="nona2-preview-create-01")
    moved = changed(
        case, draft, start="2026-09-09T13:00:00", machine="M2", operator="O2", key="nona2-preview-change-01"
    )
    saved = trial_service(case.conn).save(
        moved["draft_ref"],
        {"name": "预览零提交构造方案"},
        moved["write_context"]["write_token"],
        "nona2-preview-save-01",
    )["data"]

    def forbid_commit_only(*_args, **_kwargs):
        raise AssertionError("预览路径不应调用仅提交消费的 _provenance_and_snapshots 或 _adoption_labels")

    def forbid_resources(*_args, **_kwargs):
        raise AssertionError("adopt-preview 不应读取或解码 resources_json")

    with monkeypatch.context() as mp:
        mp.setattr(adoption_validation_mod, "_provenance_and_snapshots", forbid_commit_only)
        mp.setattr(adoption_validation_mod, "_adoption_labels", forbid_commit_only)
        mp.setattr(WorkbenchTrialRepository, "scenario_archives", forbid_resources)
        mp.setattr(WorkbenchTrialRepository, "scenario_resources_json", forbid_resources)
        mp.setattr(scenario_archive_mod, "validate_scenario_resources", forbid_resources)

        adopt_prev = client.post(BASE + saved["scenario_ref"] + "/adopt-preview", json={})
        assert adopt_prev.status_code == 200, adopt_prev.get_json()
        adopt_prev_data = adopt_prev.get_json()["data"]
        assert adopt_prev_data["validation"]["can_adopt"] is True
        adopt_token = adopt_prev_data["write_context"]["write_token"]
        assert adopt_token

        sa_prev = client.post(
            f"/api/workbench/v1/trial/drafts/{moved['draft_ref']}/save-and-adopt-preview",
            json={"expected_revision": moved["revision"]},
        )
        assert sa_prev.status_code == 200, sa_prev.get_json()
        sa_prev_data = sa_prev.get_json()["data"]
        assert sa_prev_data["validation"]["can_adopt"] is True
        assert sa_prev_data["write_context"]["write_token"]
        assert sa_prev_data["impact_summary"] == moved["impact_summary"]

    # 正式提交路径照常组装血缘、快照与标签并成功落库。
    adopted = client.post(
        BASE + saved["scenario_ref"] + "/adopt",
        json={"write_token": adopt_token, "request_key": "nona2-adopt-commit-01", "input": INTENT},
    )
    assert adopted.status_code == 200, adopted.get_json()
    assert adopted.get_json()["result"] == "committed"


class _RequestSqlProbe:
    """将 SQLite authorizer 与 trace callback 真正挂到每个 Flask 请求通过 ``api(case, factory=...)`` 打开的 ``g.db`` 上。"""

    def __init__(self):
        self._active = None
        probe = self

        class _TracedConnection(sqlite3.Connection):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                if probe._active is not None:
                    column_reads, traced_sql = probe._active

                    def authorizer(op, arg1, arg2, _db, _trigger):
                        if op == sqlite3.SQLITE_READ:
                            column_reads.append((arg1, arg2))
                        return sqlite3.SQLITE_OK

                    self.set_authorizer(authorizer)
                    self.set_trace_callback(traced_sql.append)

        self.factory = _TracedConnection

    def trace(self, action):
        column_reads = []
        traced_sql = []
        self._active = (column_reads, traced_sql)
        try:
            response = action()
        finally:
            self._active = None
        return response, column_reads, traced_sql


def _assert_positive_request_observation(col_reads, traced_sql, *, expected_table: str) -> None:
    assert len(traced_sql) > 0, "Expected real g.db SQL statements to be traced"
    assert len(col_reads) > 0, "Expected real g.db SQLITE_READ column observations"
    assert any(table == expected_table for table, _col in col_reads), col_reads


def _assert_no_raw_resources_json_read(col_reads, traced_sql, *, allow_byte_length: bool) -> None:
    if not allow_byte_length:
        assert ("WorkbenchTrialScenarios", "resources_json") not in col_reads, col_reads
    else:
        assert any("length(cast(resources_json as blob))" in sql.lower() for sql in traced_sql), traced_sql
    for sql in traced_sql:
        normalized = " ".join(sql.lower().split())
        if allow_byte_length:
            assert not ("select *" in normalized and "workbenchtrialscenarios" in normalized), (
                f"Unexpected SELECT * on WorkbenchTrialScenarios: {sql}"
            )
            normalized = normalized.replace("length(cast(resources_json as blob))", "")
        assert "resources_json" not in normalized, f"Unexpected raw resources_json read in SQL: {sql}"


def test_trial_adoption_endpoints_reject_withdrawn_batch_before_heavy_json_reads(trial_case):
    """R7-A4 + R10-A9：同版正式计划内参与批次已撤出时，四类公开采用入口（adopt-preview / adopt / save-and-adopt-preview /
    save-and-adopt）均在真实请求 g.db 上只读两列 ScheduleHistory 头、草稿准入里定点取出的基准与参与批次和
    ScheduleBatchWithdrawals 后短路拦截 snapshot_stale：零读取来源修订、Schedule 行、ScheduleHistory 非头列、草稿行与
    方案行，零读取或丈量 resources_json，也不把整份 admission_json / snapshot_json 拉回 Python。"""
    from tests.workbench.batch_support import withdraw_batch

    case = trial_case
    probe = _RequestSqlProbe()
    client = api(case, factory=probe.factory)
    draft = create(case, official(case), key="r7a4-withdraw-create-01")
    moved = changed(
        case, draft, start="2026-09-09T13:00:00", machine="M2", operator="O2", key="r7a4-withdraw-change-01"
    )
    saved = trial_service(case.conn).save(
        moved["draft_ref"],
        {"name": "同版撤出短路方案"},
        moved["write_context"]["write_token"],
        "r7a4-withdraw-save-01",
    )["data"]
    scenario_path = BASE + saved["scenario_ref"]
    draft_path = f"/api/workbench/v1/trial/drafts/{moved['draft_ref']}"

    # 撤出前先经两个公开预览取得真实有效的 write_token。
    adopt_ok, ok_cols, ok_sqls = probe.trace(lambda: client.post(scenario_path + "/adopt-preview", json={}))
    assert adopt_ok.status_code == 200 and adopt_ok.get_json()["data"]["validation"]["can_adopt"] is True
    _assert_positive_request_observation(ok_cols, ok_sqls, expected_table="WorkbenchTrialScenarios")
    adopt_token = adopt_ok.get_json()["data"]["write_context"]["write_token"]
    assert adopt_token

    sa_ok = client.post(draft_path + "/save-and-adopt-preview", json={"expected_revision": moved["revision"]})
    assert sa_ok.status_code == 200 and sa_ok.get_json()["data"]["validation"]["can_adopt"] is True
    sa_token = sa_ok.get_json()["data"]["write_context"]["write_token"]
    assert sa_token

    withdraw_batch(case.conn, "B1")

    def assert_withdrawn_early_gate_reads(col_reads, traced_sql, *, expected_table: str):
        _assert_positive_request_observation(col_reads, traced_sql, expected_table=expected_table)
        assert any(table == "ScheduleBatchWithdrawals" for table, _col in col_reads), col_reads
        untouched = {"WorkbenchSourceRevisions", "Schedule", "WorkbenchTrialRows", "WorkbenchTrialScenarioRows"}
        assert not {table for table, _col in col_reads} & untouched, col_reads
        history_cols = {col for table, col in col_reads if table == "ScheduleHistory"}
        assert history_cols == {"plan_ref", "version"}, history_cols
        _assert_no_raw_resources_json_read(col_reads, traced_sql, allow_byte_length=False)
        assert ("WorkbenchTrialScenarios", "snapshot_json") not in col_reads, col_reads
        # 准入正文只在 SQL 里经 json_valid / json_extract 定点取值，没有一条语句把它整份选回 Python。
        for sql in traced_sql:
            normalized = " ".join(sql.lower().split())
            for wrapped in ("json_valid(admission_json)", "json_extract(admission_json,"):
                normalized = normalized.replace(wrapped, "")
            assert "admission_json" not in normalized, sql

    # 1) adopt-preview -> 200 blocked snapshot_stale
    adopt_prev, cols, sqls = probe.trace(lambda: client.post(scenario_path + "/adopt-preview", json={}))
    assert adopt_prev.status_code == 200, adopt_prev.get_json()
    adopt_data = adopt_prev.get_json()["data"]
    assert adopt_data["validation"]["can_adopt"] is False
    assert adopt_data["write_context"]["write_token"] is None
    assert adopt_data["validation"]["issues"][0]["code"] == "snapshot_stale"
    assert "撤出" in adopt_data["validation"]["issues"][0]["message"]
    assert_withdrawn_early_gate_reads(cols, sqls, expected_table="WorkbenchTrialScenarios")

    # 2) adopt -> 409 snapshot_stale
    adopt_commit, cols, sqls = probe.trace(
        lambda: client.post(
            scenario_path + "/adopt",
            json={"write_token": adopt_token, "request_key": "r7a4-withdraw-adopt-01", "input": INTENT},
        ),
    )
    assert adopt_commit.status_code == 409, adopt_commit.get_json()
    assert adopt_commit.get_json()["error"]["code"] == "snapshot_stale"
    assert "撤出" in adopt_commit.get_json()["error"]["message"]
    assert_withdrawn_early_gate_reads(cols, sqls, expected_table="WorkbenchTrialScenarios")

    # 3) save-and-adopt-preview -> 200 blocked snapshot_stale
    sa_prev, cols, sqls = probe.trace(
        lambda: client.post(draft_path + "/save-and-adopt-preview", json={"expected_revision": moved["revision"]}),
    )
    assert sa_prev.status_code == 200, sa_prev.get_json()
    sa_data = sa_prev.get_json()["data"]
    assert sa_data["validation"]["can_adopt"] is False
    assert sa_data["write_context"]["write_token"] is None
    assert sa_data["validation"]["issues"][0]["code"] == "snapshot_stale"
    assert "撤出" in sa_data["validation"]["issues"][0]["message"]
    assert_withdrawn_early_gate_reads(cols, sqls, expected_table="WorkbenchTrialDrafts")

    # 4) save-and-adopt -> 409 snapshot_stale
    sa_commit, cols, sqls = probe.trace(
        lambda: client.post(
            draft_path + "/save-and-adopt",
            json={
                "write_token": sa_token,
                "request_key": "r7a4-withdraw-sa-01",
                "input": {"name": "撤出一步采用", "reason": "撤出短路", "declared_operator": "计划员"},
            },
        ),
    )
    assert sa_commit.status_code == 409, sa_commit.get_json()
    assert sa_commit.get_json()["error"]["code"] == "snapshot_stale"
    assert "撤出" in sa_commit.get_json()["error"]["message"]
    assert_withdrawn_early_gate_reads(cols, sqls, expected_table="WorkbenchTrialDrafts")


def test_trial_adopt_blocked_by_gates_skips_resources_json_read(trial_case, monkeypatch):
    """R7-A4 + R8-Non-A #1：正式 adopt 通过基线门但被 verify_adoption_gates 红灯阻断时，在真实请求 g.db 上仅 SQL 丈量
    resources_json 字节长度，零读取且零解码 resources_json 正文。"""
    from core.services.workbench.facts import trial_scenario_archive as scenario_archive_mod
    from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

    case = trial_case
    probe = _RequestSqlProbe()
    client = api(case, factory=probe.factory)
    draft = create(case, official(case), key="r7a4-gate-block-create-01")
    moved = changed(
        case, draft, start="2026-09-09T13:00:00", machine="M2", operator="O2", key="r7a4-gate-block-change-01"
    )
    saved = trial_service(case.conn).save(
        moved["draft_ref"],
        {"name": "红灯门禁延后读资源方案"},
        moved["write_context"]["write_token"],
        "r7a4-gate-block-save-01",
    )["data"]
    scenario_path = BASE + saved["scenario_ref"]

    prev = client.post(scenario_path + "/adopt-preview", json={})
    assert prev.status_code == 200 and prev.get_json()["data"]["validation"]["can_adopt"] is True
    token = prev.get_json()["data"]["write_context"]["write_token"]

    case.conn.execute("UPDATE Operators SET status='inactive' WHERE operator_id='O2'")
    case.conn.commit()

    def forbid_resources(*_args, **_kwargs):
        raise AssertionError("门禁阻断时不应读取或解码 resources_json 正文")

    with monkeypatch.context() as mp:
        mp.setattr(WorkbenchTrialRepository, "scenario_resources_json", forbid_resources)
        mp.setattr(WorkbenchTrialRepository, "scenario_archives", forbid_resources)
        mp.setattr(scenario_archive_mod, "validate_scenario_resources", forbid_resources)
        resp, cols, sqls = probe.trace(
            lambda: client.post(
                scenario_path + "/adopt",
                json={"write_token": token, "request_key": "r7a4-gate-block-adopt-01", "input": INTENT},
            ),
        )
    assert resp.status_code == 409, resp.get_json()
    assert resp.get_json()["error"]["code"] == "scenario_constraint_unproven"
    _assert_positive_request_observation(cols, sqls, expected_table="WorkbenchTrialScenarios")
    _assert_no_raw_resources_json_read(cols, sqls, allow_byte_length=True)


def test_split_piece_unarranged_deletion_and_rereport_preserve_both_operation_refs(trial_case):
    """R9-A2：同批 A/B 两无槽分件在（1）冲销后建稿并重新报齐（命中 uncovered_refs -> scenario_scope_incomplete）与
    （2）删除前拿两张真票、冲销撤批删除后（命中 adoption_work_valid -> scenario_work_changed）两条路径下，草稿、保存、
    重开及四类公开 HTTP 采用入口（200 预检 + 409 正式提交）均保留 2 条带各自 operation_ref 与分件文案的明细。"""
    from contextlib import nullcontext

    from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.batch_support import delete_batch, withdraw_batch
    from tests.workbench.field_workspace_support import BASE as FIELD_BASE
    from tests.workbench.field_workspace_support import FieldAPI, success
    from tests.workbench.run_candidate_adoption_support import INTENT as CANDIDATE_INTENT
    from tests.workbench.trial_adoption_support import op_ref
    from tests.workbench.trial_support import NOW, batch_command, read_draft
    from web.routes.workbench.write_context import admit_write_context, issue_write_context

    case = trial_case
    batch_command(case, "B1", quantity=1)
    case.batch("B2", quantity=2)
    op_a = case.operation("B2", seq=1, piece_id="A", op_code="B2-A", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    op_b = case.operation("B2", seq=1, piece_id="B", op_code="B2-B", machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    op_a_ref, op_b_ref = op_ref(case.conn, op_a), op_ref(case.conn, op_b)

    def _run_candidate(tag: str, start_date: str):
        accepted = case.accept(key=f"r9a2-piece-run-{tag}-01", settings=case.settings("B1", "B2", start_date=start_date, end_date="2026-09-25"))
        run = WorkbenchRunWorker(case.conn, clock=lambda: NOW, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
        assert run["state"] == "complete", run
        return run["candidates"][0]["candidate_ref"]

    def _adopt_candidate(tag: str, cand_ref: str):
        adopter = WorkbenchRunCandidateAdoptionService(
            case.conn, integration_enabled=True, context_factory=issue_write_context,
            context_admitter=admit_write_context, clock=lambda: NOW,
        )
        prev = adopter.preview(cand_ref)
        assert prev["validation"]["can_adopt"], prev["validation"]
        res = adopter.adopt(cand_ref, prev["write_context"]["write_token"], f"r9a2-piece-adopt-{tag}-01", CANDIDATE_INTENT)
        assert res["result"] == "committed", res
        return res["data"]["official_plan"]

    def _report_complete(version: int, op_id: int, machine: str, operator: str):
        res = case.command(
            "create",
            case.task(version, op_id),
            case.values(
                1,
                actual_start="2026-09-09T08:00:00",
                actual_end="2026-09-09T09:00:00",
                effective_processing_hours=1.0,
                actual_machine_ref=case.ref("machine", machine),
                actual_operator_ref=case.ref("operator", operator),
            ),
        )
        assert res["result"] == "committed", res
        return res["data"]["rows"][0]

    field = FieldAPI(case)

    def _void_report(record, reason: str):
        payload = {"original_revision_ref": record["revision_ref"], "reason": reason, "declared_operator": "班长"}
        prev = success(field.client.post(f"{FIELD_BASE}/reports/{record['report_ref']}/void-preview", json={"input": payload}))["data"]
        assert prev["can_confirm"] is True, prev
        res = success(field.client.post(f"{FIELD_BASE}/reports/{record['report_ref']}/void", json=field.body(prev["write_context"], payload)))
        assert res["result"] == "committed", res

    def _assert_dual_piece(items, *, code: str):
        matched = [item for item in items if item["code"] == code]
        assert len(matched) == 2, (code, items)
        by_op = {item["operation_ref"]: item for item in matched}
        assert set(by_op) == {op_a_ref, op_b_ref}
        for ref, piece in ((op_a_ref, "A"), (op_b_ref, "B")):
            row = by_op[ref]
            assert row["batch_id"] == "B2" and f"分件 {piece}" in row["message"] and row["severity"] == "blocker"

    v1 = _adopt_candidate("v1", _run_candidate("v1", "2026-09-09"))
    rep_a1 = _report_complete(v1["version"], op_a, "M2", "O2")
    rep_b1 = _report_complete(v1["version"], op_b, "M3", "O3")
    # 在 v1（09-09）上报齐 B2 后，次日（09-10）跑出未采用候选 c2：B2 已在窗口起点前整批结案，故 c2 仅排 B1、不排 B2 两分件；
    # 正式基线仍为 v1（未采用报工，可冲销）。
    c2 = _run_candidate("c2", "2026-09-10")

    client = api(case)
    # 1) 删除路径：B2 整批结案期间基于 c2 建稿、改 B1、保存并先取两张有效真票
    d_del = create(case, {"base": {"candidate_ref": c2}}, key="r9a2-del-create-0001")
    d_del = changed(case, d_del, start="2026-09-10T13:00:00", machine="M2", operator="O2", key="r9a2-del-chg-0001")
    s_del = trial_service(case.conn).save(
        d_del["draft_ref"], {"name": "删除前可采方案"}, d_del["write_context"]["write_token"], "r9a2-del-save-0001"
    )["data"]
    del_scenario_path = BASE + s_del["scenario_ref"]
    del_draft_path = f"/api/workbench/v1/trial/drafts/{d_del['draft_ref']}"

    adopt_ok = client.post(del_scenario_path + "/adopt-preview", json={})
    assert adopt_ok.status_code == 200 and adopt_ok.get_json()["data"]["validation"]["can_adopt"] is True
    adopt_token = adopt_ok.get_json()["data"]["write_context"]["write_token"]
    sa_ok = client.post(del_draft_path + "/save-and-adopt-preview", json={"expected_revision": d_del["revision"]})
    assert sa_ok.status_code == 200 and sa_ok.get_json()["data"]["validation"]["can_adopt"] is True
    sa_token = sa_ok.get_json()["data"]["write_context"]["write_token"]

    # 2) 冲销两分件报工 -> 基于 c2 建新稿（两分件未安排且未覆盖）-> 重新报齐 -> 验证 execution_protected 双明细
    _void_report(rep_a1, "冲销分件 A")
    _void_report(rep_b1, "冲销分件 B")

    d_rep = create(case, {"base": {"candidate_ref": c2}}, key="r9a2-rep-create-0001")
    rep_a2 = _report_complete(v1["version"], op_a, "M2", "O2")
    rep_b2 = _report_complete(v1["version"], op_b, "M3", "O3")

    d_rep_reread = read_draft(case.conn, d_rep["draft_ref"])
    _assert_dual_piece(d_rep_reread["validation"]["issues"], code="execution_protected")
    s_rep = written_scenario(trial_service(case.conn), trial_service(case.conn).save(
        d_rep["draft_ref"], {"name": "重报齐分件方案"}, d_rep_reread["write_context"]["write_token"], "r9a2-rep-save-0001"
    ))
    _assert_dual_piece(s_rep["validation"]["issues"], code="execution_protected")
    _assert_dual_piece(read_scenario(case.conn, s_rep["scenario_ref"])["validation"]["issues"], code="execution_protected")

    rep_ad_prev = client.post(BASE + s_rep["scenario_ref"] + "/adopt-preview", json={})
    assert rep_ad_prev.status_code == 200
    rep_ad_data = rep_ad_prev.get_json()["data"]
    assert rep_ad_data["validation"]["can_adopt"] is False
    assert rep_ad_data["validation"]["issues"][0]["code"] == "scenario_scope_incomplete"
    _assert_dual_piece(rep_ad_data["validation"]["issues"], code="execution_protected")
    _assert_dual_piece(rep_ad_data["write_context"]["blocked_reasons"], code="execution_protected")

    rep_sa_prev = client.post(
        f"/api/workbench/v1/trial/drafts/{d_rep['draft_ref']}/save-and-adopt-preview",
        json={"expected_revision": d_rep_reread["revision"]},
    )
    assert rep_sa_prev.status_code == 200
    rep_sa_data = rep_sa_prev.get_json()["data"]
    assert rep_sa_data["validation"]["can_adopt"] is False
    assert rep_sa_data["validation"]["issues"][0]["code"] == "scenario_scope_incomplete"
    _assert_dual_piece(rep_sa_data["validation"]["issues"], code="execution_protected")
    _assert_dual_piece(rep_sa_data["write_context"]["blocked_reasons"], code="execution_protected")

    # 3) 再次冲销 -> 撤批 -> 删除 B2 -> 验证草稿/方案重开与四类公开采用入口（200 预检 + 409 正式提交）双分件 operation_identity_changed 明细
    _void_report(rep_a2, "删除前冲销 A")
    _void_report(rep_b2, "删除前冲销 B")
    withdraw_batch(case.conn, "B2")
    delete_batch(case.conn, "B2")

    d_del_reread = read_draft(case.conn, d_del["draft_ref"])
    _assert_dual_piece(d_del_reread["validation"]["issues"], code="operation_identity_changed")
    s_del_after = written_scenario(trial_service(case.conn), trial_service(case.conn).save(
        d_del["draft_ref"], {"name": "删除后保存方案"}, d_del_reread["write_context"]["write_token"], "r9a2-del-save-0002"
    ))
    _assert_dual_piece(s_del_after["validation"]["issues"], code="operation_identity_changed")
    _assert_dual_piece(read_scenario(case.conn, s_del_after["scenario_ref"])["validation"]["issues"], code="operation_identity_changed")

    for label, path, body in (
        ("adopt-preview", del_scenario_path + "/adopt-preview", {}),
        ("save-and-adopt-preview", del_draft_path + "/save-and-adopt-preview", {"expected_revision": d_del["revision"]}),
    ):
        resp = client.post(path, json=body)
        assert resp.status_code == 200, (label, resp.get_json())
        data = resp.get_json()["data"]
        assert data["validation"]["can_adopt"] is False
        assert data["validation"]["issues"][0]["code"] == "snapshot_stale"
        _assert_dual_piece(data["validation"]["issues"], code="operation_identity_changed")
        _assert_dual_piece(data["write_context"]["blocked_reasons"], code="operation_identity_changed")

    for label, path, body in (
        ("adopt", del_scenario_path + "/adopt", {"write_token": adopt_token, "request_key": "r9a2-del-adopt-0001", "input": INTENT}),
        (
            "save-and-adopt",
            del_draft_path + "/save-and-adopt",
            {
                "write_token": sa_token,
                "request_key": "r9a2-del-sa-00001",
                "input": {"name": "删除后一步采用", "reason": "验证双分件 409", "declared_operator": "计划员"},
            },
        ),
    ):
        resp = client.post(path, json=body)
        payload = resp.get_json()
        assert resp.status_code == 409, (label, payload)
        assert payload["error"]["code"] == "snapshot_stale", (label, payload)
        _assert_dual_piece(payload["error"]["conflicts"], code="operation_identity_changed")


def test_split_piece_participating_unarranged_deletion_hits_work_changed_with_both_refs(trial_case):
    """R9-A2（:186 前置门）：参与试调的同批 A/B 两无槽待料分件删除前先取两张真票，删除后命中 adoption_work_valid
    (scenario_work_changed)，草稿/保存/重开与四类公开 HTTP 采用入口（200 预检 + 409 正式提交）均保留 2 条带各自
    operation_ref 与分件文案的 operation_identity_changed 明细。"""
    from contextlib import nullcontext

    from core.models.workbench_batch_material import normalize_material_changes
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.batch_support import delete_batch
    from tests.workbench.trial_adoption_support import op_ref
    from tests.workbench.trial_support import NOW, batch_command, read_draft

    case = trial_case
    batch_command(case, "B1", quantity=1)
    case.batch("B2", quantity=2)
    op_a = case.operation("B2", seq=1, piece_id="A", op_code="B2-A", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    op_b = case.operation("B2", seq=1, piece_id="B", op_code="B2-B", machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    op_a_ref, op_b_ref, b2_ref = op_ref(case.conn, op_a), op_ref(case.conn, op_b), case.ref("batch", "B2")

    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True, mode="single_instance", target_ref=b2_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b2_ref, normalize_material_changes({
            "removed_keys": [],
            "rows": [
                {"row_key": None, "material_ref": case.ref("material", "STEEL"), "required_quantity": 2, "available_quantity": 0, "operation_ref": None, "arrivals": []},
            ],
        }))

    accepted = case.accept(
        key="r9a2-part-del-run-01",
        settings=case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-25", material_strategy="stage"),
    )
    run = WorkbenchRunWorker(case.conn, clock=lambda: NOW, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "partial", run
    cand_ref = run["candidates"][0]["candidate_ref"]

    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="r9a2-part-del-crt-01")
    draft = changed(case, draft, start="2026-09-09T13:00:00", machine="M2", operator="O2", key="r9a2-part-del-chg-01")
    saved = trial_service(case.conn).save(
        draft["draft_ref"], {"name": "参与待料分件删除前方案"}, draft["write_context"]["write_token"], "r9a2-part-del-sav-01"
    )["data"]
    client = api(case)
    scenario_path = BASE + saved["scenario_ref"]
    draft_path = f"/api/workbench/v1/trial/drafts/{draft['draft_ref']}"

    adopt_ok = client.post(scenario_path + "/adopt-preview", json={})
    assert adopt_ok.status_code == 200 and adopt_ok.get_json()["data"]["validation"]["can_adopt"] is True
    adopt_token = adopt_ok.get_json()["data"]["write_context"]["write_token"]
    sa_ok = client.post(draft_path + "/save-and-adopt-preview", json={"expected_revision": draft["revision"]})
    assert sa_ok.status_code == 200 and sa_ok.get_json()["data"]["validation"]["can_adopt"] is True
    sa_token = sa_ok.get_json()["data"]["write_context"]["write_token"]

    delete_batch(case.conn, "B2")

    def _assert_dual(items):
        matched = [item for item in items if item["code"] == "operation_identity_changed"]
        assert len(matched) == 2, items
        by_op = {item["operation_ref"]: item for item in matched}
        assert set(by_op) == {op_a_ref, op_b_ref}
        for ref, piece in ((op_a_ref, "A"), (op_b_ref, "B")):
            row = by_op[ref]
            assert row["batch_id"] == "B2" and f"分件 {piece}" in row["message"] and row["severity"] == "blocker"

    reread = read_draft(case.conn, draft["draft_ref"])
    _assert_dual(reread["validation"]["issues"])
    saved_after = written_scenario(trial_service(case.conn), trial_service(case.conn).save(
        draft["draft_ref"], {"name": "参与待料分件删除后方案"}, reread["write_context"]["write_token"], "r9a2-part-del-sav-02"
    ))
    _assert_dual(saved_after["validation"]["issues"])
    _assert_dual(read_scenario(case.conn, saved_after["scenario_ref"])["validation"]["issues"])

    for label, path, body in (
        ("adopt-preview", scenario_path + "/adopt-preview", {}),
        ("save-and-adopt-preview", draft_path + "/save-and-adopt-preview", {"expected_revision": draft["revision"]}),
    ):
        resp = client.post(path, json=body)
        assert resp.status_code == 200, (label, resp.get_json())
        data = resp.get_json()["data"]
        assert data["validation"]["can_adopt"] is False
        assert data["validation"]["issues"][0]["code"] == "scenario_work_changed"
        _assert_dual(data["validation"]["issues"])
        _assert_dual(data["write_context"]["blocked_reasons"])

    for label, path, body in (
        ("adopt", scenario_path + "/adopt", {"write_token": adopt_token, "request_key": "r9a2-part-del-adp-01", "input": INTENT}),
        (
            "save-and-adopt",
            draft_path + "/save-and-adopt",
            {
                "write_token": sa_token,
                "request_key": "r9a2-part-del-sad-01",
                "input": {"name": "参与待料删除后一步采用", "reason": "验证 :186 双分件 409", "declared_operator": "计划员"},
            },
        ),
    ):
        resp = client.post(path, json=body)
        payload = resp.get_json()
        assert resp.status_code == 409, (label, payload)
        assert payload["error"]["code"] == "scenario_work_changed", (label, payload)
        _assert_dual(payload["error"]["conflicts"])


def _four_adoption_entries(client, saved, draft, adopt_token, sa_token, key):
    """R10-A2：依次打四个公开采用入口（两类 200 预检 + 两类持删改前真票的 409 提交），每个入口给出它自己的试调行
    （方案或草稿，按工序引用索引 task_ref）、首条主码与带定位的明细（code, task_ref, related_task_ref）；409 信封只在
    有带定位的明细时才带 ``conflicts``。"""
    scenario_path = BASE + saved["scenario_ref"]
    draft_path = f"/api/workbench/v1/trial/drafts/{draft['draft_ref']}"
    scenario_rows = {task["operation_ref"]: task["task_ref"] for task in saved["tasks"]}
    draft_rows = {task["operation_ref"]: task["task_ref"] for task in draft["tasks"]}

    def located(items):
        return [(item["code"], item["task_ref"], item.get("related_task_ref")) for item in items if "task_ref" in item]

    entries = []
    for path, body, rows in (
        (scenario_path + "/adopt-preview", {}, scenario_rows),
        (draft_path + "/save-and-adopt-preview", {"expected_revision": draft["revision"]}, draft_rows),
    ):
        response = client.post(path, json=body)
        assert response.status_code == 200, response.get_json()
        data = response.get_json()["data"]
        assert data["validation"]["can_adopt"] is False and data["write_context"]["write_token"] is None
        assert data["write_context"]["blocked_reasons"] == data["validation"]["issues"]
        entries.append((rows, data["validation"]["issues"][0]["code"], located(data["validation"]["issues"])))
    for path, body, rows in (
        (scenario_path + "/adopt", {"write_token": adopt_token, "request_key": key + "-adopt", "input": INTENT},
         scenario_rows),
        (draft_path + "/save-and-adopt",
         {"write_token": sa_token, "request_key": key + "-save-adopt", "input": {"name": "一步采用", **INTENT}},
         draft_rows),
    ):
        response = client.post(path, json=body)
        assert response.status_code == 409, response.get_json()
        error = response.get_json()["error"]
        entries.append((rows, error["code"], located(error.get("conflicts", []))))
    return entries


def _adoptable_tokens(client, saved, draft):
    """删改前先取两张真票：已存方案采用与草稿一步采用的预检都通过。"""
    adopt = client.post(BASE + saved["scenario_ref"] + "/adopt-preview", json={}).get_json()["data"]
    save_adopt = client.post(f"/api/workbench/v1/trial/drafts/{draft['draft_ref']}/save-and-adopt-preview",
                             json={"expected_revision": draft["revision"]}).get_json()["data"]
    assert adopt["validation"]["can_adopt"] is True and save_adopt["validation"]["can_adopt"] is True
    return adopt["write_context"]["write_token"], save_adopt["write_context"]["write_token"]


def test_pinned_lead_keeps_both_split_piece_identity_conflicts_on_all_four_adoption_entries(trial_case):
    """R10-A2：候选根试调改了 B1 后，外部钉死 B1、删除另一批 B2（两件分件都已排）：四个公开采用入口首条都是
    pinned_arrangement_changed（只出现一次），后面完整带上两件分件各自 task_ref 的 operation_identity_changed。"""
    from contextlib import nullcontext

    from core.services.workbench.batch.pinning import WorkbenchBatchPinService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.batch_support import delete_batch
    from tests.workbench.trial_adoption_support import op_ref
    from tests.workbench.trial_support import NOW, move, run_and_adopt, save_scenario

    case = trial_case
    _, v1 = run_and_adopt(case, "a2-pin-v1", "B1", start_date="2026-09-09")
    case.batch("B2", quantity=2)
    op_a = case.operation("B2", seq=1, piece_id="A", op_code="B2-A", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    op_b = case.operation("B2", seq=1, piece_id="B", op_code="B2-B", machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    accepted = case.accept(key="r10-a2-pin-run-0001", settings=case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-20"))
    run = WorkbenchRunWorker(case.conn, clock=lambda: NOW, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    draft = create(case, {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}, key="r10-a2-pin-create-01")
    b1_ref, a_ref, b_ref = op_ref(case.conn, case.op_id), op_ref(case.conn, op_a), op_ref(case.conn, op_b)
    draft = move(case, draft, b1_ref, machine="M1", operator="O1", start="2026-09-09T14:00:00", key="r10-a2-pin-move-0001")
    saved = save_scenario(case.conn, draft, "钉死前方案", "r10-a2-pin-save-0001")
    client = api(case)
    adopt_token, sa_token = _adoptable_tokens(client, saved, draft)

    assert WorkbenchBatchPinService(case.conn).set_pin(
        case.ref("batch", "B1"), {"pinned": True}, request_key="r10-a2-pin-on-00001")["result"] == "committed"
    delete_batch(case.conn, "B2")
    for rows, code, located in _four_adoption_entries(client, saved, draft, adopt_token, sa_token, "r10-a2-pin"):
        assert code == "pinned_arrangement_changed"
        assert located[0] == ("pinned_arrangement_changed", rows[b1_ref], None)
        assert sorted(located[1:]) == sorted(("operation_identity_changed", rows[ref], None) for ref in (a_ref, b_ref))
    assert case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0] == v1["version"]


def test_work_changed_lead_keeps_both_started_split_piece_precedence_conflicts_on_all_four_entries(trial_case):
    """R10-A2：候选根试调取票后，B2 第 2 道两件分件在第 1 道完工前现场开工、另一批 B3 被删除：四个公开采用入口首条都是
    scenario_work_changed，后面完整带上 B3 的 operation_identity_changed、两件分件各自的 wip_eta_expired 与指向第 1 道的
    precedence_violation（同码同文案、定位不同的冲突各自保留）。"""
    from contextlib import nullcontext

    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.batch_support import delete_batch
    from tests.workbench.trial_adoption_support import op_ref
    from tests.workbench.trial_support import NOW, move, report_internal, run_and_adopt, save_scenario

    case = trial_case
    case.batch("B2", quantity=2)
    op_c1 = case.operation("B2", seq=1, machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US // 2)
    op_a = case.operation("B2", seq=2, piece_id="A", op_code="B2-A", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    op_b = case.operation("B2", seq=2, piece_id="B", op_code="B2-B", machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = run_and_adopt(case, "a2-topo-v1", "B1", "B2", start_date="2026-09-09")
    case.batch("B3", quantity=1)
    op_3 = case.operation("B3", seq=1, machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    accepted = case.accept(key="r10-a2-topo-run-001", settings=case.settings("B1", "B2", "B3", start_date="2026-09-09", end_date="2026-09-20"))
    run = WorkbenchRunWorker(case.conn, clock=lambda: NOW, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    draft = create(case, {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}, key="r10-a2-topo-create-1")
    c1_ref, a_ref, b_ref, b3_ref = (op_ref(case.conn, op_id) for op_id in (op_c1, op_a, op_b, op_3))
    draft = move(case, draft, b3_ref, machine="M3", operator="O3", start="2026-09-09T15:00:00", key="r10-a2-topo-move-001")
    saved = save_scenario(case.conn, draft, "现场开工前方案", "r10-a2-topo-save-001")
    client = api(case)
    adopt_token, sa_token = _adoptable_tokens(client, saved, draft)

    for op_id, machine, operator in ((op_a, "M2", "O2"), (op_b, "M3", "O3")):
        report_internal(case, v1["version"], op_id, 0, start="2026-09-09T08:00:00", end="2026-09-09T08:30:00", hours=0.5,
                        machine=machine, operator=operator)
    delete_batch(case.conn, "B3")
    for rows, code, located in _four_adoption_entries(client, saved, draft, adopt_token, sa_token, "r10-a2-topo"):
        assert code == "scenario_work_changed"
        assert sorted(located) == sorted([
            ("operation_identity_changed", rows[b3_ref], None),
            *(("wip_eta_expired", rows[ref], None) for ref in (a_ref, b_ref)),
            *(("precedence_violation", rows[ref], rows[c1_ref]) for ref in (a_ref, b_ref)),
        ])
    assert case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0] == v1["version"]


def test_resource_identity_lead_keeps_machine_missing_task_on_all_four_adoption_entries(trial_case):
    """R10-A2：试调把 B1 挪到只在试调里用的 M3/O3，取票后解除 O3 的设备授权并删除 M3：四个公开采用入口首条都是
    scenario_resource_identity_changed，后面带上定位到该任务的 machine_missing。"""
    from core.services.workbench.resource.operator_machine_permissions import WorkbenchOperatorMachinePermissions
    from tests.workbench.resource_entity_support import run_resource
    from tests.workbench.trial_adoption_support import op_ref
    from tests.workbench.trial_support import move, run_and_adopt, save_scenario

    case = trial_case
    _, v1 = run_and_adopt(case, "a2-res-v1", "B1", start_date="2026-09-09")
    b1_ref = op_ref(case.conn, case.op_id)
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="r10-a2-res-create-01")
    draft = move(case, draft, b1_ref, machine="M3", operator="O3", start="2026-09-09T13:00:00", key="r10-a2-res-move-0001")
    saved = save_scenario(case.conn, draft, "独占设备方案", "r10-a2-res-save-0001")
    client = api(case)
    adopt_token, sa_token = _adoptable_tokens(client, saved, draft)

    permissions = WorkbenchOperatorMachinePermissions(case.conn)
    revoked = permissions.preview(case.ref("operator", "O3"), [])
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        permissions.confirm(revoked)
    assert run_resource(case.conn, "machine", "delete", {}, code="M3")["result"] == "committed"
    for rows, code, located in _four_adoption_entries(client, saved, draft, adopt_token, sa_token, "r10-a2-res"):
        assert code == "scenario_resource_identity_changed"
        assert located == [("machine_missing", rows[b1_ref], None)]
    assert case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0] == v1["version"]


def _one_day_calendar(case, operator, efficiency_bp):
    """``operator`` 在 2026-09-09 的个人日历：与全局同为 08:00-16:00，效率 ``efficiency_bp``（万分比）。"""
    case.conn.execute(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
        "VALUES (?,'2026-09-09','workday',?,'yes','yes','[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')",
        (operator, efficiency_bp),
    )
    case.conn.commit()


def _b2_moved_to_m3_o3(case, key):
    """v1 排 B1（O1，个人日历半速，目录里排第 0 个人员）与 1 件 1 小时的 B2；从 v1 建稿，把 B2 改到 M3/O3 的 13:00。"""
    from tests.workbench.trial_adoption_support import op_ref
    from tests.workbench.trial_support import move, run_and_adopt

    case.batch("B2", quantity=1)
    b2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    _one_day_calendar(case, "O1", 5000)
    _, v1 = run_and_adopt(case, key + "-v1", "B1", "B2", start_date="2026-09-09")
    b2_ref = op_ref(case.conn, b2)
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key=key + "-create")
    draft = move(case, draft, b2_ref, machine="M3", operator="O3", start="2026-09-09T13:00:00", key=key + "-move")
    return draft, b2_ref


def _b2_row_codes(data, b2_ref):
    """方案或草稿里 B2 那一行（按工序引用）带定位的问题码，按出现顺序。"""
    task_ref = next(task["task_ref"] for task in data["tasks"] if task["operation_ref"] == b2_ref)
    return [item["code"] for item in data["validation"]["issues"] if item.get("task_ref") == task_ref]


def _adoption_preview_codes(case, saved, draft, b2_ref):
    """已存方案采用预检与草稿一步采用预检各自拦下的、定位到 B2 那一行的问题码。"""
    client = api(case)
    previews = (
        (client.post(BASE + saved["scenario_ref"] + "/adopt-preview", json={}), saved),
        (client.post(f"/api/workbench/v1/trial/drafts/{draft['draft_ref']}/save-and-adopt-preview",
                     json={"expected_revision": draft["revision"]}), draft),
    )
    found = []
    for response, view in previews:
        assert response.status_code == 200, response.get_json()
        data = response.get_json()["data"]
        assert data["validation"]["can_adopt"] is False, data["validation"]
        found.append(_b2_row_codes({"tasks": view["tasks"], "validation": data["validation"]}, b2_ref))
    return found


def test_resources_deleted_and_rebuilt_under_their_codes_are_missing_and_lend_no_qualification_or_calendar(trial_case):
    """A-02：试调把 B2 改到 M3/O3 后，经公开命令解除授权、删掉 M3 与 O3，再以同一编号新建设备与人员（能做这道工种、互相
    授权，新人个人日历倍速，与全局日历、目录第 0 人 O1 的半速都不同）。草稿按永久身份核对：GET、保存与两类采用预检都报
    设备缺失与人员缺失，不借用同号新实体的资质与授权；工时按全局日历照旧 13:00-14:00 成立，不借新人倍速班表，也不落到
    目录第 0 人的半速班表。"""
    from core.services.workbench.resource.operator_machine_permissions import WorkbenchOperatorMachinePermissions
    from tests.workbench.resource_entity_support import run_resource
    from tests.workbench.trial_support import read_draft, save_scenario

    case = trial_case
    draft, b2_ref = _b2_moved_to_m3_o3(case, "a02-rebuilt")
    b2_task = next(task for task in draft["tasks"] if task["operation_ref"] == b2_ref)
    assert (b2_task["start"], b2_task["end"]) == ("2026-09-09T13:00:00", "2026-09-09T14:00:00")
    assert draft["validation"]["issues"] == [], draft["validation"]
    old_refs = (case.ref("machine", "M3"), case.ref("operator", "O3"))

    permissions = WorkbenchOperatorMachinePermissions(case.conn)
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        permissions.confirm(permissions.preview(old_refs[1], []))
    assert run_resource(case.conn, "machine", "delete", {}, code="M3")["result"] == "committed"
    assert run_resource(case.conn, "operator", "delete", {}, code="O3")["result"] == "committed"
    t1_ref = case.ref("op_type", "T1")
    m3_ref = run_resource(case.conn, "machine", "create", {
        "business_code": "M3", "label": "Rebuilt lathe", "fields": {}, "relationships": {"op_type_refs": [t1_ref]},
    })["data"]["entity_ref"]
    o3_ref = run_resource(case.conn, "operator", "create", {
        "business_code": "O3", "label": "Rebuilt operator", "fields": {}, "relationships": {"skill_refs": [t1_ref]},
    })["data"]["entity_ref"]
    assert {m3_ref, o3_ref}.isdisjoint(old_refs)
    granted = permissions.preview(o3_ref, [{"machine_ref": m3_ref, "skill_level": "normal", "is_primary": "yes"}])
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        permissions.confirm(granted)
    _one_day_calendar(case, "O3", 20000)

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = save_scenario(case.conn, reread, "删建设备人员后方案", "a02-rebuilt-save")
    missing = ["machine_missing", "operator_missing"]
    assert _b2_row_codes(reread, b2_ref) == missing, reread["validation"]
    assert _b2_row_codes(saved, b2_ref) == missing, saved["validation"]
    assert _adoption_preview_codes(case, saved, reread, b2_ref) == [missing, missing]


def test_an_inactive_operator_keeps_his_own_calendar_and_is_only_reported_missing(trial_case):
    """A-02：O3 有个人日历（倍速），试调把 B2 改到 M3/O3 的 13:00 按他的班表 13:30 完工；之后 O3 停用。同一永久人员仍在
    现场：GET、保存与两类采用预检只报人员缺失，工时照旧按他本人的倍速班表成立，不改按全局日历。"""
    from tests.workbench.trial_support import read_draft, save_scenario

    case = trial_case
    _one_day_calendar(case, "O3", 20000)
    draft, b2_ref = _b2_moved_to_m3_o3(case, "a02-inactive")
    b2_task = next(task for task in draft["tasks"] if task["operation_ref"] == b2_ref)
    assert (b2_task["start"], b2_task["end"]) == ("2026-09-09T13:00:00", "2026-09-09T13:30:00")
    case.conn.execute("UPDATE Operators SET status='inactive' WHERE operator_id='O3'")
    case.conn.commit()

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = save_scenario(case.conn, reread, "人员停用后方案", "a02-inactive-save")
    assert _b2_row_codes(reread, b2_ref) == ["operator_missing"], reread["validation"]
    assert _b2_row_codes(saved, b2_ref) == ["operator_missing"], saved["validation"]
    assert _adoption_preview_codes(case, saved, reread, b2_ref) == [["operator_missing"], ["operator_missing"]]


@pytest.mark.parametrize("member", ["arranged", "deferred"])
def test_supplier_rebuilt_under_its_code_blocks_the_old_candidate_and_all_four_trial_adoption_entries(trial_case, member):
    """旧候选排了 B1 的外协工序，B2 唯一一道外协工序整批待料、没有排程行；``member`` 那一道由 S1 承接，另一道改由 S3
    承接。取票后经公开命令把 S1 那道外协与零件工艺改派给 S2、删掉已无引用的旧 S1、以同一编号 S1 新建一家供应商并改派回
    新 S1：工序上的业务编号没变，永久身份已换。候选直接采用按现场已变返回 409 snapshot_stale；由这个候选转成的试调，
    已排工序与无槽待料工序同样核对，四个公开采用入口都以 scenario_resource_identity_changed 拦下，正式计划版本不变。"""
    from contextlib import nullcontext

    from core.models.workbench_batch_material import normalize_material_changes
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.batch_support import batch_route_client, post
    from tests.workbench.run_candidate_adoption_support import INTENT as CANDIDATE_INTENT
    from tests.workbench.run_candidate_adoption_support import service as candidate_adoption_service
    from tests.workbench.test_version_archive_trial_reads import rebuild_supplier_under_its_code
    from tests.workbench.trial_adoption_support import external_operation, op_ref
    from tests.workbench.trial_support import NOW, read_draft, save_scenario, settle_part_template

    case = trial_case
    arranged_op = external_operation(case)
    for code in ("S2", "S3"):
        case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES (?,?)", (code, "Supplier " + code))
        case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES (?,'EXT')", (code,))
    case.batch("B2")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        writer = TemplateLineageWriter(case.conn)
        facts = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat())).load()
        rows = [row for row in facts["PartOperations"] if row["part_no"] == "P1" and row["source"] == "external"]
        groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == "P1"}
        writer.copy_prepared_templates([TemplateCopyTarget("B2", writer.prepare_templates(rows, facts=facts, groups=groups))])
    deferred_op = case.conn.execute("SELECT id FROM BatchOperations WHERE batch_id='B2'").fetchone()[0]
    b2_ref = case.ref("batch", "B2")
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=b2_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b2_ref, normalize_material_changes({
            "removed_keys": [], "rows": [{"row_key": None, "material_ref": case.ref("material", "STEEL"),
                                          "required_quantity": 2, "available_quantity": 0, "operation_ref": None,
                                          "arrivals": []}]}))
    settle_part_template(case.conn)
    rebuilt_op, other_op = (arranged_op, deferred_op) if member == "arranged" else (deferred_op, arranged_op)
    other_batch = "B2" if member == "arranged" else "B1"
    response = post(batch_route_client(case.conn), "operation_update",
                    {"operation_ref": op_ref(case.conn, other_op), "fields": {"supplier_ref": case.ref("supplier", "S3")}},
                    key="rebuilt-supplier-other-" + member, ref=case.ref("batch", other_batch))
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()

    accepted = case.accept(key="rebuilt-supplier-run-" + member, settings=case.settings(
        "B1", "B2", start_date="2026-09-09", end_date="2026-09-25", material_strategy="stage"))
    run = WorkbenchRunWorker(case.conn, clock=lambda: NOW, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    cand_ref = run["candidates"][0]["candidate_ref"]
    candidate_adopter = candidate_adoption_service(case.conn)
    checked = candidate_adopter.preview(cand_ref)
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="rebuilt-supplier-create-" + member)
    arranged_ref, deferred_ref = op_ref(case.conn, arranged_op), op_ref(case.conn, deferred_op)
    assert any(task["operation_ref"] == arranged_ref for task in draft["tasks"])
    assert not any(task["operation_ref"] == deferred_ref for task in draft["tasks"])
    assert [item["operation_ref"] for item in draft["unplanned_operations"]] == [deferred_ref]
    saved = save_scenario(case.conn, draft, "删建供应商前方案", "rebuilt-supplier-save-" + member)
    client = api(case)
    adopt_token, sa_token = _adoptable_tokens(client, saved, draft)

    rebuild_supplier_under_its_code(case, [rebuilt_op], key="rebuilt-supplier-" + member)
    # 当前侧不再替换了供应商身份的那一批担保完工（标为待核），另一批照旧。
    created = {row["batch_id"]: row["after"]["completion_state"] for row in draft["impacts"]}
    reread = {row["batch_id"]: row["after"]["completion_state"] for row in read_draft(case.conn, draft["draft_ref"])["impacts"]}
    rebuilt_batch = "B1" if member == "arranged" else "B2"
    assert created[rebuilt_batch] != "unknown" and reread == {**created, rebuilt_batch: "unknown"}, (created, reread)
    with pytest.raises(WorkbenchCommandRejected) as stale:
        candidate_adopter.adopt(cand_ref, checked["write_context"]["write_token"],
                                "rebuilt-supplier-candidate-" + member, CANDIDATE_INTENT)
    assert (stale.value.code, stale.value.status) == ("snapshot_stale", 409)
    for _rows, code, located in _four_adoption_entries(client, saved, draft, adopt_token, sa_token,
                                                       "rebuilt-supplier-" + member):
        assert (code, located) == ("scenario_resource_identity_changed", [])
    blocked = client.post(BASE + saved["scenario_ref"] + "/adopt-preview", json={}).get_json()["data"]["validation"]
    assert blocked["issues"][0]["message"] == "试调方案中的设备、人员、外协供应商或工种已删除或被替换。"
    assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == 0


def test_saved_scenario_adopt_preview_returns_impact_summary_and_skips_it_when_blocked(trial_case):
    """P8-A6：已存方案采用预检成功时返回与方案详情一致的五档 impact_summary；正式采用后方案过期，采用预检被阻断时
    不返回 impact_summary，也不查 WorkbenchPlanImpacts。"""
    case = trial_case
    saved = saved_scenario(case)
    detail = read_scenario(case.conn, saved["scenario_ref"])
    client = api(case)
    path = BASE + saved["scenario_ref"]

    statements = []

    @case.app.before_request
    def _trace_adoption_db():
        g.db.set_trace_callback(statements.append)

    ok_resp = client.post(path + "/adopt-preview", json={})
    assert ok_resp.status_code == 200, ok_resp.get_json()
    ok_data = ok_resp.get_json()["data"]
    assert ok_data["validation"]["can_adopt"] is True
    assert ok_data["impact_summary"] == detail["impact_summary"]

    adopted = client.post(
        path + "/adopt",
        json={
            "write_token": ok_data["write_context"]["write_token"],
            "request_key": "p8-a6-commit-no-impact-read",
            "input": INTENT,
        },
    )
    assert adopted.status_code == 200, adopted.get_json()

    # 已过期（已有新版正式计划）时采用预检被阻断：不返回 impact_summary 且不查 WorkbenchPlanImpacts。
    statements.clear()
    blocked = client.post(path + "/adopt-preview", json={})
    assert blocked.status_code == 200, blocked.get_json()
    blocked_data = blocked.get_json()["data"]
    assert blocked_data["validation"]["can_adopt"] is False
    assert "impact_summary" not in blocked_data
    assert statements
    assert not any("WorkbenchPlanImpacts" in sql for sql in statements), statements
