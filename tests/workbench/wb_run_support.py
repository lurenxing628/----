"""Layer-1 workbench scheduling/run/candidate/preflight/runtime test support (depends only on wb_catalog_support)."""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.database import get_connection
from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.infrastructure.schema_registry import schema_contract_issues
from core.infrastructure.schema_structure import SchemaStructure
from core.infrastructure.workbench_execution_ledger_schema import execution_ledger_contract_issues
from core.models.duration import HOUR_US
from core.models.schedule_config_runtime_snapshot import default_schedule_config_archive
from core.models.workbench_preflight import admit_preflight_input
from core.services.execution.ledger_reader import ExecutionLedgerReadScope, project_loaded_fact_map
from core.services.execution.projection import projection_resource_refs
from core.services.workbench.facts.archived_ledger_reader import ArchivedLedgerReader, ArchivedLedgerReadScope
from core.services.workbench.facts.plan_closeout import closeout_scope
from core.services.workbench.facts.production_capture import NamedTablesArchiveCapture, resolve_active_scope
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.system_journal import system_journal_directory
from core.services.workbench.plan import official_persistence
from core.services.workbench.run import worker as run_worker
from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService
from core.services.workbench.run.compute import compute_prepared_run
from core.services.workbench.run.input import prepare_business_input, select_scope
from core.services.workbench.run.jobs import WorkbenchRunService
from core.services.workbench.run.jobs_facts import materialize_closure, run_execution_projections
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_facts import ArchivedPreflightFacts, LivePreflightFacts
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import us_to_iso
from core.shared.refs import new_ref
from data.repositories import schedule_repo
from data.repositories.schedule_version_archive_repo import (
    encode_deferred_operations,
    encode_frozen_segments,
    encode_version_batches,
)
from tests._support.schema_template import clone_schema_db
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_catalog_support import (
    LedgerCase,
    all_rows,
    insert_row,
    seed_resources,
    typed_snapshot,
)
from web.bootstrap.launcher_paths import current_runtime_owner
from web.bootstrap.launcher_processes import current_process_executable
from web.bootstrap.launcher_runtime_lock import acquire_runtime_lock, release_runtime_lock
from web.bootstrap.workbench_run_runtime import install_workbench_run_runtime
from web.routes.workbench.batches import register_batch_routes
from web.routes.workbench.preflight import (
    admit_preflight_input_token,
    evaluate_preflight_input,
    issue_preflight_input_token,
    load_preflight_input,
    register_preflight_routes,
)
from web.routes.workbench.run_candidate_adoption import register_run_candidate_adoption_routes
from web.routes.workbench.run_candidates import register_run_candidate_routes
from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes
from web.runtime_host import install_wall_clock


def make_isolated_app(name, *, clock=datetime.now, **config):
    app = Flask(name)
    install_wall_clock(app, clock)
    app.config.update(config)
    return app


