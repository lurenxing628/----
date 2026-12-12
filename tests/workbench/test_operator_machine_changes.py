"""Single and imported permissions apply one final write per changed relationship; primary is per link."""

import re
from collections import Counter
from datetime import datetime
from io import BytesIO

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.transaction import TransactionManager
from core.models.operator_machine import OperatorMachine
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_action import resource_scope_request
from core.services.personnel.operator_machine_changes import prepare_operator_machine_changes
from core.services.personnel.operator_machine_service import OperatorMachineService
from core.services.workbench.facts.table_cells import text_cell
from core.services.workbench.resource.operator_machine_permissions import WorkbenchOperatorMachinePermissions
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from core.services.workbench.resource.relation_files.files import WorkbenchRelationFileService
from data.repositories.operator_machine_repo import OperatorMachineRepository
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.resource_entity_support import identity_for, resource_database  # noqa: F401
from tests.workbench.resource_file_support import file_bytes
from web.bootstrap.app_config import Config
from web.routes.workbench.operator_machine_permissions import register_operator_machine_routes
from web.routes.workbench.relation_files import register_relation_file_routes
from web.routes.workbench.resources import register_resource_routes
from web.routes.workbench.write_context import issue_write_context
from web.runtime_host import install_wall_clock


def _machines(conn):
    for code in ("M2", "M3"):
        insert_row(conn, "Machines", {"machine_id": code, "name": code})
        insert_row(conn, "MachineOpTypes", {"machine_id": code, "op_type_id": "OT1"})
    conn.commit()


def _rows(conn):
    return [tuple(row) for row in conn.execute(
        "SELECT machine_id,skill_level,is_primary FROM OperatorMachine WHERE operator_id='O1' ORDER BY machine_id")]


def _writes(monkeypatch):
    written = []
    update, add, remove = OperatorMachineRepository.update_fields, OperatorMachineRepository.add, OperatorMachineRepository.remove

    def tracked_update(self, operator, machine, **fields):
        written.append((operator, machine, "update"))
        return update(self, operator, machine, **fields)

    def tracked_add(self, operator, machine, **fields):
        written.append((operator, machine, "add"))
        return add(self, operator, machine, **fields)

    def tracked_remove(self, operator, machine):
        written.append((operator, machine, "remove"))
        return remove(self, operator, machine)

    monkeypatch.setattr(OperatorMachineRepository, "update_fields", tracked_update)
    monkeypatch.setattr(OperatorMachineRepository, "add", tracked_add)
    monkeypatch.setattr(OperatorMachineRepository, "remove", tracked_remove)
    return written


def test_public_single_and_batch_apply_write_only_the_requested_links(resource_conn, monkeypatch):
    conn = resource_conn
    _machines(conn)
    service = OperatorMachineService(conn)
    written = _writes(monkeypatch)
    expert_primary = {"skill_level": "expert", "is_primary": "yes"}
    with TransactionManager(conn).transaction():
        current = service.repo.list_simple_rows_for_operators(["O1"])
        changes = prepare_operator_machine_changes(current, {("O1", "M2"): expert_primary})
        service.apply_changes(changes)
    # 新设一台主操不牵动原来那台：M1 仍是主操，只新增 M2 一行。
    assert _rows(conn) == [("M1", "expert", "yes"), ("M2", "expert", "yes")]
    assert written == [("O1", "M2", "add")]
    written.clear()
    with TransactionManager(conn).transaction():
        current = service.repo.list_simple_rows_for_operators(["O1"])
        changes = prepare_operator_machine_changes(current, {("O1", "M2"): expert_primary})
        service.apply_changes(changes)
    assert written == [] and changes.diffs[("O1", "M2")].result == "unchanged"

    with TransactionManager(conn).transaction():
        current = service.repo.list_simple_rows_for_operators(["O1"])
        changes = prepare_operator_machine_changes(current, {("O1", "M1"): {"skill_level": "normal"},
                                                             ("O1", "M3"): expert_primary})
        service.apply_changes(changes)
    assert _rows(conn) == [("M1", "normal", "yes"), ("M2", "expert", "yes"), ("M3", "expert", "yes")]
    assert Counter(written) == Counter([("O1", "M1", "update"), ("O1", "M3", "add")])


