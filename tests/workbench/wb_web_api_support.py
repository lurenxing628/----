"""Layer-1 workbench batch, process-stage/file, and system maintenance/restore API support (depends only on wb_catalog_support)."""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import pytest
from flask import Blueprint, Flask, current_app, g, request

from core.infrastructure.backup import BackupManager
from core.models.duration import us_to_days, us_to_hours
from core.services.process.workflow_settlement import settle_part_workflows
from core.services.workbench.facts.system_journal import SystemMaintenanceJournal
from core.services.workbench.process.file_codec import encode_process_file
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_catalog_support import (
    all_table_snapshot,
    insert_schedule_row,
    record_template_births,
)
from web.bootstrap import factory
from web.bootstrap.factory import (
    _DEFERRED_DB_ENDPOINTS,
    _MEMORY_ONLY_ENDPOINTS,
    _SELF_GATED_ENDPOINTS,
    check_request_maintenance_gate,
)
from web.bootstrap.launcher_paths import current_runtime_owner
from web.bootstrap.launcher_processes import current_process_executable
from web.bootstrap.launcher_runtime_lock import acquire_runtime_lock, release_runtime_lock
from web.bootstrap.workbench_run_runtime import install_workbench_run_runtime
from web.bootstrap.workbench_system_restore import install_workbench_system_restore_host
from web.routes.workbench.batches import register_batch_routes
from web.routes.workbench.system_routes import register_system_maintenance_routes
from web.runtime_host import install_wall_clock


@pytest.fixture(name="db_path")
def seeded_db_path(tmp_path, seeded_db):
    """每例先复制模块的业务模板，再让 db_env 和 app_client 初始化该副本。"""
    template, _ = seeded_db
    return str(shutil.copyfile(template, tmp_path / "aps_test.db"))


@pytest.fixture(name="env")
def seeded_env(app_client, db_path, seeded_db):
    _, refs = seeded_db
    return app_client, Path(db_path), *refs


def make_isolated_app(name, *, clock=datetime.now, **config):
    app = Flask(name)
    install_wall_clock(app, clock)
    app.config.update(config)
    return app


# ---- Batch API ----
BATCH_BASE = "/api/workbench/v1/entities/batch"


def batch_route_client(conn):
    app = make_isolated_app(__name__, TESTING=True, SECRET_KEY="batch-fixture-only")
    bp = Blueprint("workbench", __name__)
    register_batch_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind():
        g.db = conn

    @app.after_request
    def _private(resp):
        resp.headers["Cache-Control"] = "no-store"
        return resp

    client = app.test_client()
    client.batch_conn = conn
    return client


def batch_ref_for(client, kind="batch", key="FREE-001"):
    return client.batch_conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1", (kind, key)
    ).fetchone()[0]


def batch_list_data(client, **scope):
    resp = client.get(BATCH_BASE, query_string=scope)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _batch_detail(client, ref=None):
    resp = client.get(BATCH_BASE + "/" + (ref or batch_ref_for(client)))
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _batch_body(ctx, payload, key="batch-request-00000001"):
    return {"request_key": key, "write_token": ctx["write_token"], "input": payload}


def _fixture_request_key(conn, prefix):
    return prefix + format(conn.execute("SELECT COUNT(*) FROM WorkbenchCommandReceipts").fetchone()[0] + 1, "04d")


def withdraw_batch(conn, batch_id):
    client = batch_route_client(conn)
    ref = batch_ref_for(client, key=batch_id)
    ctx = _batch_detail(client, ref)["data"]["write_context"]
    resp = client.post(
        BATCH_BASE + "/" + ref + "/withdraw",
        json=_batch_body(
            ctx,
            {"declared_operator": "fixture-operator", "reason": "改期"},
            _fixture_request_key(conn, "fixture-withdraw-"),
        ),
    )
    assert resp.status_code == 200 and resp.get_json()["result"] == "committed", resp.get_json()


def delete_batch(conn, batch_id):
    client = batch_route_client(conn)
    ref = batch_ref_for(client, key=batch_id)
    prev = client.post(
        BATCH_BASE + "/bulk-preview",
        json={
            "scope": {},
            "snapshot_ref": batch_list_data(client)["meta"]["snapshot_ref"],
            "input": {"action": "delete", "refs": [ref], "patch": {}},
        },
    )
    assert prev.status_code == 200, prev.get_json()
    data = prev.get_json()["data"]
    resp = client.post(
        BATCH_BASE + "/bulk-confirm",
        json=_batch_body(
            data["write_context"], {"preview_ref": data["preview_ref"]}, _fixture_request_key(conn, "fixture-delete-")
        ),
    )
    assert resp.status_code == 200 and resp.get_json()["result"] == "committed", resp.get_json()


