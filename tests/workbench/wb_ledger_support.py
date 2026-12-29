"""Layer-1 workbench ledger/field/dashboard/outsourcing/plan-read test support (depends only on wb_catalog_support)."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from io import BytesIO

import pytest
from flask import Blueprint, Flask, g, request

from core.infrastructure.database import get_connection
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_calibration import CalibrationQuery
from core.models.workbench_dashboard import DashboardQuery
from core.models.workbench_outsourcing import raw_facts
from core.services.process.workflow_settlement import settle_part_workflows
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.calibration.adoption import WorkbenchCalibrationAdoptionService
from core.services.workbench.calibration.service import WorkbenchCalibrationService
from core.services.workbench.dashboard.chassis import (
    build_plan_chassis,
    capture_dashboard_board_raw_from_facts,
    capture_plan_chassis_facts,
    project_dashboard_board,
)
from core.services.workbench.dashboard.commands import WorkbenchDashboardCommandService
from core.services.workbench.dashboard.policy import read_history
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.services.workbench.facts.source_revisions import DASHBOARD_ANALYSIS_SOURCE_KEYS, read_source_revisions
from core.services.workbench.outsourcing.commands import WorkbenchOutsourcingCommandService
from core.services.workbench.outsourcing.service import WorkbenchOutsourcingService
from core.shared.local_datetime import datetime_to_us
from core.shared.refs import new_ref
from data.repositories.workbench_template_lineage_repo import WorkbenchTemplateLineageRepository
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_catalog_support import (
    NOW,
    LedgerCase,
    current_database,
    publish_official_plan,
    typed_snapshot,
)
from web.routes.workbench import dashboard as dashboard_route
from web.routes.workbench.calibration_adoption import register_calibration_adoption_routes
from web.routes.workbench.execution import register_execution_routes
from web.routes.workbench.outsourcing import register_outsourcing_routes
from web.routes.workbench.plan_reads import register_plan_read_routes
from web.routes.workbench.read_budget import PLAN_READ_SLOTS
from web.routes.workbench.resources import register_resource_routes
from web.routes.workbench.write_context import admit_preview, retain_preview
from web.runtime_host import install_wall_clock


def make_isolated_app(name, *, clock=datetime.now, **config):
    app = Flask(name)
    install_wall_clock(app, clock)
    app.config.update(config)
    return app


def mount_route_client(app, bp_name, register_fn, db_factory):
    bp = Blueprint(bp_name, __name__)
    register_fn(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind():
        g.db = db_factory()

    @app.teardown_request
    def _close(_err):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    return app.test_client()


# ---- Template lineage & calibration adoption ----
CALIBRATION_INTENT = {"reason": "Adopt verified completed production samples", "declared_operator": "Declared reviewer"}
CALIBRATION_KEY = "calibration-adoption-request-0001"


class TemplateLineageCase(LedgerCase):
    op_id: int


@pytest.fixture(name="ledger_case")
def ledger_fixture(tmp_path):
    conn = current_database(tmp_path / "template-lineage.sqlite")
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe')")
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
        conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Part')")
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B1','P1',10)")
        case = TemplateLineageCase(conn)
        case.op_id = case.op()
    case.plan(1, [case.op_id])
    try:
        yield case
    finally:
        conn.close()


@pytest.fixture(name="lineage_case")
def lineage_case(ledger_case):
    case = ledger_case
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        case.conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES ('P1',1,'T1','Turning','internal',0,3600000000)"
        )
        settle_part_workflows(case.conn, ["P1"], now=NOW)
    case.lineage_repo = WorkbenchTemplateLineageRepository(case.conn)
    case.template_id = case.conn.execute("SELECT id FROM PartOperations WHERE part_no='P1'").fetchone()[0]
    return case


def instance_for(case, op_id):
    row = case.conn.execute(
        """SELECT o.*, r.ref AS operation_ref, br.ref AS batch_ref, pr.ref AS part_ref, b.quantity
           FROM WorkbenchPlanSourceRefs r
           JOIN BatchOperations o ON o.id=CAST(r.source_key AS INTEGER) AND CAST(o.id AS TEXT)=r.source_key
           JOIN Batches b ON b.batch_id=o.batch_id
           LEFT JOIN WorkbenchEntityRefs br ON br.kind='batch' AND br.active=1 AND br.entity_key=b.batch_id
           LEFT JOIN WorkbenchEntityRefs pr ON pr.kind='part' AND pr.active=1 AND pr.entity_key=b.part_no
           WHERE r.active=1 AND r.source_key=?""",
        (str(op_id),),
    ).fetchone()
    assert row is not None
    return dict(row)


def create_lineage_copy(case, code="COPY-001", *, quantity=10):
    with TransactionManager(case.conn).transaction():
        case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES (?,'P1',?)", (code, quantity))
        writer = TemplateLineageWriter(case.conn)
        facts = BatchFactScope(BatchFacts(case.conn, material_day=NOW.date().isoformat())).load()
        rows = [r for r in facts["PartOperations"] if r["part_no"] == "P1" and r["status"] == "active"]
        groups = {r["group_id"]: r for r in facts["ExternalGroups"] if r["part_no"] == "P1"}
        writer.copy_prepared_templates(
            [TemplateCopyTarget(code, writer.prepare_templates(rows, facts=facts, groups=groups))]
        )
    return case.conn.execute("SELECT id FROM BatchOperations WHERE batch_id=? ORDER BY seq", (code,)).fetchone()[0]


def completed(case, hours, *, prefix="COPY", version=2):
    ids = [create_lineage_copy(case, prefix + "-" + str(i).zfill(3)) for i in range(len(hours))]
    case.plan(version, ids)
    reports = []
    for i, (op_id, val) in enumerate(zip(ids, hours)):
        end = datetime(2026, 9, 9, 10) + timedelta(minutes=i)
        start = end - timedelta(hours=val * 10 + 1)
        reports.append(
            case.command(
                "create",
                case.task(version, op_id),
                case.values(
                    10, effective_processing_hours=val * 10, actual_start=start.isoformat(), actual_end=end.isoformat()
                ),
            )["data"]["rows"][0]
        )
    return ids, reports


def calibration(case):
    svc = WorkbenchCalibrationService(case.conn)
    with svc.read_snapshot():
        rows = svc.read(CalibrationQuery(), as_of=NOW)
    return rows.finalize()


def calibration_service(conn, **kwargs):
    return WorkbenchCalibrationAdoptionService(
        conn,
        **{
            "integration_enabled": True,
            "clock": lambda: NOW,
            "actor_provider": lambda: "local-test-operator",
            "preview_retainer": retain_preview,
            "preview_admitter": admit_preview,
            "admission": PLAN_READ_SLOTS.slot,
            **kwargs,
        },
    )


@pytest.fixture(name="adoption_case")
def adoption_case(lineage_case, monkeypatch):
    case = lineage_case
    case.conn.execute("PRAGMA foreign_keys=ON")
    case.app = make_isolated_app(
        __name__, TESTING=True, SECRET_KEY="co-calibration-adoption-only", WORKBENCH_CALIBRATION_ADOPTION_ENABLED=True
    )
    bp = Blueprint("workbench", __name__)
    register_calibration_adoption_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def _db():
        g.db = case.conn

    monkeypatch.setattr(
        "web.routes.workbench.calibration_adoption._service",
        lambda: calibration_service(
            case.conn, integration_enabled=case.app.config["WORKBENCH_CALIBRATION_ADOPTION_ENABLED"]
        ),
    )
    case.client = case.app.test_client()
    case.template_ref = case.ref("template_operation", str(case.template_id))
    case.db_path = case.conn.execute("PRAGMA database_list").fetchone()[2]
    with case.app.app_context():
        yield case


@pytest.fixture(name="ready_adoption_case")
def ready_adoption_case(adoption_case):
    adoption_case.ids, adoption_case.reports = completed(adoption_case, [1, 2, 3, 4, 5])
    return adoption_case


def calibration_token(case, *, ref=None):
    prev = calibration_service(case.conn).preview(ref or case.template_ref)
    assert prev["validation"]["can_adopt"], prev
    return prev["preview_ref"]


def calibration_connect(case):
    return open_test_connection(case.db_path)


def calibration_snapshot(conn):
    return typed_snapshot(conn, with_rowid=False)


# ---- Field workspace ----
FIELD_BASE = "/api/workbench/v1/execution"
FIELD_READS = {
    "workbench.field_tasks",
    "workbench.field_task",
    "workbench.field_file_template",
    "workbench.field_file_export",
}


def field_success(response):
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.get_json()
    assert body["ok"] is True
    return body


def make_field_app(path):
    app = make_isolated_app("ak-field-only", TESTING=True)
    bp = Blueprint("workbench", __name__)
    register_execution_routes(bp)
    register_resource_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _db():
        g.db = open_test_connection(path)
        if request.method == "GET" or request.path.endswith("/preview") or request.endpoint in FIELD_READS:
            g.db.execute("PRAGMA query_only=ON")

    @app.teardown_request
    def _close(_err):
        g.db.close()

    return app


class FieldAPI:
    def __init__(self, case):
        self.case = case
        self.path = case.conn.execute("PRAGMA database_list").fetchone()[2]
        self.app = make_field_app(self.path)
        self.client = self.app.test_client()

    def read(self, suffix="/tasks", **scope):
        return field_success(self.client.post(FIELD_BASE + suffix, json=scope))

    def detail(self, task):
        return self.read("/tasks/" + task["task_ref"], plan_ref=task["plan_ref"])["data"]["task"]

    def task(self, **scope):
        return self.detail(self.read(**scope)["data"]["tasks"][0])

    def body(self, payload):
        return {"request_key": "field-" + uuid.uuid4().hex, "input": payload}

    @staticmethod
    def expected_summary(task):
        ex = task["execution"]
        return {
            "task_ref": task["task_ref"],
            "execution_state": ex["execution_state"],
            "active_report_count": len(ex["reports"]),
            "known_completed_quantity": ex["known_completed_quantity"],
            "unknown_quantity_count": ex["unknown_record_count"],
            "open_pause_ref": ex["open_pause"]["pause_ref"] if ex["open_pause"] else None,
        }

    def create(self, values=None, task=None):
        t = self.task() if task is None else self.detail(task)
        payload = {**(values or self.case.values(2))}
        payload.setdefault("expected_summary", self.expected_summary(t))
        return field_success(
            self.client.post(
                FIELD_BASE + "/tasks/" + t["task_ref"] + "/reports",
                json=self.body(payload),
            )
        )

    def upload(self, content):
        return self.client.post(FIELD_BASE + "/files/preview", data={"file": (BytesIO(content), "field.xlsx")})

    def confirm_body(self, preview):
        return self.body({"preview_ref": preview["data"]["preview_ref"]})


@pytest.fixture(name="field_api")
def field_api(ledger_case):
    return FieldAPI(ledger_case)


# ---- Dashboard & outsourcing ----
OUTSOURCING_ROOT = "/api/workbench/v1/outsourcing"
SENT, PLANNED = "2026-09-07T09:00:00", "2026-09-09T12:00:00"


def original_rows(conn):
    names = [
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        if not r[0].startswith(("WorkbenchOutsourcing", "sqlite_"))
    ]
    out = {}
    for table in names:
        cols = [r[1] for r in conn.execute('PRAGMA table_info("' + table + '")')]
        sel = ",".join('CASE WHEN 1 THEN "' + c + '" END' for c in cols)
        out[table] = [
            raw_facts(tuple(r)) for r in conn.execute("SELECT " + sel + ' FROM "' + table + '" ORDER BY rowid')
        ]
    return out


class OutsourcingCase:
    def __init__(self, path, conn):
        self.path, self.conn, self.counter = path, conn, 0
        self.reader = WorkbenchOutsourcingService(conn)

    def entity_ref(self, kind, code):
        return self.conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1", (kind, code)
        ).fetchone()[0]

    def operation_ref(self, code):
        return self.conn.execute(
            "SELECT r.ref FROM WorkbenchPlanSourceRefs r JOIN BatchOperations o ON r.source_key=CAST(o.id AS TEXT) WHERE r.active=1 AND o.op_code=?",
            (code,),
        ).fetchone()[0]

    def payload(self, *, merged=False, **patch):
        refs = [self.operation_ref("XO1"), self.operation_ref("XO2")] if merged else [self.operation_ref("XO1")]
        return {
            "target": {
                "kind": "merged" if merged else "single",
                "batch_ref": self.entity_ref("batch", "XB1"),
                "supplier_ref": self.entity_ref("supplier", "XS1"),
                "operation_refs": refs,
            },
            "sent": SENT,
            "planned": PLANNED,
            "confirmedState": "in_transit",
            "declared_operator": "Shipping clerk",
            "reason": "Checked dispatch sheet 01",
            **patch,
        }

    def writer(self, conn=None):
        return WorkbenchOutsourcingCommandService(
            conn or self.conn,
            clock=lambda: NOW,
            actor_provider=lambda: "local-operator",
            preview_retainer=retain_preview,
            preview_admitter=admit_preview,
        )

    def preview(self, payload, conn=None):
        return self.writer(conn).preview(payload, now=NOW)

    def confirm(self, preview, *, key=None, conn=None, preview_ref=None):
        self.counter += 1
        return self.writer(conn).execute(
            preview_ref or preview["preview_ref"],
            request_key=key or f"outsourcing-key-{self.counter:08d}",
        )

    def detail(self, ref):
        with self.reader.read_snapshot():
            return self.reader.detail(ref, as_of=NOW)["item"]


def _seed_external_batch(conn, *, ready_status=None):
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('XT1','Heat treatment','external')")
    conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES ('XS1','Supplier',172800000000)")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('XS1','XT1')")
    conn.execute("INSERT INTO Parts(part_no,part_name,remark) VALUES ('XP1','Part',?)", (b"original\x00\xff",))
    if ready_status is None:
        conn.execute(
            "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_date) VALUES ('XB1','XP1','Part',10,'2026-09-11','2026-09-01')"
        )
    else:
        conn.execute(
            "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_date,ready_status) VALUES ('XB1','XP1','Part',10,'2026-09-11','2026-09-01',?)",
            (ready_status,),
        )
    for i in range(1, 4):
        conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) VALUES (?,'XB1',?,'XT1','Heat treatment','external','XS1',172800000000)",
            ("XO" + str(i), i),
        )


@pytest.fixture(name="outsourcing_case")
def outsourcing_case(tmp_path):
    path = tmp_path / "outsourcing.sqlite"
    clone_schema_db(path)
    conn = get_connection(str(path))
    _seed_external_batch(conn)
    conn.commit()
    with Flask(__name__).app_context():
        yield OutsourcingCase(path, conn)
    conn.close()


def outsourcing_api(case, monkeypatch):
    import web.routes.workbench.outsourcing as module

    monkeypatch.setattr(
        module,
        "WorkbenchOutsourcingCommandService",
        lambda conn, **kw: WorkbenchOutsourcingCommandService(conn, actor_provider=lambda: "http-local-operator", **kw),
    )
    app = make_isolated_app(__name__, clock=lambda: NOW)
    return mount_route_client(app, "workbench", register_outsourcing_routes, lambda: get_connection(str(case.path)))


def observe_board_reads(monkeypatch):
    """记录实际加载看板数据的业务日期，包含版本变化后的重读。"""
    days = []
    capture = dashboard_route.capture_dashboard_board_raw
    fallback = dashboard_route.capture_dashboard_board_raw_from_facts

    def read(conn, chassis, material_day):
        days.append(material_day)
        return capture(conn, chassis, material_day)

    def reread(conn, facts, material_day, revisions):
        days.append(material_day)
        return fallback(conn, facts, material_day, revisions)

    monkeypatch.setattr(dashboard_route, "capture_dashboard_board_raw", read)
    monkeypatch.setattr(dashboard_route, "capture_dashboard_board_raw_from_facts", reread)
    return days


class DashboardCase:
    def __init__(self, path, conn, operation_id: int):
        self.path, self.conn, self.op, self.app = path, conn, operation_id, Flask(__name__)

    def read(self):
        reader = WorkbenchDashboardService(self.conn)
        with reader.read_snapshot():
            base_revisions = read_source_revisions(self.conn, DASHBOARD_ANALYSIS_SOURCE_KEYS)
            facts = capture_plan_chassis_facts(self.conn)
            raw = capture_dashboard_board_raw_from_facts(self.conn, facts, NOW.date().isoformat(), base_revisions)
        chassis = build_plan_chassis(facts, base_revisions)
        board = project_dashboard_board(raw, chassis, NOW)
        return reader.prepare_workspace(board, DashboardQuery(size=100), chassis=chassis)

    def item(self, category):
        return next(r for r in self.read()["items"] if r["category"] == category)

    @staticmethod
    def expected_basis(item):
        return {
            "expected_handling_revision": item["handling_revision"],
            "expected_source_state": item["source_state"],
            "expected_risk_code": item["risk"]["code"],
            "expected_source_digest": item["source_digest"],
        }

    def command(self, item, payload, *, key, conn=None, action="transition"):
        writer = WorkbenchDashboardCommandService(
            conn or self.conn, clock=lambda: NOW, actor_provider=lambda: "local-test-operator"
        )
        merged = {**self.expected_basis(item), **payload}
        return writer.execute(
            action,
            item["item_ref"],
            merged,
            request_key=key,
            admission=PLAN_READ_SLOTS.slot,
        )

    def history(self, ref):
        reader = WorkbenchDashboardService(self.conn)
        with reader.read_snapshot():
            saved = reader.repo.stored_by_ref(ref)
            return read_history(reader.repo, ref, 1, 100, total=saved["revision"] if saved else 0)["items"]

    def plan(self, version):
        publish_official_plan(
            self.conn,
            version,
            [
                {
                    "op_id": self.op,
                    "machine_id": "DM1",
                    "operator_id": "DO1",
                    "start_time": "2026-09-09T08:00:00",
                    "end_time": "2026-09-09T10:00:00",
                }
            ],
            adopted_at="2026-09-08T12:00:00",
        )


@pytest.fixture(name="dashboard_case")
def dashboard_case(tmp_path):
    path = tmp_path / "dashboard.sqlite"
    conn = current_database(path)
    conn.execute("BEGIN")
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('DT1','Turning')")
    conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('DM1','Lathe')")
    conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('DM1','DT1')")
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('DO1','Operator')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('DO1','DM1')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('DP1','Part')")
    conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) VALUES ('DB1','DP1','Part',2,'2026-09-08','no')"
    )
    op_id = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) VALUES ('DOP1','DB1',1,'DT1','Turning','internal',1800000000,0)"
    ).lastrowid
    assert op_id is not None
    case = DashboardCase(path, conn, op_id)
    case.plan(1)
    conn.execute("INSERT INTO Materials(material_id,name,unit,stock_qty) VALUES ('DMAT','Steel','kg',900)")
    conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_micro,available_micro,ready_status) VALUES ('DB1','DMAT',10000000,2000000,'no')"
    )
    conn.execute(
        "INSERT INTO MachineDowntimes(downtime_ref,machine_id,start_time,end_time,start_us,end_us,reason_code,reason_detail) VALUES (?,'DM1','2026-09-09 09:00:00','2026-09-09 11:00:00',?,?,'maintenance','Maintenance')",
        (new_ref(), datetime_to_us(datetime(2026, 9, 9, 9)), datetime_to_us(datetime(2026, 9, 9, 11))),
    )
    conn.commit()
    with case.app.app_context():
        yield case
    conn.close()


def follow(**patch):
    return {
        "target_status": "following",
        "owner": "Planner",
        "deadline": "2026-09-11",
        "action": "Check affected operation",
        "remark": "Verified against current formal schedule",
        **patch,
    }


class ExternalCase(DashboardCase):
    def __init__(self, path, conn, operation_id: int):
        super().__init__(path, conn, operation_id)
        self.shipments = OutsourcingCase(path, conn)

    def register(self, index=1, **patch):
        payload = self.shipments.payload(**patch)
        if not patch.get("merged"):
            payload["target"]["operation_refs"] = [self.shipments.operation_ref("XO" + str(index))]
        return self.shipments.confirm(self.shipments.preview(payload))["data"]["outsourcing_ref"]

    def returned(self, ref):
        return self.shipments.confirm(
            self.shipments.preview(
                {
                    "outsourcing_ref": ref,
                    "arrival_quantity": 10,
                    "arrival_at": "2026-09-10T10:00:00",
                    "sync_production_report": False,
                    "declared_operator": "Receiving clerk",
                }
            )
        )


@pytest.fixture(name="external_case")
def external_case(dashboard_case):
    conn = get_connection(str(dashboard_case.path))
    conn.execute("BEGIN")
    _seed_external_batch(conn, ready_status="yes")
    conn.commit()
    yield ExternalCase(dashboard_case.path, conn, dashboard_case.op)
    conn.close()


@pytest.fixture(name="external_handling_case")
def external_handling_case(external_case):
    with external_case.app.app_context():
        yield external_case


def ledger_counts(conn):
    return tuple(
        conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
        for t in ("WorkbenchDashboardStates", "WorkbenchDashboardHistory")
    )


# ---- Plan read API ----
PLAN_READ_BASE = "/api/workbench/v1/plans"
PRIVATE_FIELDS = {
    "schedule_id",
    "op_id",
    "candidate_id",
    "candidate_key",
    "scenario_id",
    "source_table",
    "source_row_id",
    "before_version",
    "after_scenario_id",
    "locator",
    "seek",
    "revision",
    "machine_id",
    "operator_id",
    "supplier_id",
    "entity_key",
    "fingerprint",
    "row_ref",
}


def assert_no_private_facts(value):
    if isinstance(value, dict):
        assert not PRIVATE_FIELDS.intersection(value)
        for k, v in value.items():
            if k == "business_code" and set(value) == {"kind", "ref", "business_code", "label"}:
                assert value["kind"] in {"machine", "operator", "supplier"} and type(v) is str and v.strip()
                continue
            assert_no_private_facts(v)
    elif isinstance(value, list):
        for v in value:
            assert_no_private_facts(v)
    elif isinstance(value, str):
        assert "PRIVATE-" not in value


class PlanReadApi:
    def __init__(self, app, path):
        self.app, self.path, self.client, self.statements = app, path, app.test_client(), []

    @contextmanager
    def db(self):
        conn = open_test_connection(self.path)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def ref(self, version=3):
        with self.db() as conn:
            return conn.execute("SELECT plan_ref FROM ScheduleHistory WHERE version = ?", (version,)).fetchone()[0]

    def get(self, suffix="", **query):
        return self.client.get(PLAN_READ_BASE + suffix, query_string=query)

    def read(self, suffix="", **query):
        resp = self.get(suffix, **query)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.headers["Cache-Control"] == "no-store"
        payload = resp.get_json()
        assert isinstance(payload["meta"]["as_of"], str) and payload["meta"]["as_of"]
        assert_no_private_facts(payload)
        return payload


def make_plan_read_api(path):
    app = make_isolated_app("plan-read-test", TESTING=True)
    bp = Blueprint("plan_read_test", __name__)
    register_plan_read_routes(bp)
    app.register_blueprint(bp)
    api = PlanReadApi(app, path)

    @app.before_request
    def _db():
        g.db = open_test_connection(path)
        g.db.execute("PRAGMA query_only = ON")
        g.db.set_trace_callback(api.statements.append)

    @app.teardown_request
    def _close(_exc):
        g.db.close()

    return api