def test_shared_diff_keeps_unpatched_fields_defaults_new_links_and_never_writes_absent_deletions():
    """三个写入方共用的差异：补丁只改给了的属性，新关系按普通、非主操，删除不存在的关系不写任何东西。"""
    current = [{"operator_id": "O1", "machine_id": "M1", "skill_level": "expert", "is_primary": "yes"},
               {"operator_id": "O1", "machine_id": "M2", "skill_level": "beginner", "is_primary": "no"}]
    changes = prepare_operator_machine_changes(current, {
        ("O1", "M1"): {}, ("O1", "M2"): None, ("O1", "M3"): {}, ("O1", "M4"): None, ("O2", "M1"): {"is_primary": "yes"}})
    assert {key: (diff.result, diff.before, diff.after, diff.changes) for key, diff in changes.diffs.items()} == {
        ("O1", "M1"): ("unchanged", {"skill_level": "expert", "is_primary": "yes"},
                       {"skill_level": "expert", "is_primary": "yes"}, {}),
        ("O1", "M2"): ("delete", {"skill_level": "beginner", "is_primary": "no"}, None, {}),
        ("O1", "M3"): ("new", None, {"skill_level": "normal", "is_primary": "no"}, {}),
        ("O1", "M4"): ("unchanged", None, None, {}),
        ("O2", "M1"): ("new", None, {"skill_level": "normal", "is_primary": "yes"}, {}),
    }
    assert changes.removed == (("O1", "M2"),) and changes.updated == ()
    assert changes.added == (OperatorMachine("O1", "M3", "normal", "no"), OperatorMachine("O2", "M1", "normal", "yes"))
    updated = prepare_operator_machine_changes(current, {("O1", "M2"): {"skill_level": "normal"}})
    assert updated.diffs[("O1", "M2")].changes == {"skill_level": {"before": "beginner", "after": "normal"}}
    assert updated.updated == (OperatorMachine("O1", "M2", "normal", "no"),)


def test_permission_replacement_reuses_capture_and_rejects_stale_before_writing(resource_conn, monkeypatch):
    conn = resource_conn
    _machines(conn)
    insert_row(conn, "OperatorMachine", {"operator_id": "O1", "machine_id": "M2", "skill_level": "beginner"})
    insert_row(conn, "WorkbenchMachineGroups", {"group_id": "G1", "name": "group", "status": "active"})
    insert_row(conn, "WorkbenchMachineGroupMembers", {"machine_id": "M3", "group_id": "G1"})
    conn.commit()
    identity = identity_for(conn, "operator")
    ref = identity.ref
    desired = []
    for code, skill, primary in (("M2", "expert", "no"), ("M3", "normal", "yes")):
        machine = identity_for(conn, "machine", code)
        desired.append({"machine_ref": machine.ref, "skill_level": skill, "is_primary": primary})
    service = WorkbenchOperatorMachinePermissions(conn)
    with service.reader.read_snapshot():
        preview = service.preview(ref, desired)
    written = _writes(monkeypatch)
    sql = []
    conn.set_trace_callback(sql.append)
    with TransactionManager(conn).transaction():
        result = service.confirm(preview)
    conn.set_trace_callback(None)
    assert result.result == "committed"
    assert _rows(conn) == [("M2", "expert", "no"), ("M3", "normal", "yes")]
    assert Counter(written) == Counter([("O1", "M1", "remove"), ("O1", "M2", "update"), ("O1", "M3", "add")])
    assert sum(statement.startswith("SELECT * FROM OperatorMachine WHERE operator_id IN") for statement in sql) == 1
    assert not any(statement == "SELECT * FROM OperatorMachine ORDER BY operator_id,machine_id" for statement in sql)
    # 所选设备只按永久编号捕获身份与关联资料，不当写入主体去读机组成员和设备能力。
    assert not any("FROM WorkbenchMachineGroupMembers" in statement or "FROM MachineOpTypes" in statement
                   for statement in sql), sql

    with service.reader.read_snapshot():
        preview = service.preview(ref, desired)
    conn.execute("UPDATE Machines SET name='changed' WHERE machine_id='M3'")
    conn.commit()
    written.clear()
    with TransactionManager(conn).transaction(), pytest.raises(WorkbenchCommandRejected) as exc:
        service.confirm(preview)
    assert exc.value.code == "stale_write" and written == []