def batch_assert_error(response, code, status=None):
    val = response.get_json()
    assert response.status_code == status if status else response.status_code >= 400
    assert val["ok"] is False and val["error"]["code"] == code and val["committed"] is False, val
    return val


# ---- Process query/commands/stage/file API ----
PROCESS_BASE = "/api/workbench/v1"
PROCESS_PART = "PROC-001"
PROCESS_METADATA = {"WorkbenchCommandReceipts"}
SEEDED_AT = datetime(2026, 10, 18, tzinfo=timezone.utc)


def seed_process(conn):
    conn.executemany(
        "INSERT INTO OpTypes(op_type_id,name,category) VALUES (?,?,?)",
        [("PROC-IN", "车削", "internal"), ("PROC-Q", "检验", "internal"), ("PROC-EX", "热处理", "external")],
    )
    conn.execute(
        "INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('PROC-S','热处理厂',280800000000,'active')"
    )
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('PROC-S','PROC-EX')")
    conn.executemany(
        "INSERT INTO Parts(part_no,part_name,route_raw,route_parsed,remark) VALUES (?,?,?,?,?)",
        [
            ("PROC-001", "轴套", "10车削20热处理25热处理30检验", "yes", "旧备注必须保留"),
            ("PROC-002", "空路线", None, "no", None),
            ("PROC-003", "未归类", "10待归类", "yes", None),
            ("PROC-004", "只有历史工序", "10车削", "yes", None),
            ("PROC-%_", "字面查询", None, "no", None),
        ],
    )
    conn.execute(
        "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id,remark) VALUES ('PROC-G','PROC-001',20,25,'merged',583200000000,'PROC-S','保留合并规则')"
    )
    conn.executemany(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id,setup_us,unit_us,status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("PROC-001", 10, "PROC-IN", "车削", "internal", None, None, None, 1800000000, 450000000, "active"),
            ("PROC-001", 20, "PROC-EX", "热处理", "external", "PROC-S", 280800000000, "PROC-G", None, None, "active"),
            ("PROC-001", 25, "PROC-EX", "热处理", "external", "PROC-S", 280800000000, "PROC-G", None, None, "active"),
            ("PROC-001", 30, "PROC-Q", "检验", "internal", None, None, None, 0, 0, "active"),
            ("PROC-003", 10, None, "待归类", None, None, None, None, None, None, "active"),
            ("PROC-004", 10, "PROC-IN", "车削", "internal", None, None, None, 6300000000, 1350000000, "deleted"),
        ],
    )
    conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date) VALUES ('PROC-B','PROC-001','轴套',17,'2026-10-01')"
    )
    settle_part_workflows(conn, ["PROC-001", "PROC-002", "PROC-003", "PROC-004", "PROC-%_"], now=SEEDED_AT)
    conn.commit()


def process_ref_for(conn, kind="part", code=PROCESS_PART):
    return conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1", (kind, code)
    ).fetchone()[0]


def process_op_ref(conn, seq=10, part_no=PROCESS_PART):
    row = conn.execute("SELECT id FROM PartOperations WHERE part_no=? AND seq=?", (part_no, seq)).fetchone()
    assert row is not None
    return process_ref_for(conn, "template_operation", str(row[0]))


def process_hours_input(conn, part_no=PROCESS_PART):
    rows = conn.execute(
        "SELECT o.*,r.ref FROM PartOperations o LEFT JOIN WorkbenchEntityRefs r ON r.kind='template_operation' AND r.active=1 AND r.entity_key=CAST(o.id AS TEXT) WHERE o.part_no=? AND o.status='active' ORDER BY o.seq",
        (part_no,),
    ).fetchall()
    assert all(r["ref"] is not None for r in rows)
    ops, active_groups = [], set()
    for r in rows:
        fields = (
            {
                "setup_hours": None if r["setup_us"] is None else us_to_hours(r["setup_us"]),
                "unit_hours": None if r["unit_us"] is None else us_to_hours(r["unit_us"]),
            }
            if r["source"] == "internal"
            else {"external_days": None if r["ext_us"] is None else us_to_days(r["ext_us"])}
        )
        ops.append({"ref": r["ref"], **fields})
        active_groups.add(r["ext_group_id"])
    grows = {
        r["group_id"]: dict(r)
        for r in conn.execute("SELECT * FROM ExternalGroups WHERE part_no=? ORDER BY group_id", (part_no,))
        if r["group_id"] in active_groups and r["merge_mode"] == "merged"
    }
    grefs = {
        k: v.ref for k, v in WorkbenchIdentityRepository(conn).active_map("template_external_group", set(grows)).items()
    }
    return {
        "operations": ops,
        "groups": [{"ref": grefs[k], "total_days": us_to_days(v["total_us"])} for k, v in grows.items()],
    }


