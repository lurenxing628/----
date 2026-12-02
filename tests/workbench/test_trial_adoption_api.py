"""HTTP method/input boundaries, three-timepoint fidelity, idempotent replay and adoption history."""

from datetime import date, datetime

import pytest
from flask import Blueprint, g

from core.errors import AppError, ErrorCode
from core.infrastructure.transaction import TransactionManager
from core.services.scheduler.template_lineage import TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.trial.adoption import WorkbenchTrialAdoptionService
from core.services.workbench.trial.adoption_history import WorkbenchTrialAdoptionHistoryService
from tests.workbench.trial_adoption_support import BASE, INTENT, KEY, api, preview, saved_scenario
from tests.workbench.trial_adoption_support import service as adoption_service
from tests.workbench.trial_adoption_support import trial_case as trial_case
from tests.workbench.trial_support import (
    candidate,
    change,
    create,
    read_draft,
    read_scenario,
    snapshot,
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

    statements = []
    before, changes = snapshot(case.conn), case.conn.total_changes
    case.conn.set_trace_callback(statements.append)
    try:
        history, history_state = WorkbenchTrialAdoptionHistoryService(case.conn).read(
            saved["scenario_ref"], status="all", page=1, size=20, bind_snapshot=lambda _scope, content: content
        )
    finally:
        case.conn.set_trace_callback(None)
    queries = [sql.upper() for sql in statements if sql.upper().startswith("SELECT")]
    entry_queries = [sql for sql in queries if "FROM WORKBENCHHISTORYENTRIES" in sql]
    assert len(entry_queries) == 1
    assert "JOIN SCHEDULEHISTORY" in entry_queries[0] and "JOIN WORKBENCHCOMMANDRECEIPTS" in entry_queries[0]
    assert entry_queries[0].endswith(" LIMIT 1") and "LIMIT 1001" not in entry_queries[0]
    assert not any("FROM WORKBENCHCOMMANDRECEIPTS" in sql for sql in queries)
    assert not any("WORKBENCHTRIALSCENARIOROWS" in sql for sql in queries)
    join_header_queries = [
        sql for sql in queries
        if "FROM WORKBENCHTRIALSCENARIOS AS S" in sql and "JOIN WORKBENCHTRIALDRAFTS AS D" in sql
    ]
    assert len(join_header_queries) == 1
    assert "SNAPSHOT_JSON" not in join_header_queries[0] and "RESOURCES_JSON" not in join_header_queries[0] and "SELECT *" not in join_header_queries[0]
    assert "ADMISSION_JSON" not in join_header_queries[0] and "VALIDATION_JSON" not in join_header_queries[0]
    assert not any("FROM WORKBENCHTRIALDRAFTS WHERE DRAFT_REF=" in sql for sql in queries)
    snapshot_queries = [sql for sql in queries if "FROM WORKBENCHTRIALSCENARIOS WHERE SCENARIO_REF=" in sql]
    assert len(snapshot_queries) == 1
    assert "SELECT SNAPSHOT_JSON FROM WORKBENCHTRIALSCENARIOS WHERE SCENARIO_REF=" in snapshot_queries[0]
    assert "RESOURCES_JSON" not in snapshot_queries[0]
    assert not any("FROM SCHEDULEHISTORY WHERE VERSION" in sql and "PLAN_REF" in sql for sql in queries)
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


def test_trial_adoption_preserves_three_timepoint_resource_labels(trial_case):
    """Source (T1), draft admission (T2) and scenario save (T3) labels remain distinct across post-save renames."""
    case = trial_case
    case.conn.execute("UPDATE OpTypes SET category='both', name='Turning T1' WHERE op_type_id='T1'")
    case.conn.execute("UPDATE Machines SET name='Lathe 1 T1' WHERE machine_id='M1'")
    case.conn.execute("UPDATE Machines SET name='Lathe 2 T1' WHERE machine_id='M2'")
    case.conn.execute("UPDATE Operators SET name='Operator 1 T1' WHERE operator_id='O1'")
    case.conn.execute("UPDATE Operators SET name='Operator 2 T1' WHERE operator_id='O2'")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,default_days) VALUES ('S1','Supplier T1',1)")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    op2_id = case.operation(seq=2, setup_hours=0, unit_hours=1)
    with TransactionManager(case.conn).transaction():
        writer = TemplateLineageWriter(case.conn)
        cursor = case.conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,"
            "ext_days,setup_hours,unit_hours) VALUES ('P1',3,'T1','Turning','external','S1',1,0,0)"
        )
        facts = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat())).load()
        rows = [row for row in facts["PartOperations"] if row["id"] == cursor.lastrowid]
        groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == "P1"}
        prepared_tpl = writer.prepare_templates(rows, facts=facts, groups=groups)
        writer.copy_prepared_templates("B1", prepared_tpl)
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
    adjusted = change(
        case,
        draft,
        task=op2_index,
        start="2026-09-09T11:00:00",
        machine="M2",
        operator="O2",
        key="three-timepoint-change-01",
    )["data"]
    ext_index = next(idx for idx, task in enumerate(adjusted["tasks"]) if task["sequence"] == 3)
    adjusted = change(
        case,
        adjusted,
        task=ext_index,
        start="2026-09-09T14:00:00",
        machine=None,
        operator=None,
        key="three-timepoint-change-02",
    )["data"]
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

    statements.clear()
    first = client.get(path + "/adoption-history")
    assert first.status_code == 200, first.get_json()
    assert client.get(path + "/adoption-history", query_string={"status": "unavailable"}).status_code == 400
    first_queries = [sql.upper() for sql in statements if sql.upper().startswith("SELECT")]
    join_header_queries = [
        sql for sql in first_queries
        if "FROM WORKBENCHTRIALSCENARIOS AS S" in sql and "JOIN WORKBENCHTRIALDRAFTS AS D" in sql
    ]
    assert len(join_header_queries) == 1
    assert "SNAPSHOT_JSON" not in join_header_queries[0] and "RESOURCES_JSON" not in join_header_queries[0]
    assert "ADMISSION_JSON" not in join_header_queries[0] and "VALIDATION_JSON" not in join_header_queries[0]
    assert not any("FROM WORKBENCHTRIALDRAFTS WHERE" in sql for sql in first_queries)
    snapshot_json_queries = [
        sql for sql in first_queries if "SELECT SNAPSHOT_JSON FROM WORKBENCHTRIALSCENARIOS WHERE SCENARIO_REF=" in sql
    ]
    assert len(snapshot_json_queries) == 1
    assert sum("WORKBENCHTRIALSCENARIOROWS" in sql for sql in first_queries) == 0
    stale_snapshot_ref = first.get_json()["meta"]["snapshot_ref"]
    assert stale_snapshot_ref

    statements.clear()
    beyond_page = client.get(path + "/adoption-history", query_string={"snapshot_ref": stale_snapshot_ref, "page": "2"})
    assert beyond_page.status_code == 400
    assert beyond_page.get_json()["error"]["code"] == "invalid_input"
    beyond_queries = [sql.upper() for sql in statements if sql.upper().startswith("SELECT")]
    assert not any("SNAPSHOT_JSON" in sql or "RESOURCES_JSON" in sql for sql in beyond_queries)

    case.plan(3, [case.op_id])
    case.conn.commit()

    statements.clear()
    stale = client.get(path + "/adoption-history", query_string={"snapshot_ref": stale_snapshot_ref, "page": "2"})
    assert stale.status_code == 409
    assert stale.get_json()["error"]["code"] == "snapshot_stale"
    stale_queries = [sql.upper() for sql in statements if sql.upper().startswith("SELECT")]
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