def test_relation_import_writes_each_changed_row_once_and_keeps_untouched_rows(resource_conn, monkeypatch):
    conn = resource_conn
    _machines(conn)
    insert_row(conn, "OperatorMachine", {"operator_id": "O1", "machine_id": "M2", "skill_level": "beginner"})
    conn.commit()
    service = WorkbenchRelationFileService(conn, "operator_machine")
    content = file_bytes([("O1", "M1", "", ""), ("O1", "M2", "熟练", ""), ("O1", "M3", "普通", "是")],
                         headers=("工号", "设备编号", "技能等级", "主操设备"))
    preview = service.preview_import(content, file_format="csv", mode="upsert")
    rows = preview.as_dict()["rows"]
    # M3 成为主操不牵动原主操 M1：M1 那行没填就保持原样，也不需要额外确认。
    assert [row["result"] for row in rows] == ["unchanged", "update", "new"]
    assert not any(row["requires_confirmation"] or row["notes"] for row in rows)
    written = _writes(monkeypatch)
    sql = []
    conn.set_trace_callback(sql.append)
    with TransactionManager(conn).transaction():
        service.confirm_import(preview)
    conn.set_trace_callback(None)
    assert _rows(conn) == [("M1", "expert", "yes"), ("M2", "expert", "no"), ("M3", "normal", "yes")]
    assert Counter(written) == Counter([("O1", "M2", "update"), ("O1", "M3", "add")])
    # 确认时按文件涉及的人一次取回其全部授权，行分类、关联数和写入共用这一份，不读整表。
    link_reads = [statement for statement in sql
                  if statement.lstrip().startswith("SELECT") and "FROM OperatorMachine" in statement]
    assert len(link_reads) == 1 and "WHERE operator_id IN" in link_reads[0], link_reads

    conn.execute("UPDATE OperatorMachine SET skill_level='beginner',is_primary='no' WHERE machine_id='M2'")
    conn.commit()
    content = file_bytes([("O1", "M2", "", "是")],
                         headers=("工号", "设备编号", "技能等级", "主操设备"))
    preview = service.preview_import(content, file_format="csv", mode="upsert")
    assert list(preview.as_dict()["rows"][0]["changes"]) == ["is_primary"]
    with TransactionManager(conn).transaction():
        service.confirm_import(preview)
    assert _rows(conn) == [("M1", "expert", "yes"), ("M2", "beginner", "yes"), ("M3", "normal", "yes")]


def test_permission_form_saves_two_primary_machines_for_one_operator(resource_conn):
    conn = resource_conn
    _machines(conn)
    identity = identity_for(conn, "operator")
    desired = []
    for code, skill in (("M1", "expert"), ("M2", "normal")):
        machine = identity_for(conn, "machine", code)
        desired.append({"machine_ref": machine.ref, "skill_level": skill, "is_primary": "yes"})
    service = WorkbenchOperatorMachinePermissions(conn)
    with service.reader.read_snapshot():
        preview = service.preview(identity.ref, desired)
    assert {row["business_code"]: row["result"] for row in preview.as_dict()["rows"]} == {"M1": "unchanged", "M2": "new"}
    with TransactionManager(conn).transaction():
        outcome = service.confirm(preview)
    assert outcome.result == "committed"
    assert _rows(conn) == [("M1", "expert", "yes"), ("M2", "normal", "yes")]


def test_relation_export_uses_toolbar_scope_and_preserves_column_filters(resource_conn):
    conn = resource_conn
    conn.execute("UPDATE Operators SET name='Alpha' WHERE operator_id='O1'")
    insert_row(conn, "Operators", {"operator_id": "O2", "name": "Bravo"})
    insert_row(conn, "OperatorMachine", {"operator_id": "O2", "machine_id": "M1", "skill_level": "normal", "is_primary": "no"})
    conn.commit()
    service, trace = WorkbenchRelationFileService(conn, "operator_machine"), []
    with service.reader.read_snapshot(capture_fingerprint=False) as read_scope:
        conn.set_trace_callback(trace.append)
        try:
            arguments, count = service.preview_export(read_scope, "filtered", request=resource_scope_request("operator", {"query": "Alpha"}))
            rows = service.export_rows(read_scope, **arguments)
        finally:
            conn.set_trace_callback(None)
    assert count == len(rows) == 1
    assert rows[0]["operator_code"] == "O1" and rows[0]["operator_label"] == "Alpha"
    assert not any(sql.startswith("SELECT * FROM Operators ORDER BY") for sql in trace)
    scope = {"column_filters": {"label": {"mode": "include", "values": [text_cell("Bravo").key]}}}
    with service.reader.read_snapshot(capture_fingerprint=False) as read_scope:
        arguments, count = service.preview_export(read_scope, "filtered", request=resource_scope_request("operator", scope))
        rows = service.export_rows(read_scope, **arguments)
    assert count == len(rows) == 1
    assert rows[0]["operator_code"] == "O2" and rows[0]["operator_label"] == "Bravo"