def process_success(response):
    body = response.get_json()
    assert response.status_code == 200 and body["ok"] is True, body
    return body


def process_rejected(response, code, status=409, *, committed=False):
    body = response.get_json()
    assert (
        response.status_code == status
        and body["ok"] is False
        and body["committed"] == committed
        and body["error"]["code"] == code
    ), body
    assert response.headers["Cache-Control"] == "no-store"
    return body


def _seed_process_history(conn):
    conn.execute("UPDATE PartOperations SET created_at='2000-01-01 00:00:00'")
    conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_name,source,setup_us,unit_us) VALUES ('STAGE-API-OLD','PROC-B',10,'original batch operation','internal',27000000000,29700000000)"
    )
    key = conn.execute("SELECT id FROM BatchOperations WHERE op_code='STAGE-API-OLD'").fetchone()[0]
    record_template_births(conn, "PROC-B")
    insert_schedule_row(conn, 1, key, "2026-10-01T08:00:00", "2026-10-01T09:00:00")
    conn.commit()


class StageAPI:
    def __init__(self, client):
        self.client = client

    @contextmanager
    def database(self):
        conn = open_test_connection(self.client.application.config["DATABASE_PATH"])
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def ref(self, kind="part", code=PROCESS_PART):
        with self.database() as conn:
            return process_ref_for(conn, kind, code)

    def execute(self, sql, params=()):
        with self.database() as conn:
            conn.execute(sql, params)

    def rows(self, table, where="1=1", params=()):
        with self.database() as conn:
            return [
                dict(r)
                for r in conn.execute('SELECT * FROM "' + table + '" WHERE ' + where + " ORDER BY rowid", params)
            ]

    def snapshot(self):
        with self.database() as conn:
            return all_table_snapshot(conn)

    def preserved(self):
        return {k: v for k, v in self.snapshot()[1].items() if k not in PROCESS_METADATA}

    def detail(self, code=PROCESS_PART):
        resp = self.client.get(PROCESS_BASE + "/entities/part/" + self.ref(code=code))
        body = process_success(resp)
        assert resp.headers["Cache-Control"] == "no-store" and body["meta"]["source"] == "production"
        return body

    def post(self, endpoint, body, code=PROCESS_PART):
        return self.client.post(PROCESS_BASE + "/process/" + self.ref(code=code) + "/" + endpoint, json=body)

    def route(self, code=PROCESS_PART):
        return {"mode": "text", "route_raw": self.rows("Parts", "part_no=?", (code,))[0]["route_raw"]}

    def source(self, code=PROCESS_PART):
        return {
            "operations": [
                {
                    "ref": r["ref"],
                    "source": r["source"],
                    "op_type_ref": r["op_type_ref"],
                    "supplier_ref": r["supplier_ref"],
                }
                for r in self.detail(code)["data"]["operations"]
                if r["status"] == "active"
            ],
            "discard_group_refs": [],
        }

    def preview(self, action, payload, code=PROCESS_PART):
        d = self.detail(code)
        if action == "route_confirm":
            return self.post("route-preview", {**payload["route"], "snapshot_ref": d["meta"]["snapshot_ref"]}, code)
        return self.post(
            "stage-preview", {"action": action, "input": payload, "snapshot_ref": d["meta"]["snapshot_ref"]}, code
        )

    def body(self, action, payload, code=PROCESS_PART, key=None):
        ctx = (
            self.detail(code)["data"]["write_context"]
            if action == "hours_confirm"
            else process_success(self.preview(action, payload, code))["data"]["write_context"]
        )
        return {
            "request_key": key or "stage-api-" + uuid.uuid4().hex,
            "write_token": ctx["write_token"],
            "input": payload,
        }

    def confirm(self, action, payload, code=PROCESS_PART):
        return process_success(self.post(action, self.body(action, payload, code), code))

    def prepare(self, stage="hours", code=PROCESS_PART):
        self.confirm("route_confirm", {"route": self.route(code), "discard_group_refs": []}, code)
        if stage == "hours":
            self.confirm("source_confirm", self.source(code), code)


