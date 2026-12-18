"""Dedicated fixture: temporary SQLite and Flask, never the production app."""

import sqlite3
from contextlib import contextmanager
from datetime import datetime

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.schema_structure import SchemaStructure
from core.infrastructure.workbench_execution_ledger_schema import execution_ledger_contract_issues
from core.services.workbench.facts.archived_capture import ArchivedFactsCapture
from core.services.workbench.facts.preflight_checks import ExternalContextVerdicts, PreflightChecks
from tests.workbench.identity_metadata_support import insert_row, seed_resources
from web.routes.workbench.preflight import register_preflight_routes
from web.runtime_host import install_wall_clock

BASE = "/api/workbench/v1/scheduling/preflight"


def in_memory_capture(tables):
    """内存表 ``tables``（表名 → 命名行，同表各行同列）装成的一份内存读源（``ArchivedFactsCapture``）：索引、资源事实、
    版本归档与历史文档都走生产读源的同一套视图，各建一次。"""
    columns = {name: list(rows[0]) if rows else [] for name, rows in tables.items()}
    return ArchivedFactsCapture({
        "columns": columns,
        "tables": {name: [[row[column] for column in columns[name]] for row in rows] for name, rows in tables.items()},
        "revisions": {},
    })


def in_memory_checks(tables):
    """在内存表 ``tables`` 上按生产同一条路建排产检查：检查的目录与资源事实都取同一份内存读源（``in_memory_capture``）的
    索引与资源事实，人员目录只建一份。"""
    capture = in_memory_capture(tables)
    return PreflightChecks(tables, ExternalContextVerdicts({}), capture.resource_facts, index=capture.index)


def snapshot(conn):
    return {row[0]: [tuple(item) for item in conn.execute('SELECT * FROM "' + row[0] + '" ORDER BY rowid')]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")}


def seed(conn, count=1):
    seed_resources(conn, relations=True)
    conn.execute("UPDATE Machines SET status='active'")
    conn.execute("UPDATE Suppliers SET status='active'")
    for index in range(count):
        code = f"PF-{index:04d}"
        insert_row(conn, "Batches", dict(batch_id=code, part_no="P1", quantity=3, ready_status="yes"))
        insert_row(conn, "BatchOperations", dict(op_code=code + "-1", batch_id=code, seq=1, op_type_id="OT1",
                   op_type_name="精加工", source="internal", setup_us=0, unit_us=0, machine_id="M1", operator_id="O1"))
    conn.commit()


def create_app(conn):
    app = Flask(__name__)
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="preflight-test-only")
    bp = Blueprint("workbench", __name__)
    register_preflight_routes(bp)
    from web.routes.workbench.batches import register_batch_routes

    register_batch_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def isolated_connection():
        g.db = conn

    return app


@pytest.fixture(name="pf")
def pf(schema_conn):
    assert execution_ledger_contract_issues(SchemaStructure(schema_conn)) == []
    seed(schema_conn)
    client = create_app(schema_conn).test_client()
    client.conn = schema_conn
    return client


def ref_for(conn, code="PF-0000"):
    return conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='batch' AND entity_key=? AND active=1", (code,)).fetchone()[0]


def payload(client, **patch):
    return {"batch_refs": [ref_for(client.conn)], "start_date": "2026-09-09", "end_date": "2026-09-09",
            "ready_check": True, "missing_resource_policy": "auto_assign", "completed_policy": "preserve_actuals", **patch}


@contextmanager
def read_only_snapshot(conn):
    before = snapshot(conn)
    schema = [tuple(row) for row in conn.execute("SELECT * FROM sqlite_master ORDER BY name")]
    changes = conn.total_changes
    query_only = conn.execute("PRAGMA query_only").fetchone()[0]
    conn.execute("PRAGMA query_only=ON")
    try:
        # SQLite 3.35 lazily registers PRAGMA virtual tables via sqlite_master authorization.
        conn.execute("SELECT schema_version FROM pragma_schema_version").fetchall()
        conn.execute("SELECT name FROM pragma_table_info('Schedule')").fetchall()
        conn.set_authorizer(deny_writes)
        yield
    finally:
        conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        conn.execute("PRAGMA query_only=" + str(query_only))
    assert snapshot(conn) == before
    assert [tuple(row) for row in conn.execute("SELECT * FROM sqlite_master ORDER BY name")] == schema
    assert conn.total_changes == changes


def checked(client, **patch):
    with read_only_snapshot(client.conn):
        response = client.post(BASE, json=payload(client, **patch))
    assert response.status_code == 200, response.get_json()
    assert response.headers["Cache-Control"] == "no-store"
    return response.get_json()["data"]


def deny_writes(action, _one, _two, _db, _trigger):
    return sqlite3.SQLITE_DENY if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
            sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_DROP_TABLE) else sqlite3.SQLITE_OK