def test_resource_calendar_summary_reads_its_week_and_time_from_the_request_clock(resource_conn):
    client = _relation_client(resource_conn)
    install_wall_clock(client.application, lambda: datetime(2026, 10, 7, 23, 59, 30, 600000))
    response = client.get("/api/workbench/v1/resources/summary")
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    calendar = body["data"]["calendar"]
    assert (calendar["factory_today"], calendar["week_start"], calendar["week_end"]) == ("2026-10-07", "2026-10-05", "2026-10-11")
    assert calendar["as_of"] == body["meta"]["as_of"] == "2026-10-07T23:59:30"


def _relation_client(conn):
    app = Flask(__name__)
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="relation-route-fixture",
                      EXCEL_MAX_UPLOAD_BYTES=Config.EXCEL_MAX_UPLOAD_BYTES)
    bp = Blueprint("relation_route_test", __name__)
    register_resource_routes(bp)
    register_relation_file_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def isolated_connection():
        g.db = conn

    return app.test_client()


def test_relation_import_routes_confirm_the_retained_preview_once(resource_conn):
    conn = resource_conn
    _machines(conn)
    client, path = _relation_client(conn), "/api/workbench/v1/relation-files/operator_machine/"
    content = file_bytes([("O1", "M2", "熟练", "否")], headers=("工号", "设备编号", "技能等级", "主操设备"))
    response = client.post(path + "preview", content_type="multipart/form-data",
                           data={"file": (BytesIO(content), "relation.csv"), "format": "csv", "mode": "upsert"})
    assert response.status_code == 200, response.get_json()
    preview = response.get_json()["data"]
    assert re.fullmatch(r"[0-9a-f]{32}", preview["actual_source_ref"])
    body = {"request_key": "relation-import-0001", "write_token": preview["write_context"]["write_token"],
            "input": {"preview_ref": preview["preview_ref"]}}
    first = client.post(path + "confirm", json=body)
    assert first.status_code == 200 and first.get_json()["result"] == "committed", first.get_json()
    assert _rows(conn) == [("M1", "expert", "yes"), ("M2", "expert", "no")]
    replay = client.post(path + "confirm", json=body)
    assert replay.status_code == 200 and replay.get_json()["replayed"] is True, replay.get_json()
    assert replay.get_json()["receipt_ref"] == first.get_json()["receipt_ref"]
    assert replay.get_json()["data"] == first.get_json()["data"]
    assert _rows(conn) == [("M1", "expert", "yes"), ("M2", "expert", "no")]


def test_relation_import_rejected_deletion_shows_the_operator_authorization_count_already_read(resource_conn):
    # O1 已授权 M1：同表保留 M1、请求删除并未授权的 M2。删除被拒，这一行仍交出已查得的 O1 授权数，与保留行一致。
    conn = resource_conn
    _machines(conn)
    content = file_bytes([("O1", "M1", "", "", ""), ("O1", "M2", "", "", "删除")],
                         headers=("工号", "设备编号", "技能等级", "主操设备", "操作"))
    response = _relation_client(conn).post(
        "/api/workbench/v1/relation-files/operator_machine/preview", content_type="multipart/form-data",
        data={"file": (BytesIO(content), "relation.csv"), "format": "csv", "mode": "upsert"})
    assert response.status_code == 200, response.get_json()
    kept, refused = response.get_json()["data"]["rows"]
    assert (kept["result"], kept["reference_count"]) == ("unchanged", 1)
    assert (refused["action"], refused["result"], refused["reference_count"]) == ("delete", "rejected", 1)
    assert refused["errors"][-1]["message"] == "系统里没有这条关系，不能删除。请核对工号和设备编号。"


@pytest.mark.parametrize("extra", ({"format": "txt"}, {"mode": "replace"}))
def test_relation_upload_admission_rejects_format_and_mode(resource_conn, extra):
    content = file_bytes([("O1", "M1", "普通", "否")], headers=("工号", "设备编号", "技能等级", "主操设备"))
    response = _relation_client(resource_conn).post(
        "/api/workbench/v1/relation-files/operator_machine/preview", content_type="multipart/form-data",
        data={"file": (BytesIO(content), "relation.csv"), "format": "csv", "mode": "upsert", **extra})
    error = response.get_json()["error"]
    assert (response.status_code, error["code"], error["fields"]) == (400, "invalid_input", [])