class FileAPI(StageAPI):
    def file_post(self, kind, action, body):
        return self.client.post(PROCESS_BASE + "/process-files/" + kind + "/" + action, json=body)

    def upload(self, kind, content, fmt="csv", target=None, **extra):
        data = {"file": (BytesIO(content), "input." + fmt), "format": fmt, "mode": "upsert", **extra}
        if target is not None:
            data["target_ref"] = target
        return self.client.post(PROCESS_BASE + "/process-files/" + kind + "/preview", data=data)

    def preview_rows(self, kind, rows, fmt="csv", target=None):
        return process_success(self.upload(kind, encode_process_file(kind, rows, fmt).content, fmt, target))

    def file_body(self, preview, *, groups=None):
        d = preview["data"]
        return {
            "request_key": "file-api-" + uuid.uuid4().hex,
            "write_token": d["write_context"]["write_token"],
            "input": {"preview_ref": d["preview_ref"], "discard_group_refs": groups or []},
        }

    def file_intent(self, kind):
        if kind == "hours":
            self.prepare()
            rows = [
                {"business_code": PROCESS_PART, "sequence": 10, "unit_hours": 2},
                {"business_code": PROCESS_PART, "sequence": 30, "unit_hours": 3},
            ]
        else:
            rows = [
                {"business_code": PROCESS_PART, "label": "Changed label", "remark": "Changed remark"},
                {"business_code": "FILE-NEW", "label": "New part", "route_raw": "10车削"},
            ]
        prev = self.preview_rows(kind, rows)
        assert prev["data"]["can_confirm"], prev
        return self.file_body(prev)

    def export_body(self, *, scope=None, fmt="csv", selection="all", refs=None, target=None, size=2):
        scope = {} if scope is None else scope
        if target is None:
            q = {k: json.dumps(v) if isinstance(v, (list, dict)) else v for k, v in scope.items() if v is not None}
            listed = process_success(self.client.get(PROCESS_BASE + "/entities/part", query_string={**q, "size": size}))
        else:
            listed = process_success(self.client.get(PROCESS_BASE + "/entities/part/" + target))
        body = {
            "format": fmt,
            "selection": selection,
            "scope": scope,
            "page_size": size,
            "snapshot_ref": listed["meta"]["snapshot_ref"],
        }
        if refs is not None:
            body["refs"] = refs
        if target is not None:
            body["target_ref"] = target
        return body, listed

    def download(self, kind, export_ref, **extra):
        return self.client.get(
            PROCESS_BASE + "/process-files/" + kind + "/export", query_string={"export_ref": export_ref, **extra}
        )

    def export(self, kind, **options):
        body, listed = self.export_body(**options)
        prev = process_success(self.file_post(kind, "export-preview", body))
        dl = self.download(kind, prev["data"]["export_ref"])
        assert dl.status_code == 200 and dl.headers["Cache-Control"] == "no-store"
        assert (
            dl.headers["X-Workbench-Snapshot-Ref"] == body["snapshot_ref"]
            and dl.headers["X-Workbench-As-Of"] == listed["meta"]["as_of"]
        )
        return body, prev, dl


@pytest.fixture(name="file_api")
def file_api_fixture(app_client):
    api = FileAPI(app_client)
    with api.database() as conn:
        seed_process(conn)
        _seed_process_history(conn)
    return api


# ---- System maintenance & managed restore API ----
SYSTEM_BASE = "/api/workbench/v1/system"


