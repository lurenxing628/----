"""Outsourcing fixtures use a database built exactly as production creates a new one."""

import logging
from datetime import datetime

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.database import ensure_schema, get_connection
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_outsourcing import raw_facts
from core.services.process.workflow_settlement import settle_part_workflows
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.operations import WorkbenchBatchOperationService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.outsourcing.commands import WorkbenchOutsourcingCommandService
from core.services.workbench.outsourcing.service import WorkbenchOutsourcingService
from tests._support.paths import REPO_ROOT
from tests.workbench.execution_ledger_support import LedgerCase, publish_official_plan
from web.routes.workbench.outsourcing import register_outsourcing_routes
from web.routes.workbench.write_context import admit_write_context, issue_write_context
from web.runtime_host import install_wall_clock

NOW = datetime(2026, 9, 10, 12)
ROOT = "/api/workbench/v1/outsourcing"
# 分批回厂夹具的发出、计划回厂与两次到货时刻。
SENT, PLANNED = "2026-09-07T09:00:00", "2026-09-09T12:00:00"
FIRST, SECOND = "2026-09-08T10:00:00", "2026-09-09T15:00:00"


def original_rows(conn):
    names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
             if not row[0].startswith(("WorkbenchOutsourcing", "sqlite_")) and row[0] != "WorkbenchCommandReceipts"]
    result = {}
    for table in names:
        columns = [row[1] for row in conn.execute('PRAGMA table_info("' + table + '")')]
        selected = ",".join('CASE WHEN 1 THEN "' + column + '" END' for column in columns)
        result[table] = [raw_facts(tuple(row)) for row in conn.execute('SELECT ' + selected + ' FROM "' + table + '" ORDER BY rowid')]
    return result


class OutsourcingCase:
    def __init__(self, path, conn):
        self.path, self.conn, self.counter = path, conn, 0
        self.reader = WorkbenchOutsourcingService(conn)

    def entity_ref(self, kind, code):
        return self.conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1", (kind, code)).fetchone()[0]

    def operation_ref(self, code):
        return self.conn.execute("SELECT r.ref FROM WorkbenchPlanSourceRefs r JOIN BatchOperations o ON r.source_key=CAST(o.id AS TEXT) "
                                 "WHERE r.active=1 AND o.op_code=?", (code,)).fetchone()[0]

    def payload(self, *, merged=False, **patch):
        refs = [self.operation_ref("XO1"), self.operation_ref("XO2")] if merged else [self.operation_ref("XO1")]
        return {"target": {"kind": "merged" if merged else "single", "batch_ref": self.entity_ref("batch", "XB1"),
                           "supplier_ref": self.entity_ref("supplier", "XS1"), "operation_refs": refs},
                "sent": SENT, "planned": PLANNED, "confirmedState": "in_transit", "declared_operator": "Shipping clerk",
                "reason": "Checked dispatch sheet 01", **patch}

    def writer(self, conn=None):
        return WorkbenchOutsourcingCommandService(conn or self.conn, clock=lambda: NOW, actor_provider=lambda: "local-operator",
                                                  context_factory=issue_write_context)

    def preview(self, payload, conn=None):
        return self.writer(conn).preview(payload, now=NOW)

    def confirm(self, preview, *, key=None, conn=None, payload=None):
        self.counter += 1
        token = preview["write_context"]["write_token"]
        return self.writer(conn).execute(payload or preview["input"], request_key=key or f"outsourcing-key-{self.counter:08d}",
            admit_context=lambda subject, action: admit_write_context(token, subject, action))

    def detail(self, ref):
        with self.reader.read_snapshot():
            return self.reader.detail(ref, as_of=NOW, bind_snapshot=lambda _content: None)["item"]


class ArrivalCase(OutsourcingCase):
    """批次 XB1（10 件）的两道外协工序 XB1_01、XB1_02 由工艺结算与批次工序同步生成；``reports`` 是同库的报工入口。"""

    def __init__(self, path, conn):
        super().__init__(path, conn)
        self.reports = LedgerCase(conn)

    def op_id(self, code):
        return self.conn.execute("SELECT id FROM BatchOperations WHERE op_code=?", (code,)).fetchone()[0]

    def payload(self, codes, **patch):
        return {"target": {"kind": "merged" if len(codes) > 1 else "single", "batch_ref": self.entity_ref("batch", "XB1"),
                           "supplier_ref": self.entity_ref("supplier", "XS1"),
                           "operation_refs": [self.operation_ref(code) for code in codes]},
                "sent": SENT, "planned": PLANNED, "confirmedState": "in_transit", "declared_operator": "Shipping clerk",
                **patch}

    def register(self, codes):
        return self.confirm(self.preview(self.payload(codes)))["data"]

    def arrival_input(self, ref, quantity, at, *, sync=True, **patch):
        return {"outsourcing_ref": ref, "declared_operator": "Shipping clerk", "arrival_quantity": quantity,
                "arrival_at": at, "sync_production_report": sync, **patch}

    def arrive(self, ref, quantity, at, *, sync=True, key=None):
        return self.confirm(self.preview(self.arrival_input(ref, quantity, at, sync=sync)), key=key)

    def reports_of(self, code):
        return [tuple(row) for row in self.conn.execute(
            "SELECT p.actual_start, p.actual_end, p.completed_quantity, p.effective_processing_hours, p.actual_machine_ref, "
            "p.actual_operator_ref, p.current_declared_operator FROM WorkbenchProductionReports p "
            "JOIN WorkbenchPlanSourceRefs r ON r.ref=p.operation_ref JOIN BatchOperations o ON CAST(o.id AS TEXT)=r.source_key "
            "WHERE o.op_code=? ORDER BY p.actual_start", (code,))]

    def history(self, ref):
        with self.reader.read_snapshot():
            return self.reader.history(ref, as_of=NOW, bind_snapshot=lambda _content: None)["history"]["items"]


