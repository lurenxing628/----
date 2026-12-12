"""Isolated SQLite and registered functions; never import the production app."""

from datetime import datetime

import pytest
from flask import Blueprint, Flask, g

from core.services.workbench.facts.system_journal import system_journal_directory
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository
from data.repositories.workbench_template_lineage_repo import WorkbenchTemplateLineageRepository
from tests._support.sqlite_snapshot import stored_state
from tests.workbench.identity_metadata_support import insert_row, seed_resources
from web.runtime_host import install_wall_clock

BASE = "/api/workbench/v1/entities/batch"


@pytest.fixture(name="batch_client")
def batch_database(schema_conn, tmp_path):
    return create_batch_client(schema_conn, database_path=str(tmp_path / "batch_fixture.db"))


def create_batch_client(schema_conn, database_path=None):
    seed_resources(schema_conn, relations=True)
    schema_conn.execute("UPDATE Machines SET status='active' WHERE machine_id='M1'")
    schema_conn.execute("UPDATE Suppliers SET status='active' WHERE supplier_id='S1'")
    insert_row(schema_conn, "Batches", dict(batch_id="FREE-001", part_no="P1", quantity=5, part_name="historical-copy-name",
                                          priority="normal", ready_status="no", remark="keep-hidden"))
    insert_row(schema_conn, "BatchOperations", dict(op_code="FREE-001_01", batch_id="FREE-001", seq=1,
                op_type_id="OT1", op_type_name="turning", source="internal", setup_hours=None, unit_hours=0))
    record_template_birth(schema_conn, "FREE-001_01")
    schema_conn.commit()
    client = batch_route_client(schema_conn)
    db_path = database_path or schema_conn.execute("PRAGMA database_list").fetchone()[2]
    if db_path:
        client.application.config.update(DATABASE_PATH=db_path, WORKBENCH_SYSTEM_JOURNAL_DIR=system_journal_directory(db_path))
    return client


def batch_route_client(conn):
    """只挂批次公开路由的应用客户端：每个请求都用 ``conn``，墙钟是本机当前时间。"""
    from web.routes.workbench.batches import register_batch_routes

    app = Flask(__name__)
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="batch-fixture-only")
    bp = Blueprint("workbench", __name__)
    register_batch_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def isolated_connection():
        g.db = conn

    @app.after_request
    def private_response(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    client = app.test_client()
    client.batch_conn = conn
    return client


def record_template_birth(conn, op_code):
    """夹具直插的批次工序补上出生血缘：生产里每道批次工序都生于按模板或按实例的复制，这里记为由零件 P1 现有的
    模板工序 21 按模板复制出生（工序永久编号取插入触发器生成的那个）。"""
    op_id = conn.execute("SELECT id FROM BatchOperations WHERE op_code=?", (op_code,)).fetchone()[0]
    template_ref, template_revision = conn.execute(
        "SELECT ref, revision FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key='21' AND active=1"
    ).fetchone()
    WorkbenchTemplateLineageRepository(conn).append_origin(
        WorkbenchPlanIdentityRepository(conn).operation_refs_by_ids([op_id])[op_id],
        template_ref,
        template_revision,
        source_eligible=True,
    )


def ref_for(client, kind="batch", key="FREE-001"):
    return client.batch_conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1", (kind, key)).fetchone()[0]


def list_data(client, **scope):
    response = client.get(BASE, query_string=scope)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def detail(client, ref=None):
    response = client.get(BASE + "/" + (ref or ref_for(client)))
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def body(context, payload, key="batch-request-00000001"):
    return {"request_key": key, "write_token": context["write_token"], "input": payload}


def post(client, action, payload, key="batch-request-00000001", ref=None, context=None):
    if action == "create":
        context = context or list_data(client)["data"]["create_context"]
        path = BASE + "/create"
    else:
        ref = ref or ref_for(client)
        context = context or detail(client, ref)["data"]["write_context"]
        path = BASE + "/" + ref + "/" + action
    return client.post(path, json=body(context, payload, key))


def preview(client, action="update", refs=None, patch=None):
    """按列表当前快照批量预览所选批次（缺省为夹具批次 FREE-001）的 ``action``，返回预览数据。"""
    response = client.post(BASE + "/bulk-preview", json={"scope": {}, "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
        "input": {"action": action, "refs": refs or [ref_for(client)], "patch": patch or {}}})
    assert response.status_code == 200, response.get_json()
    return response.get_json()["data"]


def confirm(client, data, path="/bulk-confirm", key="batch-preview-confirm-001"):
    """凭预览签的写票确认这次预览：``path`` 缺省是批量确认，详情预检传对应的确认路径。"""
    return client.post(BASE + path, json=body(data["write_context"], {"preview_ref": data["preview_ref"]}, key))


def delete_batches(client, refs, key="batch-delete-confirm-0001"):
    """删除只走批量预览与确认：先预览所选批次的删除，再凭预览签的写票确认。"""
    return confirm(client, preview(client, "delete", list(refs)), key=key)


def _fixture_request_key(conn, prefix):
    return prefix + format(conn.execute("SELECT COUNT(*) FROM WorkbenchCommandReceipts").fetchone()[0] + 1, "04d")


def withdraw_batch(conn, batch_id):
    """经公开撤出命令（详情写票 → batch.withdraw）把 ``batch_id`` 从当前正式计划撤出；命令自己开事务并提交。"""
    client = batch_route_client(conn)
    response = post(client, "withdraw", {"declared_operator": "fixture-operator", "reason": "改期"},
                    key=_fixture_request_key(conn, "fixture-withdraw-"), ref=ref_for(client, key=batch_id))
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()


def delete_batch(conn, batch_id):
    """经公开批量删除把 ``batch_id`` 删掉；在当前正式计划里的批次要先撤出。命令自己开事务并提交。"""
    client = batch_route_client(conn)
    response = delete_batches(client, [ref_for(client, key=batch_id)], key=_fixture_request_key(conn, "fixture-delete-"))
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()


def state(client):
    return stored_state(client.batch_conn)


def assert_error(response, code, status=None):
    value = response.get_json()
    assert response.status_code == status if status else response.status_code >= 400
    assert value["ok"] is False and value["error"]["code"] == code, value
    assert value["committed"] is False, value
    return value