@pytest.mark.parametrize("selection", ("filtered", "selected"))
def test_relation_export_routes_reuse_request_reader(resource_conn, selection):
    conn = resource_conn
    client = _relation_client(conn)
    scope = {"query": "O1", "sort": "label"} if selection == "filtered" else {"query": "O1"}
    listed = client.get("/api/workbench/v1/entities/operator", query_string=scope)
    assert listed.status_code == 200, listed.get_json()
    body = {"selection": selection, "scope": scope,
            "snapshot_ref": listed.get_json()["meta"]["snapshot_ref"]}
    if selection == "selected":
        body["refs"] = [listed.get_json()["data"]["entities"][0]["ref"]]
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        preview = client.post("/api/workbench/v1/relation-files/operator_machine/export-preview", json=body)
        assert preview.status_code == 200, preview.get_json()
        preview_statements = statements[:]
        statements.clear()
        exported = client.get("/api/workbench/v1/relation-files/operator_machine/export", query_string={
            "export_ref": preview.get_json()["data"]["export_ref"], "format": "csv"})
        assert exported.status_code == 200, exported.get_json()
    finally:
        conn.set_trace_callback(None)
    assert preview.get_json()["data"]["row_count"] == int(exported.headers["X-Workbench-Row-Count"]) == 1
    for queries in (preview_statements, statements):
        if selection == "selected":
            assert sum("FROM WorkbenchEntityRefs" in sql for sql in queries) == 1, queries
        else:
            assert sum("FROM WorkbenchEntityRefs" in sql for sql in queries) == 0, queries
            assert sum("FROM Operators" in sql for sql in queries) == 1, queries


def test_permission_routes_accept_existing_write_context_and_replay_receipt(resource_conn):
    conn = resource_conn
    _machines(conn)
    app = Flask(__name__)
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="operator-permission-fixture")
    bp = Blueprint("operator_permissions_test", __name__)
    register_operator_machine_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def isolated_connection():
        g.db = conn

    identity = identity_for(conn, "operator")
    with app.app_context(), TransactionManager(conn).transaction():
        _, state = WorkbenchResourceQueryService(conn, "operator").record_state(identity.ref)
        context = issue_write_context(identity.ref, ["operator.update"], state)
    path = "/api/workbench/v1/entities/operator/" + identity.ref + "/machine-permissions/"
    client = app.test_client()
    machine = identity_for(conn, "machine", "M2")
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        bad_resp = client.post(path + "preview", json={"write_token": context["write_token"], "machine_permissions": "bad"})
    finally:
        conn.set_trace_callback(None)
    assert bad_resp.status_code == 422 and statements == []

    statements.clear()
    conn.set_trace_callback(statements.append)
    try:
        response = client.post(path + "preview", json={"write_token": context["write_token"], "machine_permissions": [
            {"machine_ref": machine.ref, "skill_level": "expert", "is_primary": "yes"}]})
    finally:
        conn.set_trace_callback(None)
    assert response.status_code == 200, response.get_json()
    # The preview issues no read snapshot, so it never reads the resource source revisions.
    assert response.get_json()["meta"]["snapshot_ref"] is None
    assert not any("WorkbenchSourceRevisions" in sql for sql in statements), statements
    preview = response.get_json()["data"]
    body = {"request_key": "operator-permission-0001", "write_token": preview["write_context"]["write_token"],
            "input": {"preview_ref": preview["preview_ref"]}}
    other = identity_for(conn, "operator", "EMPTY")
    before = _rows(conn)
    response = client.post("/api/workbench/v1/entities/operator/" + other.ref + "/machine-permissions/confirm",
                           json={**body, "request_key": "operator-permission-0002"})
    assert response.status_code == 409 and response.get_json()["error"]["code"] == "stale_write", response.get_json()
    assert _rows(conn) == before
    response = client.post(path + "confirm", json=body)
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()
    assert _rows(conn) == [("M2", "expert", "yes")]
    response = client.post(path + "confirm", json=body)
    assert response.status_code == 200 and response.get_json()["replayed"] is True