class SystemTestAPI:
    def __init__(self, root):
        self.root, self.database = root, root / "test.db"
        self.backups, self.logs, self.journal_dir = [root / n for n in ("backups", "logs", "maintenance-results")]
        for d in (self.backups, self.logs, self.journal_dir):
            d.mkdir(exist_ok=True)
        clone_schema_db(self.database)
        self.app = make_isolated_app(
            "system-maintenance-test",
            TESTING=True,
            DATABASE_PATH=str(self.database),
            BACKUP_DIR=str(self.backups),
            LOG_DIR=str(self.logs),
            BACKUP_KEEP_DAYS=7,
            WORKBENCH_SYSTEM_JOURNAL_DIR=str(self.journal_dir),
        )
        bp = Blueprint("system_test", __name__)
        register_system_maintenance_routes(bp)
        self.app.register_blueprint(bp)
        self.app.extensions["aps.ensure_request_db"] = self._ensure_db
        self.app.extensions["aps.check_maintenance_gate"] = lambda *, force_active=False: (
            check_request_maintenance_gate(self.app, force_active=force_active)
        )

        @self.app.before_request
        def _db():
            ep = (request.method, request.path)
            if ep in _MEMORY_ONLY_ENDPOINTS or ep in _SELF_GATED_ENDPOINTS:
                g.app_logger = current_app.logger
                return
            blocked = check_request_maintenance_gate(self.app)
            if blocked is not None:
                return blocked
            g.app_logger = current_app.logger
            if ep not in _DEFERRED_DB_ENDPOINTS:
                self._ensure_db()

        @self.app.teardown_request
        def _close(_err):
            conn = g.pop("db", None)
            if conn is not None:
                conn.close()

        self.client = self.app.test_client()

    def _ensure_db(self):
        if "db" not in g:
            g.db = self.connect()
        return g.db

    def connect(self):
        conn = sqlite3.connect(str(self.database))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def get(self, path, **query):
        return self.client.get(SYSTEM_BASE + path, query_string=query)

    def read(self, path, **query):
        resp = self.get(path, **query)
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()

    def post(self, path, input_value, token, key="system-test-request-0001"):
        return self.client.post(
            SYSTEM_BASE + path, json={"request_key": key, "write_token": token, "input": input_value}
        )

    def post_file(self, path, input_value, token):
        return self.client.post(SYSTEM_BASE + path, json={"write_token": token, "input": input_value})

    def backup(self):
        return BackupManager(str(self.database), str(self.backups), logger=logging.getLogger("system-tests")).backup(
            suffix="test"
        )

    def selected(self):
        return self.read("/backups")["data"]["rows"][0]

    def file_action(self, action, row=None):
        if action == "create":
            return self.post_file("/backups/create", {}, self.read("/backups")["data"]["create_context"]["write_token"])
        row = row or self.selected()
        return self.post_file(
            "/backups/" + action, {"backup_ref": row["backup_ref"]}, row["write_context"]["write_token"]
        )

    def journal(self):
        return SystemMaintenanceJournal(str(self.journal_dir), str(self.database))


class ManagedSystemAPI(SystemTestAPI):
    def __init__(self, app, root):
        self.app, self.root = app, root
        self.database, self.backups = Path(app.config["DATABASE_PATH"]), Path(app.config["BACKUP_DIR"])
        self.logs, self.journal_dir = Path(app.config["LOG_DIR"]), Path(app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"])
        self.client = app.test_client()

    def get(self, path, **query):
        return self.client.get(SYSTEM_BASE + path, query_string=query, buffered=True)

    def post(self, path, input_value, token, key="system-test-request-0001"):
        return self.client.post(
            SYSTEM_BASE + path, json={"request_key": key, "write_token": token, "input": input_value}, buffered=True
        )

    def post_file(self, path, input_value, token):
        return self.client.post(SYSTEM_BASE + path, json={"write_token": token, "input": input_value}, buffered=True)


@pytest.fixture(name="system_api")
def system_api(db_env, tmp_path, monkeypatch):
    monkeypatch.setenv("APS_ENV", "production")
    scope = str(tmp_path / "legacy-restore-host")
    payload = acquire_runtime_lock(
        scope, owner=current_runtime_owner(), exe_path=current_process_executable(), db_path=db_env
    )
    runtime = gate = None
    try:
        app = factory.create_app_core()
        app.config["TESTING"] = True
        gate = app.extensions["workbench_request_lifecycle"]
        runtime = install_workbench_run_runtime(app, runtime_lock=payload)
        install_workbench_system_restore_host(app, runtime=runtime)
        yield ManagedSystemAPI(app, tmp_path)
    finally:
        if runtime is not None:
            assert runtime.shutdown(timeout=15)
        if gate is not None:
            assert gate.shutdown(timeout=15)
        release_runtime_lock(scope, expected_payload=payload)