def mount_route_client(app, bp_name, register_fn, db_factory, *, read_only=False):
    bp = Blueprint(bp_name, __name__)
    register_fn(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind():
        g.db = db_factory()
        if read_only:
            g.db.execute("PRAGMA query_only=ON")

    @app.teardown_request
    def _close(_err):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    return app.test_client()


DEFAULT_EVALUATED_AT = datetime(2026, 9, 10, 12)
RUN_NOW = datetime(2026, 9, 10, 12)
SCHEDULING_BASE = "/api/workbench/v1/scheduling"
CANDIDATE_ADOPT_BASE = "/api/workbench/v1/scheduling/candidates/"
CANDIDATE_ADOPT_INTENT = {"reason": "Approved production plan", "declared_operator": "Declared operator"}
CANDIDATE_ADOPT_KEY = "candidate-adoption-000001"
PREFLIGHT_BASE = "/api/workbench/v1/scheduling/preflight"


def run_connection(path):
    return open_test_connection(path, timeout=15)


def candidate_connect(path):
    return open_test_connection(path)


def _seed_standard_run_db(conn, *, machine_name="Lathe", operator_name="Operator", part_name="Part"):
    conn.execute(
        "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
    conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1',?)", (machine_name,))
    conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1',?)", (operator_name,))
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1',?)", (part_name,))


class RunCase(LedgerCase):
    def batch(self, code, **patch):
        vals = dict(
            batch_id=code, part_no="P1", quantity=3, due_date="2026-09-25", ready_status="yes", priority="normal"
        )
        vals.update(patch)
        insert_row(self.conn, "Batches", vals)

    def operation(self, batch="B1", seq=1, **patch):
        vals = dict(
            op_code=f"{batch}-{seq}",
            batch_id=batch,
            seq=seq,
            op_type_id="T1",
            op_type_name="Turning",
            source="internal",
            setup_us=0,
            unit_us=HOUR_US // 4,
            machine_id="M1",
            operator_id="O1",
        )
        vals.update(patch)
        insert_row(self.conn, "BatchOperations", vals)
        op_id = self.conn.execute("SELECT id FROM BatchOperations WHERE op_code=?", (vals["op_code"],)).fetchone()[0]
        if vals["source"] == "external":
            self.conn.execute(
                """INSERT INTO BatchExternalContexts(
                    operation_id, part_no, sequence, template_operation_id, template_status, group_id,
                    start_sequence, end_sequence, merge_mode, total_us, supplier_id, group_ref,
                    template_operation_ref, origin, captured_at)
                   SELECT o.id, b.part_no, o.seq, t.id, t.status, t.ext_group_id, g.start_seq, g.end_seq,
                    g.merge_mode, g.total_us, g.supplier_id, r.ref, tr.ref, 'template_copy', CURRENT_TIMESTAMP
                   FROM BatchOperations o JOIN Batches b ON b.batch_id = o.batch_id
                   LEFT JOIN PartOperations t ON t.part_no = b.part_no AND t.seq = o.seq
                   LEFT JOIN ExternalGroups g ON g.group_id = t.ext_group_id
                   LEFT JOIN WorkbenchEntityRefs tr ON tr.kind = 'template_operation' AND tr.entity_key = CAST(t.id AS TEXT) AND tr.active = 1
                   LEFT JOIN WorkbenchEntityRefs r ON r.kind = 'template_external_group' AND r.entity_key = g.group_id AND r.active = 1
                   WHERE o.id = ?""",
                (op_id,),
            )
        return op_id

    def settings(self, *batch_ids, **patch):
        res = dict(
            batch_refs=[self.ref("batch", c) for c in (batch_ids or ("B1",))],
            start_date="2026-09-09",
            end_date="2026-09-25",
            ready_check=True,
            missing_resource_policy="auto_assign",
            completed_policy="preserve_actuals",
        )
        res.update(patch)
        return res

    def projections(self, *batch_ids, start_date="2026-09-09", **patch):
        selected = batch_ids or tuple(r[0] for r in self.conn.execute("SELECT batch_id FROM Batches ORDER BY batch_id"))
        run_input = admit_preflight_input(self.settings(*selected, start_date=start_date, **patch))
        with LivePreflightFacts.open(self.conn) as facts:
            scope = facts.bind_scope(resolve_active_scope(self.conn, batch_refs=run_input.settings["batch_refs"]))
            closeout = closeout_scope(
                facts.capture.table("BatchOperations"),
                set(selected),
                facts.active_chassis_scope(scope.official_head["version"] or 0).batch_ids,
            )
            loaded = materialize_closure(facts, closeout)
        return run_execution_projections(run_input.dates.start, project_loaded_fact_map(loaded), facts=facts)


def run_job_service(conn, enabled=True, *, clock=lambda: RUN_NOW, input_consumed=None):
    return WorkbenchRunService(
        conn,
        integration_enabled=enabled,
        input_loader=load_preflight_input,
        input_resolver=evaluate_preflight_input,
        input_admitter=admit_preflight_input_token,
        clock=clock,
        input_consumed=input_consumed,
    )


class JobCase(RunCase):
    def preflight(self, settings=None, *, evaluated_at=RUN_NOW):
        prepared = PreflightService(self.conn).evaluate_input(
            settings or self.settings(), material_day=evaluated_at.date().isoformat(), evaluated_at=evaluated_at
        )
        return issue_preflight_input_token(prepared)

    def intent(self, settings=None):
        ref = self.preflight(settings)
        prev = run_job_service(self.conn).preview(admit_preflight_input_token(ref), now=RUN_NOW)
        assert prev["capabilities"]["scheduling.run"] is True
        return ref

    def prepare_bundle(self, key="run-request-00000001", settings=None, *, run_ref=None, clock=lambda: RUN_NOW):
        ref = self.intent(settings)
        return run_job_service(self.conn, clock=clock).prepare_bundle(
            ref, run_ref=run_ref or new_ref(), request_key=key
        )

    def accept(self, key="run-request-00000001", settings=None, *, runtime=None, clock=lambda: RUN_NOW):
        ref = self.intent(settings)
        if runtime is not None:
            return run_job_service(self.conn, clock=clock).accept(ref, key, runtime=runtime)
        bundle = run_job_service(self.conn, clock=clock).prepare_bundle(ref, run_ref=new_ref(), request_key=key)
        return {"ok": True, "result": "accepted", "run_ref": bundle.run_ref, "bundle": bundle}


@pytest.fixture(name="run_case")
def run_case(schema_conn):
    _seed_standard_run_db(schema_conn)
    case = RunCase(schema_conn)
    case.batch("B1")
    case.op_id = case.operation()
    schema_conn.commit()
    yield case


def _make_disk_job_case(
    path, *, app_name, machine_name="Lathe", operator_name="Operator", part_name="Part", verify_schema=False
):
    clone_schema_db(path)
    conn = run_connection(path)
    if verify_schema:
        assert conn.execute("SELECT version FROM SchemaVersion WHERE id=1").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert schema_contract_issues(SchemaStructure(conn)) == []
    _seed_standard_run_db(conn, machine_name=machine_name, operator_name=operator_name, part_name=part_name)
    case: Any = JobCase(conn)
    case.path = path
    case.batch("B1")
    case.op_id = case.operation()
    conn.commit()
    case.app = make_isolated_app(app_name, WORKBENCH_SYSTEM_JOURNAL_DIR=system_journal_directory(str(path)))
    case.app.extensions["aps.ensure_request_db"] = lambda: g.db
    return case, conn


@pytest.fixture(name="job_case")
def job_case(tmp_path):
    case, conn = _make_disk_job_case(tmp_path / "run-jobs.sqlite", app_name=__name__)
    with case.app.app_context():
        yield case
    conn.close()


@pytest.fixture(name="candidate_case")
def candidate_case(tmp_path):
    case, conn = _make_disk_job_case(
        tmp_path / "bl-candidates.sqlite",
        app_name="bl-candidate-tests",
        machine_name="Original lathe",
        operator_name="Original operator",
        part_name="Original part",
        verify_schema=True,
    )
    with case.app.app_context():
        yield case
    conn.close()


def prepare_run_input(conn, settings, projections, *, evaluated_at=DEFAULT_EVALUATED_AT, **kwargs):
    run_input = admit_preflight_input(settings)
    with LivePreflightFacts.open(conn) as facts:
        scope = facts.bind_scope(resolve_active_scope(conn, batch_refs=run_input.settings["batch_refs"]))
        facts.materialize_preflight()
        selection = select_scope(facts, run_input.settings["batch_refs"])
        facts.active_chassis_scope(scope.official_head["version"] or 0)
        facts.materialize_ledger_facts(
            operation_refs=projections.by_ref,
            resource_refs={ref for row in projections.by_ref.values() for ref in projection_resource_refs(row)},
        )
    facts.bind_execution(projections)
    return prepare_business_input(
        run_input,
        projections,
        facts=facts,
        selection=selection,
        evaluated_at=evaluated_at,
        baseline_version=scope.official_head["version"],
        **kwargs,
    )


def selected_candidate(result):
    key = result.selection["selected_candidate_key"]
    return next(c for c in result.candidates if c.key == key)


def compute_run(conn, settings, projections, *, evaluated_at=DEFAULT_EVALUATED_AT):
    business = prepare_run_input(conn, settings, projections, evaluated_at=evaluated_at)
    facts = business.facts
    assert isinstance(facts, LivePreflightFacts)
    busy_refs = [ref for ref, row in projections.by_ref.items() if row.execution_state != "unreported"]
    targets = facts.read_at_stamp(
        lambda: facts.capture.prepare_scoped_archive(
            business.settings["batch_refs"],
            baseline_version=business.baseline_version or None,
            busy_operations={
                ref: row["batch_id"] for ref, row in facts.ledger.reader.operation_rows(facts.ledger, busy_refs).items()
            },
        )
    )
    archived_capture = NamedTablesArchiveCapture(
        facts.capture.scoped_named_tables(targets),
        revisions=dict(facts.capture.revisions),
        schedule_config=default_schedule_config_archive(),
    )
    archived_facts = ArchivedPreflightFacts(
        ledger=ArchivedLedgerReadScope(reader=ArchivedLedgerReader(archived_capture)),
        capture=archived_capture,
    )
    archived_facts.bind_execution(projections)
    return compute_prepared_run(
        replace(business, facts=archived_facts),
        run_ref="compute-support-run",
        solve_host=SHARED_SOLVE_HOST,
    )


def unchanged(case, action):
    before, changes = all_rows(case.conn), case.conn.total_changes
    try:
        return action()
    finally:
        assert all_rows(case.conn) == before and case.conn.total_changes == changes


def compute(case, settings=None, *, key="run-request-00000001", clock=datetime.now):
    bundle = case.prepare_bundle(key=key, settings=settings)
    res = WorkbenchRunWorker(str(case.path), clock=clock, solve_host=SHARED_SOLVE_HOST).execute_bundle(bundle)
    return res.run_ref, [row["candidate_ref"] for row in res.public_head["candidates"]]


def compute_two_objectives(case, *extra_codes):
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.conn.execute("UPDATE Batches SET quantity=1,due_date='2026-09-09' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=10800000000 WHERE id=?", (case.op_id,))
    for code, kind, due in (("B2", "T2", "2026-09-09"), ("B3", "T1", "2026-09-10"), ("B4", "T2", "2026-09-10")):
        case.batch(code, quantity=1, due_date=due)
        case.operation(code, unit_us=3 * HOUR_US, op_type_id=kind, op_type_name=kind)
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2", "B3", "B4", *extra_codes, search_depth_tier="fast"))
    assert len(refs) == 2
    return run_ref, refs


def candidate_api(case):
    return mount_route_client(
        case.app, "bl_candidates", register_run_candidate_routes, lambda: candidate_connect(case.path), read_only=True
    )


def _default_adopt_clock(conn):
    def _read():
        row = conn.execute("SELECT accepted_at FROM WorkbenchRunJobs ORDER BY rowid DESC LIMIT 1").fetchone()
        return datetime.fromisoformat(row[0]) if row is not None and row[0] else datetime.now()

    return _read


def candidate_adopt_service(conn, enabled=True, *, clock=None):
    return WorkbenchRunCandidateAdoptionService(
        conn,
        integration_enabled=enabled,
        clock=_default_adopt_clock(conn) if clock is None else clock,
    )


def candidate(case, settings=None):
    return compute(case, settings)[1][0]


def candidate_adopt_preview(case, ref, *, clock=None):
    data = candidate_adopt_service(case.conn, clock=clock).preview(ref)
    assert data["validation"]["can_adopt"] is True, data
    return data


def assert_retained(before, after):
    append_only = {
        "Schedule",
        "ScheduleHistory",
        "ScheduleVersionBatches",
        "ScheduleDeferredOperations",
        "ScheduleFrozenSegments",
        "ScheduleVersionRelations",
        "ScheduleCriticalChain",
        "OperationLogs",
        "WorkbenchPlanSourceRefs",
    }
    assert set(before) == set(after)
    for name, rows in before.items():
        if name in append_only:
            curr = {r[0]: r for r in after[name]}
            assert all(curr.get(r[0]) == r for r in rows), name
        elif name not in {"sqlite_sequence", "WorkbenchSourceRevisions"}:
            assert after[name] == rows, name


def candidate_adopt_api(case, enabled=True, connection_factory=candidate_connect):
    case.app.config["WORKBENCH_CANDIDATE_ADOPTION_ENABLED"] = enabled
    return mount_route_client(
        case.app, "workbench", register_run_candidate_adoption_routes, lambda: connection_factory(case.path)
    )


def read_view(load, conn, *args, **kwargs):
    with candidate_read_snapshot(conn):
        loaded = load(conn, *args, **kwargs)
    return loaded.project(), loaded


# ---- Run runtime ----
def hold_sqlite_lock(conn, kind):
    if kind == "write":
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute("BEGIN")
        conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()


def wait_runtime_idle(runtime, timeout):
    deadline = time.monotonic() + timeout
    while True:
        with runtime._condition:
            idle = runtime._phase == "idle" and runtime._slot is None
        if idle:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


@pytest.fixture(name="owned_case")
def owned_case(job_case, tmp_path):
    case = job_case
    case.app.config["DATABASE_PATH"] = str(case.path)
    case.runtime_dir = str(tmp_path / "launcher")
    case.lock_payload = acquire_runtime_lock(
        case.runtime_dir, owner=current_runtime_owner(), exe_path=current_process_executable(), db_path=str(case.path)
    )
    try:
        yield case
    finally:
        rt = case.app.extensions.get("workbench_run_runtime")
        if rt is not None:
            assert rt.shutdown(timeout=30), rt.status
        release_runtime_lock(case.runtime_dir, expected_payload=case.lock_payload)


def install_runtime(case):
    rt = install_workbench_run_runtime(case.app, runtime_lock=case.lock_payload)
    assert rt.ready, rt.status
    return rt


@pytest.fixture(name="runtime_api")
def runtime_api(owned_case):
    case = owned_case
    bp = Blueprint("bn_run_runtime", __name__)
    register_preflight_routes(bp)
    register_scheduling_job_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def _bind():
        g.db = get_connection(str(case.path))

    @case.app.teardown_request
    def _close(_err):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    return case.app.test_client(), case, install_runtime(case)


def runtime_intent(client, case, key="runtime-request-00000001"):
    resp = client.post(SCHEDULING_BASE + "/preflight", json=case.settings())
    assert resp.status_code == 200, resp.get_json()
    ref = resp.get_json()["data"]["input_ref"]
    prev = client.post(SCHEDULING_BASE + "/runs/preview", json={"input_ref": ref})
    assert prev.status_code == 200, prev.get_json()
    assert prev.get_json()["data"]["capabilities"]["scheduling.run"] is True
    return {
        "input_ref": ref,
        "request_key": key,
    }


@contextmanager
def paused_compute(monkeypatch):
    entered, release, calls = threading.Event(), threading.Event(), []
    original = run_worker.compute_prepared_run

    def _compute(*args, **kwargs):
        calls.append(threading.get_ident())
        entered.set()
        assert release.wait(timeout=20), "test did not release compute"
        return original(*args, **kwargs)

    monkeypatch.setattr(run_worker, "compute_prepared_run", _compute)
    try:
        yield entered, release, calls
    finally:
        release.set()


# ---- Preflight ----
def preflight_seed(conn, count=1):
    seed_resources(conn, relations=True)
    conn.execute("UPDATE Machines SET status='active'")
    for i in range(count):
        code = f"PF-{i:04d}"
        insert_row(conn, "Batches", dict(batch_id=code, part_no="P1", quantity=3, ready_status="yes"))
        insert_row(
            conn,
            "BatchOperations",
            dict(
                op_code=code + "-1",
                batch_id=code,
                seq=1,
                op_type_id="OT1",
                op_type_name="精加工",
                source="internal",
                setup_us=0,
                unit_us=0,
                machine_id="M1",
                operator_id="O1",
            ),
        )
    conn.commit()


def preflight_create_app(conn):
    app = make_isolated_app(__name__, TESTING=True, SECRET_KEY="preflight-test-only")
    bp = Blueprint("workbench", __name__)
    register_preflight_routes(bp)
    register_batch_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind():
        g.db = conn

    return app


@pytest.fixture(name="pf")
def pf(schema_conn):
    assert execution_ledger_contract_issues(SchemaStructure(schema_conn)) == []
    preflight_seed(schema_conn)
    client = preflight_create_app(schema_conn).test_client()
    client.conn = schema_conn
    return client


def preflight_ref_for(conn, code="PF-0000"):
    return conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='batch' AND entity_key=? AND active=1", (code,)
    ).fetchone()[0]


def preflight_payload(client, **patch):
    return {
        "batch_refs": [preflight_ref_for(client.conn)],
        "start_date": "2026-09-09",
        "end_date": "2026-09-09",
        "ready_check": True,
        "missing_resource_policy": "auto_assign",
        "completed_policy": "preserve_actuals",
        **patch,
    }


def deny_writes(action, _one, _two, _db, _trigger):
    return (
        sqlite3.SQLITE_DENY
        if action
        in (
            sqlite3.SQLITE_INSERT,
            sqlite3.SQLITE_UPDATE,
            sqlite3.SQLITE_DELETE,
            sqlite3.SQLITE_CREATE_TABLE,
            sqlite3.SQLITE_ALTER_TABLE,
            sqlite3.SQLITE_DROP_TABLE,
        )
        else sqlite3.SQLITE_OK
    )


@contextmanager
def read_only_snapshot(conn):
    before = all_rows(conn)
    schema = [tuple(r) for r in conn.execute("SELECT * FROM sqlite_master ORDER BY name")]
    changes = conn.total_changes
    qo = conn.execute("PRAGMA query_only").fetchone()[0]
    conn.execute("PRAGMA query_only=ON")
    try:
        conn.execute("SELECT schema_version FROM pragma_schema_version").fetchall()
        conn.execute("SELECT name FROM pragma_table_info('Schedule')").fetchall()
        conn.set_authorizer(deny_writes)
        yield
    finally:
        conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        conn.execute("PRAGMA query_only=" + str(qo))
    assert (
        all_rows(conn) == before
        and [tuple(r) for r in conn.execute("SELECT * FROM sqlite_master ORDER BY name")] == schema
        and conn.total_changes == changes
    )


def preflight_checked(client, **patch):
    with read_only_snapshot(client.conn):
        resp = client.post(PREFLIGHT_BASE, json=preflight_payload(client, **patch))
    assert resp.status_code == 200, resp.get_json()
    assert resp.headers["Cache-Control"] == "no-store"
    return resp.get_json()["data"]


def candidate_adopt_snapshot(conn):
    return typed_snapshot(conn, with_rowid=True)


# ---- Ledger plan binds & terminal TX observers ----
class LedgerPlanBinds:
    def __init__(self) -> None:
        self.binds: List[Dict[str, Any]] = []
        self.live_facts: List[LivePreflightFacts] = []

    def live_snapshots(self) -> List[List[Optional[Tuple[str, int]]]]:
        return [
            [
                None if i["plan"] is None else (i["plan"]["plan_ref"], i["plan"]["version"])
                for i in self.binds
                if i["scope"] is f.ledger
            ]
            for f in self.live_facts
        ]


@contextmanager
def ledger_plan_binds(monkeypatch) -> Iterator[LedgerPlanBinds]:
    recorded = LedgerPlanBinds()
    orig_bind, orig_open = ExecutionLedgerReadScope.bind_current_plan, LivePreflightFacts.open.__func__

    def _bind(scope, plan):
        recorded.binds.append({"scope": scope, "plan": plan})
        return orig_bind(scope, plan)

    @contextmanager
    def _open(cls, conn, **kwargs):
        with orig_open(cls, conn, **kwargs) as facts:
            recorded.live_facts.append(facts)
            yield facts

    with monkeypatch.context() as patch:
        patch.setattr(ExecutionLedgerReadScope, "bind_current_plan", _bind)
        patch.setattr(LivePreflightFacts, "open", classmethod(_open))
        yield recorded


_JSON_CODES = {
    json.dumps.__code__: "json.dumps",
    json.loads.__code__: "json.loads",
    json.JSONEncoder.encode.__code__: "JSONEncoder.encode",
    json.JSONEncoder.iterencode.__code__: "JSONEncoder.iterencode",
    json.JSONDecoder.decode.__code__: "JSONDecoder.decode",
    json.JSONDecoder.raw_decode.__code__: "JSONDecoder.raw_decode",
}


@dataclass
class WriteTransaction:
    statements: List[str] = field(default_factory=list)
    json_calls: List[str] = field(default_factory=list)
    calls: List[str] = field(default_factory=list)
    end: str = ""

    def runs(self, prefix: str, *words: str) -> bool:
        return any(sql.lstrip().startswith(prefix) and all(w in sql for w in words) for sql in self.statements)


@dataclass
class TransactionJsonLog:
    events: List[Tuple[str, str]] = field(default_factory=list)

    def write_transactions(self) -> List[WriteTransaction]:
        txs, cur = [], None
        for kind, val in self.events:
            if kind == "sql" and val == "BEGIN IMMEDIATE":
                assert cur is None, "nested BEGIN IMMEDIATE"
                cur = WriteTransaction()
            elif cur is not None and kind == "sql" and val in ("COMMIT", "ROLLBACK"):
                cur.end = val
                txs.append(cur)
                cur = None
            elif cur is not None:
                (cur.statements if kind == "sql" else cur.json_calls if kind == "json" else cur.calls).append(val)
        assert cur is None, "a write transaction never ended"
        return txs

    def json_calls_outside_write_transactions(self) -> List[str]:
        calls, inside = [], False
        for kind, val in self.events:
            if kind == "sql" and val == "BEGIN IMMEDIATE":
                inside = True
            elif kind == "sql" and val in ("COMMIT", "ROLLBACK"):
                inside = False
            elif kind == "json" and not inside:
                calls.append(val)
        return calls

    def calls(self, name: str) -> int:
        return sum(1 for kind, val in self.events if kind == "call" and val == name)


@contextmanager
def observe_transactions(conn, *, counted: Tuple[Callable, ...] = ()) -> Iterator[TransactionJsonLog]:
    log = TransactionJsonLog()
    events = log.events
    codes: Dict[object, Tuple[str, str]] = {code: ("json", name) for code, name in _JSON_CODES.items()}
    codes.update({fn.__code__: ("call", fn.__name__) for fn in counted})

    def _profile(frame, event, _arg):
        if event == "call":
            hit = codes.get(frame.f_code)
            if hit is not None:
                events.append(hit)

    prev = sys.getprofile()
    conn.set_trace_callback(lambda sql: events.append(("sql", sql)))
    sys.setprofile(_profile)
    try:
        yield log
    finally:
        sys.setprofile(prev)
        conn.set_trace_callback(None)


@contextmanager
def observe_worker_transactions(
    monkeypatch, *, counted: Tuple[Callable, ...] = ()
) -> Iterator[Tuple[TransactionJsonLog, List[str]]]:
    log = TransactionJsonLog()
    events = log.events
    opened: List[str] = []
    codes: Dict[object, Tuple[str, str]] = {code: ("json", name) for code, name in _JSON_CODES.items()}
    codes.update({fn.__code__: ("call", fn.__name__) for fn in counted})

    def _profile(frame, event, _arg):
        if event == "call":
            hit = codes.get(frame.f_code)
            if hit is not None:
                events.append(hit)

    orig_get_connection = run_worker.get_connection

    def _tracing_connect(path, *args, **kwargs):
        opened.append(str(path))
        conn = orig_get_connection(path, *args, **kwargs)
        conn.set_trace_callback(lambda sql: events.append(("sql", sql)))
        return conn

    prev = sys.getprofile()
    monkeypatch.setattr(run_worker, "get_connection", _tracing_connect)
    sys.setprofile(_profile)
    try:
        yield log, opened
    finally:
        sys.setprofile(prev)


@contextmanager
def observe_adoption_encodings(conn, monkeypatch) -> Iterator[TransactionJsonLog]:
    real = official_persistence.canonical_json
    counted = (
        schedule_repo.stored_instants,
        schedule_repo.encode_schedule_rows,
        encode_version_batches,
        encode_deferred_operations,
        encode_frozen_segments,
    )
    with observe_transactions(conn, counted=counted) as log, monkeypatch.context() as patch:

        def _enc(value):
            log.events.append(("call", "plan_json"))
            return real(value)

        patch.setattr(official_persistence, "canonical_json", _enc)
        yield log


def assert_adoption_write_pre_encoded(conn, log: TransactionJsonLog, adopted: Mapping, request_key: str) -> None:
    (write,) = [tx for tx in log.write_transactions() if tx.runs("INSERT INTO Schedule (")]
    assert write.end == "COMMIT" and write.runs("INSERT INTO ScheduleHistory")
    version = adopted["data"]["official_plan"]["version"]
    rows = conn.execute(
        "SELECT start_time, end_time, start_us, end_us, is_point_event FROM Schedule WHERE version=?", (version,)
    ).fetchall()
    assert rows and log.calls("stored_instants") == len(rows) and log.calls("plan_json") >= 4 and write.calls == []
    assert all(
        (r["start_time"], r["end_time"], r["is_point_event"])
        == (us_to_iso(r["start_us"]), us_to_iso(r["end_us"]), int(r["start_us"] == r["end_us"]))
        for r in rows
    )
    head = conn.execute(
        "SELECT request_key, receipt_ref, committed_at_utc, adopted_at, schedule_time "
        "FROM ScheduleHistory WHERE version=?",
        (version,),
    ).fetchone()
    assert head["request_key"] == request_key
    assert head["receipt_ref"] == adopted["receipt_ref"]
    assert head["committed_at_utc"].endswith("Z")


class StepClock:
    def __init__(self, start: datetime) -> None:
        self.start, self.readings = start, 0

    def __call__(self) -> datetime:
        self.readings += 1
        return self.start + timedelta(milliseconds=self.readings)


def terminal_stamps(conn, run_ref: str) -> Tuple[str, str]:
    fin, rec = conn.execute(
        "SELECT j.finished_at, r.recorded_at FROM WorkbenchRunJobs j "
        "JOIN WorkbenchRunReceipts r ON r.run_ref=j.run_ref WHERE j.run_ref=?",
        (run_ref,),
    ).fetchone()
    return fin, rec


def assert_terminal_writes_hold_no_json(log: TransactionJsonLog, *, ends: int) -> List[WriteTransaction]:
    assert log.json_calls_outside_write_transactions(), "no JSON call observed outside the write transactions"
    txs = log.write_transactions()
    terminal = [tx for tx in txs if tx.runs("INSERT INTO WorkbenchRunReceipts")]
    assert len(terminal) == ends, [tx.statements for tx in txs]
    for tx in terminal:
        assert (
            tx.end == "COMMIT"
            and tx.runs("INSERT INTO WorkbenchRunJobs")
            and tx.runs("INSERT INTO WorkbenchRunDecisionReadModels")
        )
    assert [tx.json_calls for tx in txs] == [[] for _ in txs]
    return terminal