def test_permission_replacement_preserves_internal_whitespace_operator_and_machine_identities(resource_conn):
    conn = resource_conn
    insert_row(conn, "Operators", {"operator_id": "O 1", "name": "Spaced Operator"})
    insert_row(conn, "Machines", {"machine_id": "M 1", "name": "Spaced Machine"})
    insert_row(conn, "MachineOpTypes", {"machine_id": "M 1", "op_type_id": "OT1"})
    conn.commit()
    spaced_operator = identity_for(conn, "operator", "O 1")
    spaced_machine = identity_for(conn, "machine", "M 1")
    assert _rows(conn) == [("M1", "expert", "yes")]

    def spaced_rows():
        return [tuple(row) for row in conn.execute(
            "SELECT operator_id,machine_id,skill_level,is_primary FROM OperatorMachine WHERE operator_id='O 1'")]

    service = WorkbenchOperatorMachinePermissions(conn)

    preview = service.preview(
        spaced_operator.ref,
        [{"machine_ref": spaced_machine.ref, "skill_level": "beginner", "is_primary": "no"}],
    )
    row = preview.as_dict()["rows"][0]
    assert row["result"] == "new" and row["business_code"] == "M 1"
    with TransactionManager(conn).transaction():
        outcome = service.confirm(preview)
    assert outcome.result == "committed" and outcome.data["business_code"] == "O 1"
    assert spaced_rows() == [("O 1", "M 1", "beginner", "no")]
    assert _rows(conn) == [("M1", "expert", "yes")]

    preview = service.preview(
        spaced_operator.ref,
        [{"machine_ref": spaced_machine.ref, "skill_level": "expert", "is_primary": "yes"}],
    )
    row = preview.as_dict()["rows"][0]
    assert row["result"] == "update" and row["business_code"] == "M 1"
    with TransactionManager(conn).transaction():
        outcome = service.confirm(preview)
    assert outcome.result == "committed" and outcome.data["business_code"] == "O 1"
    assert spaced_rows() == [("O 1", "M 1", "expert", "yes")]
    assert _rows(conn) == [("M1", "expert", "yes")]

    preview = service.preview(spaced_operator.ref, [])
    row = preview.as_dict()["rows"][0]
    assert row["result"] == "delete" and row["business_code"] == "M 1"
    with TransactionManager(conn).transaction():
        outcome = service.confirm(preview)
    assert outcome.result == "committed" and outcome.data["business_code"] == "O 1"
    assert spaced_rows() == []
    assert _rows(conn) == [("M1", "expert", "yes")]


def test_permission_confirm_ignores_other_operator_links_on_same_machine_but_rejects_rename_or_delete(resource_conn):
    """B3-m07：O1 对 M1 预检后，给 O2 新增 M1 授权不令 O1 预检票过期（200 committed）；M1 改名或被删则仍报 409 stale_write。"""
    conn = resource_conn
    _machines(conn)
    insert_row(conn, "Operators", {"operator_id": "O2", "name": "Operator Two"})
    conn.commit()

    app = Flask(__name__)
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="operator-permission-m07-fixture")
    bp = Blueprint("operator_permissions_m07", __name__)
    register_operator_machine_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def isolated_connection():
        g.db = conn

    client = app.test_client()
    o1 = identity_for(conn, "operator", "O1")
    o2 = identity_for(conn, "operator", "O2")
    m1 = identity_for(conn, "machine", "M1")
    m3 = identity_for(conn, "machine", "M3")

    def make_preview(operator_identity, permissions):
        with app.app_context(), TransactionManager(conn).transaction():
            _, state = WorkbenchResourceQueryService(conn, "operator").record_state(operator_identity.ref)
            ctx = issue_write_context(operator_identity.ref, ["operator.update"], state)
        resp = client.post(
            f"/api/workbench/v1/entities/operator/{operator_identity.ref}/machine-permissions/preview",
            json={"write_token": ctx["write_token"], "machine_permissions": permissions},
        )
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()["data"]

    # 1) O1 对 M1 预检 -> O2 新增 M1 授权提交 -> O1 原预检票确认正常 200 committed。
    o1_preview = make_preview(o1, [{"machine_ref": m1.ref, "skill_level": "normal", "is_primary": "no"}])
    o2_preview = make_preview(o2, [{"machine_ref": m1.ref, "skill_level": "beginner", "is_primary": "no"}])
    o2_confirm = client.post(
        f"/api/workbench/v1/entities/operator/{o2.ref}/machine-permissions/confirm",
        json={
            "request_key": "m07-o2-add-m1-0001",
            "write_token": o2_preview["write_context"]["write_token"],
            "input": {"preview_ref": o2_preview["preview_ref"]},
        },
    )
    assert o2_confirm.status_code == 200 and o2_confirm.get_json()["result"] == "committed"

    o1_confirm = client.post(
        f"/api/workbench/v1/entities/operator/{o1.ref}/machine-permissions/confirm",
        json={
            "request_key": "m07-o1-confirm-m1-0001",
            "write_token": o1_preview["write_context"]["write_token"],
            "input": {"preview_ref": o1_preview["preview_ref"]},
        },
    )
    assert o1_confirm.status_code == 200 and o1_confirm.get_json()["result"] == "committed", o1_confirm.get_json()
    assert _rows(conn) == [("M1", "normal", "no")]

    # 2) M1 改名 -> O1 预检票确认报 409 stale_write。
    rename_preview = make_preview(o1, [{"machine_ref": m1.ref, "skill_level": "expert", "is_primary": "yes"}])
    conn.execute("UPDATE Machines SET name='M1 Renamed' WHERE machine_id='M1'")
    conn.commit()
    rename_confirm = client.post(
        f"/api/workbench/v1/entities/operator/{o1.ref}/machine-permissions/confirm",
        json={
            "request_key": "m07-o1-rename-m1-0001",
            "write_token": rename_preview["write_context"]["write_token"],
            "input": {"preview_ref": rename_preview["preview_ref"]},
        },
    )
    assert rename_confirm.status_code == 409 and rename_confirm.get_json()["error"]["code"] == "stale_write"

    # 3) M3 被删除 -> O1 预检票确认报 409 stale_write。
    delete_preview = make_preview(o1, [{"machine_ref": m3.ref, "skill_level": "normal", "is_primary": "yes"}])
    conn.execute("DELETE FROM MachineOpTypes WHERE machine_id='M3'")
    conn.execute("DELETE FROM Machines WHERE machine_id='M3'")
    conn.commit()
    delete_confirm = client.post(
        f"/api/workbench/v1/entities/operator/{o1.ref}/machine-permissions/confirm",
        json={
            "request_key": "m07-o1-delete-m3-0001",
            "write_token": delete_preview["write_context"]["write_token"],
            "input": {"preview_ref": delete_preview["preview_ref"]},
        },
    )
    assert delete_confirm.status_code == 409 and delete_confirm.get_json()["error"]["code"] == "stale_write"