def test_unreadable_trial_row_json_surfaces_as_typed_storage_corruption(trial_case):
    from core.models.content import StoredJsonCorrupt

    # 已保存方案的存档列和草稿行都由触发器锁定，坏文本只能写进编辑中草稿的 current_json；
    # 它和已保存方案的草稿行走同一个 load_draft 解码。读不出来就是带类型的存储损坏，原样上抛 500。
    case = trial_case
    draft = create(case)
    case.conn.execute("UPDATE WorkbenchTrialRows SET current_json='{' WHERE draft_ref=?", (draft["draft_ref"],))
    case.conn.commit()
    with pytest.raises(StoredJsonCorrupt) as raised:
        read_draft(case.conn, draft["draft_ref"])
    assert (raised.value.code, raised.value.status) == ("storage_failure", 500)


def test_unreadable_live_calendar_in_adoption_preview_stays_storage_failure(trial_case):
    from core.models.content import StoredJsonCorrupt

    # 试调采用只把已保存方案的存档读不出来说成“不能采用”；活表日历读不出来是存储损坏，照常 500，不归到试调数据头上。
    case = trial_case
    saved = saved_scenario(case)
    assert case.conn.execute("UPDATE WorkbenchCalendarDefaults SET periods_json='{'").rowcount > 0
    case.conn.commit()
    with pytest.raises(StoredJsonCorrupt) as raised:
        adoption_service(case.conn).preview(saved["scenario_ref"])
    assert (raised.value.code, raised.value.status) == ("storage_failure", 500)


def test_official_point_event_trial_adopts_after_batch_priority_updated(trial_case):
    """正式计划含普通自制工序与零工时点事件工序，经批次接口改优先级为 urgent 后建试调草稿、保存并正式采用成功。"""
    from tests.workbench.execution_ledger_support import publish_official_plan
    from web.routes.workbench.batches import register_batch_routes

    case = trial_case
    point_op = case.operation(seq=2, setup_hours=0, unit_hours=0)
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
    moved = change(
        case,
        draft,
        task=normal_idx,
        start="2026-09-09T09:00:00",
        machine="M2",
        operator="O2",
        key="trial-point-urgent-change-01",
    )["data"]
    moved = change(
        case,
        moved,
        task=point_idx,
        start="2026-09-09T12:00:00",
        machine="M2",
        operator="O2",
        key="trial-point-urgent-change-02",
    )["data"]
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