def _scheduled_external_batch(conn, *, merged):
    """两道连续外协工序走工艺结算与批次工序同步；``merged`` 时它们是同一合并外协组。"""
    conn.executescript(
        "INSERT INTO OpTypes(op_type_id,name,category) VALUES ('XT1','Heat treatment','external');"
        "INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES ('XS1','Supplier',172800000000);"
        "INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('XS1','XT1');"
        "INSERT INTO Parts(part_no,part_name,route_parsed) VALUES ('XP1','Part','yes');"
    )
    if merged:
        conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
                     "VALUES ('XG1','XP1',1,2,'merged',172800000000,'XS1')")
    for seq in (1, 2):
        conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id) "
                     "VALUES ('XP1',?,'XT1','Heat treatment','external','XS1',86400000000,?)", (seq, "XG1" if merged else None))
    conn.execute("INSERT INTO Batches(batch_id,part_no,part_name,quantity) VALUES ('XB1','XP1','Part',10)")
    conn.commit()
    with TransactionManager(conn).transaction(begin_immediate=True):
        settle_part_workflows(conn, ["XP1"], now=datetime(2026, 9, 6))
    batch_ref = conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='batch' AND entity_key='XB1' AND active=1").fetchone()[0]
    with TransactionManager(conn).transaction(begin_immediate=True):
        scope = BatchFactScope(BatchFacts(conn, material_day="2026-09-06"), command=True, mode="single_sync",
                               target_ref=batch_ref)
        WorkbenchBatchOperationService(conn).sync_normalized(scope, batch_ref, WorkbenchBatchOperationService.normalize_sync({}))


@pytest.fixture(name="arrival_case")
def arrival_case(tmp_path):
    """``arrival_case(merged=False, planned=True)``：建库并按需把两道外协排进第 1 版正式计划。"""
    opened = []

    def build(*, merged=False, planned=True):
        path = tmp_path / ("arrival-" + str(len(opened)) + ".sqlite")
        ensure_schema(str(path), logging.getLogger(__name__), schema_path=str(REPO_ROOT / "schema.sql"))
        conn = get_connection(str(path))
        opened.append(conn)
        _scheduled_external_batch(conn, merged=merged)
        if planned:
            op_ids = [row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id='XB1' ORDER BY seq")]
            publish_official_plan(conn, 1, [{"op_id": op_id, "machine_id": None, "operator_id": None,
                                             "start_time": "2026-09-07T08:00:00", "end_time": "2026-09-09T18:00:00"}
                                            for op_id in op_ids])
            conn.commit()
        return ArrivalCase(path, conn)

    with Flask(__name__).app_context():
        yield build
    for conn in opened:
        conn.close()


@pytest.fixture(name="outsourcing_case")
def outsourcing_case(tmp_path):
    path = tmp_path / "outsourcing.sqlite"
    ensure_schema(str(path), logging.getLogger(__name__), schema_path=str(REPO_ROOT / "schema.sql"))
    conn = get_connection(str(path))
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('XT1','Heat treatment','external')")
    conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES ('XS1','Supplier',172800000000)")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('XS1','XT1')")
    conn.execute("INSERT INTO Parts(part_no,part_name,remark) VALUES ('XP1','Part',?)", (b"original\x00\xff",))
    conn.execute("INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_date) VALUES ('XB1','XP1','Part',10,'2026-09-11','2026-09-01')")
    for index in range(1, 4):
        conn.execute("INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
                     "VALUES (?,'XB1',?,'XT1','Heat treatment','external','XS1',172800000000)", ("XO" + str(index), index))
    conn.commit()
    with Flask(__name__).app_context():
        yield OutsourcingCase(path, conn)
    conn.close()


def api(case, monkeypatch):
    import web.routes.workbench.outsourcing as module

    # 墙钟照工厂的做法装在应用上；这里只替换本机操作人。
    monkeypatch.setattr(module, "WorkbenchOutsourcingCommandService", lambda conn, **kwargs: WorkbenchOutsourcingCommandService(
        conn, actor_provider=lambda: "http-local-operator", **kwargs))
    app = Flask(__name__)
    install_wall_clock(app, lambda: NOW)
    bp = Blueprint("workbench", __name__)
    register_outsourcing_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def bind():
        g.db = get_connection(str(case.path))

    @app.teardown_request
    def close(error):
        g.db.close()

    return app.test_client()