def test_permission_tickets_survive_authorized_machine_remark_but_not_rename_or_own_link_change(resource_conn):
    """人员详情票、授权预检票只签授权设备的永久身份、名称和停用状态：已授权设备只改备注并提交，
    旧详情票再预检、旧预检票再确认都通过；设备改名、本人授权被别人改了，两段都过期；改名后回滚仍通过。"""
    conn = resource_conn
    _machines(conn)
    app = Flask(__name__)
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="operator-permission-related-fixture")
    bp = Blueprint("operator_permissions_related", __name__)
    register_resource_routes(bp)
    register_operator_machine_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def isolated_connection():
        g.db = conn

    client = app.test_client()
    o1, m1, m2 = (identity_for(conn, kind, code) for kind, code in (("operator", "O1"), ("machine", "M1"), ("machine", "M2")))
    path = "/api/workbench/v1/entities/operator/" + o1.ref
    both = [{"machine_ref": m1.ref, "skill_level": "expert", "is_primary": "yes"},
            {"machine_ref": m2.ref, "skill_level": "normal", "is_primary": "no"}]
    only_m1 = both[:1]

    def previewed(token, permissions):
        return client.post(path + "/machine-permissions/preview",
                           json={"write_token": token, "machine_permissions": permissions})

    def opened(permissions):
        detail = client.get(path)
        assert detail.status_code == 200, detail.get_json()
        token = detail.get_json()["data"]["write_context"]["write_token"]
        response = previewed(token, permissions)
        assert response.status_code == 200, response.get_json()
        return token, response.get_json()["data"]

    def confirmed(preview, key):
        return client.post(path + "/machine-permissions/confirm", json={
            "request_key": key, "write_token": preview["write_context"]["write_token"],
            "input": {"preview_ref": preview["preview_ref"]}})

    def stale(response):
        return response.status_code == 409 and response.get_json()["error"]["code"] == "stale_write"

    # 1) 已授权的 M1 只改备注并提交：两段旧票都通过。
    token, preview = opened(both)
    conn.execute("UPDATE Machines SET remark='只改备注' WHERE machine_id='M1'")
    conn.commit()
    assert previewed(token, both).status_code == 200
    response = confirmed(preview, "related-remark-confirm-0001")
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()
    assert _rows(conn) == [("M1", "expert", "yes"), ("M2", "normal", "no")]

    # 2) 已授权的 M2 改名：确认行显示的名称变了，两段旧票都过期。
    token, preview = opened(only_m1)
    conn.execute("UPDATE Machines SET name='M2 改名' WHERE machine_id='M2'")
    conn.commit()
    assert stale(previewed(token, only_m1))
    assert stale(confirmed(preview, "related-rename-confirm-0001"))

    # 3) 本人的授权被别人改了：全量替换不能盖掉它，两段旧票都过期。
    token, preview = opened(only_m1)
    conn.execute("UPDATE OperatorMachine SET skill_level='beginner' WHERE operator_id='O1' AND machine_id='M2'")
    conn.commit()
    assert stale(previewed(token, only_m1))
    assert stale(confirmed(preview, "related-own-link-confirm-0001"))
    assert _rows(conn) == [("M1", "expert", "yes"), ("M2", "beginner", "no")]

    # 4) 改名没提交就回滚：两段旧票都通过。
    token, preview = opened(only_m1)
    conn.execute("UPDATE Machines SET name='临时改名' WHERE machine_id='M1'")
    conn.rollback()
    assert previewed(token, only_m1).status_code == 200
    response = confirmed(preview, "related-rollback-confirm-0001")
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()
    assert _rows(conn) == [("M1", "expert", "yes")]


def test_newly_selected_machine_signs_the_same_related_fact_in_form_and_file_previews(resource_conn):
    """新选设备与已授权设备签同一份关联资料：O1 已有 M1，表单和关联文件都预检新增 M2。M2 只改备注，两份预检照样能确认；
    M2 经设备维护命令改成停机，两份预检都过期，库里不会多出 O1→M2。"""
    conn = resource_conn
    _machines(conn)
    app = Flask(__name__)
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="operator-permission-new-machine-fixture",
                      EXCEL_MAX_UPLOAD_BYTES=Config.EXCEL_MAX_UPLOAD_BYTES)
    bp = Blueprint("operator_permissions_new_machine", __name__)
    register_resource_routes(bp)
    register_operator_machine_routes(bp)
    register_relation_file_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def isolated_connection():
        g.db = conn

    client = app.test_client()
    o1, m1, m2 = (identity_for(conn, kind, code) for kind, code in (("operator", "O1"), ("machine", "M1"), ("machine", "M2")))
    entities = "/api/workbench/v1/entities/"
    form_path = entities + "operator/" + o1.ref + "/machine-permissions/"
    file_path = "/api/workbench/v1/relation-files/operator_machine/"
    permissions = [{"machine_ref": m1.ref, "skill_level": "expert", "is_primary": "yes"},
                   {"machine_ref": m2.ref, "skill_level": "normal", "is_primary": "no"}]
    content = file_bytes([("O1", "M2", "普通", "否")], headers=("工号", "设备编号", "技能等级", "主操设备"))

    def form_preview():
        detail = client.get(entities + "operator/" + o1.ref)
        assert detail.status_code == 200, detail.get_json()
        response = client.post(form_path + "preview", json={
            "write_token": detail.get_json()["data"]["write_context"]["write_token"], "machine_permissions": permissions})
        assert response.status_code == 200, response.get_json()
        return response.get_json()["data"]

    def file_preview():
        response = client.post(file_path + "preview", content_type="multipart/form-data",
                               data={"file": (BytesIO(content), "relation.csv"), "format": "csv", "mode": "upsert"})
        assert response.status_code == 200, response.get_json()
        return response.get_json()["data"]

    def confirmed(path, preview, key):
        return client.post(path + "confirm", json={
            "request_key": key, "write_token": preview["write_context"]["write_token"],
            "input": {"preview_ref": preview["preview_ref"]}})

    def drop_new_link():
        conn.execute("DELETE FROM OperatorMachine WHERE operator_id='O1' AND machine_id='M2'")
        conn.commit()

    # 1) 新选的 M2 只改备注：备注不进关联资料，两份预检都照常确认。
    for path, preview, key in ((form_path, form_preview(), "new-machine-remark-form-0001"),
                               (file_path, file_preview(), "new-machine-remark-file-0001")):
        conn.execute("UPDATE Machines SET remark=? WHERE machine_id='M2'", (key,))
        conn.commit()
        response = confirmed(path, preview, key)
        assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()
        assert _rows(conn) == [("M1", "expert", "yes"), ("M2", "normal", "no")]
        drop_new_link()

    # 2) 预检后 M2 经设备维护命令改成停机：表单与文件的预检都过期，什么也没写。
    form, upload = form_preview(), file_preview()
    machine_context = client.get(entities + "machine/" + m2.ref).get_json()["data"]["write_context"]
    maintained = client.post(entities + "machine/" + m2.ref + "/update", json={
        "request_key": "new-machine-maintain-0001", "write_token": machine_context["write_token"],
        "input": {"fields": {"status": "maintain"}}})
    assert maintained.status_code == 200 and maintained.get_json()["result"] == "committed", maintained.get_json()
    for path, preview, key in ((form_path, form, "new-machine-stale-form-0001"),
                               (file_path, upload, "new-machine-stale-file-0001")):
        response = confirmed(path, preview, key)
        assert response.status_code == 409 and response.get_json()["error"]["code"] == "stale_write", response.get_json()
    assert _rows(conn) == [("M1", "expert", "yes")]
    assert conn.execute("SELECT status FROM Machines WHERE machine_id='M2'").fetchone()[0] == "maintain"
