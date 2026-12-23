"""Layer-1 workbench scheduling/run/candidate/preflight/runtime test support (depends only on wb_catalog_support)."""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
from collections import Counter
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.database import get_connection
from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.infrastructure.schema_registry import schema_contract_issues
from core.infrastructure.schema_structure import SchemaStructure
from core.infrastructure.workbench_execution_ledger_schema import execution_ledger_contract_issues
from core.models.duration import HOUR_US
from core.models.enums import RUN_UNFINISHED_STATE_VALUES, enum_predicate
from core.models.workbench_preflight import admit_preflight_input
from core.services.execution.ledger_reader import ExecutionLedgerReadScope, project_loaded_fact_map
from core.services.execution.projection import projection_resource_refs
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.facts.archived_capture import ArchivedFactsCapture
from core.services.workbench.facts.plan_closeout import closeout_scope
from core.services.workbench.facts.production_capture import (
    ProductionFactsCapture,
    official_baseline,
    resolve_active_scope,
)
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.run_input_rows import admit_run_dispositions
from core.services.workbench.facts.system_journal import system_journal_directory
from core.services.workbench.history_entries import writer as history_writer
from core.services.workbench.run import worker as run_worker
from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService
from core.services.workbench.run.compute import compute_candidate_run
from core.services.workbench.run.input import prepare_business_input, select_scope
from core.services.workbench.run.jobs import WorkbenchRunService
from core.services.workbench.run.jobs_facts import materialize_closure, run_execution_projections
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_facts import LivePreflightFacts
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import us_to_iso
from data.repositories import schedule_repo
from tests._support.runtime_config_defaults import default_snapshot_values
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_catalog_support import (
    LedgerCase,
    all_rows,
    current_database,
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
from web.routes.workbench.write_context import admit_write_context, issue_write_context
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
FIRST_READ = {"bind_snapshot": lambda scope, state: state, "require_scope": lambda *_a, **_kw: None}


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
    for k, v in default_snapshot_values().items():
        conn.execute("INSERT OR REPLACE INTO ScheduleConfig(config_key,config_value) VALUES (?,?)", (k, str(v)))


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
                facts.active_chassis_scope(scope.latest_version or 0).batch_ids,
            )
            loaded = materialize_closure(facts, closeout)
        return run_execution_projections(run_input.dates.start, project_loaded_fact_map(loaded), facts=facts)

    def config(self, **values):
        for k, v in values.items():
            self.conn.execute("UPDATE ScheduleConfig SET config_value=? WHERE config_key=?", (str(v), k))
        self.conn.commit()


def run_job_service(conn, enabled=True, *, clock=lambda: RUN_NOW):
    return WorkbenchRunService(
        conn,
        integration_enabled=enabled,
        input_loader=load_preflight_input,
        input_resolver=evaluate_preflight_input,
        input_admitter=admit_preflight_input_token,
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=clock,
    )


class JobCase(RunCase):
    def preflight(self, settings=None, ttl=900, *, evaluated_at=RUN_NOW):
        prepared = PreflightService(self.conn).evaluate_input(
            settings or self.settings(), material_day=date.today().isoformat(), evaluated_at=evaluated_at
        )
        return issue_preflight_input_token(prepared, ttl_seconds=ttl)[0]

    def intent(self, settings=None):
        ref = self.preflight(settings)
        prev = run_job_service(self.conn).preview(admit_preflight_input_token(ref), now=RUN_NOW)
        assert prev["write_context"]["capabilities"]["scheduling.run"] is True
        return ref, prev["write_context"]["write_token"]

    def accept(self, key="run-request-00000001", settings=None):
        ref, token = self.intent(settings)
        return run_job_service(self.conn).accept(ref, token, key)


@pytest.fixture(name="run_case")
def run_case(schema_conn):
    _seed_standard_run_db(schema_conn)
    case = RunCase(schema_conn)
    case.batch("B1")
    case.op_id = case.operation()
    case.config(algo_mode="greedy", search_depth_tier="deep", freeze_window_enabled="no")
    yield case


def _make_disk_job_case(
    path, *, app_name, machine_name="Lathe", operator_name="Operator", part_name="Part", verify_schema=False
):
    conn = current_database(path) if verify_schema else open_test_connection(path, timeout=15)
    if not verify_schema:
        conn.close()
        conn = current_database(path)
        conn.close()
        conn = run_connection(path)
    if verify_schema:
        assert conn.execute("SELECT version FROM SchemaVersion WHERE id=1").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert schema_contract_issues(SchemaStructure(conn)) == []
    _seed_standard_run_db(conn, machine_name=machine_name, operator_name=operator_name, part_name=part_name)
    case: Any = JobCase(conn)
    case.path = path
    case.batch("B1")
    case.op_id = case.operation()
    case.config(algo_mode="greedy", search_depth_tier="deep", freeze_window_enabled="no")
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
        facts.active_chassis_scope(scope.latest_version or 0)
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
        baseline_version=scope.latest_version,
        **kwargs,
    )


def admitted_dispositions(conn, settings, projections, *, evaluated_at=DEFAULT_EVALUATED_AT):
    return prepare_run_input(conn, settings, projections, evaluated_at=evaluated_at).dispositions


def compute_admitted(conn, settings, projections, dispositions, *, evaluated_at=DEFAULT_EVALUATED_AT):
    admitted = admit_run_dispositions(dispositions)
    run_input = admit_preflight_input(settings)
    with candidate_read_snapshot(conn):
        capture = ProductionFactsCapture(conn)
        capture.bind_scope(resolve_active_scope(conn, batch_refs=run_input.settings["batch_refs"]))
        baseline_version = official_baseline(capture)["version"]
        busy_refs = [ref for ref, row in projections.by_ref.items() if row.execution_state != "unreported"]
        with ExecutionLedgerService(conn).read_snapshot() as ledger:
            busy_ops = {ref: row["batch_id"] for ref, row in ledger.reader.operation_rows(ledger, busy_refs).items()}
        archive = capture.scoped_archive(
            capture.prepare_scoped_archive(
                run_input.settings["batch_refs"], baseline_version=baseline_version, busy_operations=busy_ops
            )
        )
    return compute_candidate_run(
        run_input,
        projections,
        capture=ArchivedFactsCapture(archive),
        dispositions=admitted,
        evaluated_at=evaluated_at,
        run_ref="compute-support-run",
        solve_host=SHARED_SOLVE_HOST,
    )


def selected_candidate(result):
    key = result.selection["selected_candidate_key"]
    return next(c for c in result.candidates if c.key == key)


def compute_run(conn, settings, projections, *, evaluated_at=DEFAULT_EVALUATED_AT):
    return compute_admitted(
        conn,
        settings,
        projections,
        admitted_dispositions(conn, settings, projections, evaluated_at=evaluated_at),
        evaluated_at=evaluated_at,
    )


def unchanged(case, action):
    before, changes = all_rows(case.conn), case.conn.total_changes
    try:
        return action()
    finally:
        assert all_rows(case.conn) == before and case.conn.total_changes == changes


def compute(case, settings=None, *, key="run-request-00000001"):
    accepted = case.accept(key=key, settings=settings)
    res = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    return res["run_ref"], [row["candidate_ref"] for row in res["candidates"]]


def compute_two_objectives(case, *extra_codes):
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.conn.execute("UPDATE Batches SET quantity=1,due_date='2026-09-09' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=10800000000 WHERE id=?", (case.op_id,))
    for code, kind, due in (("B2", "T2", "2026-09-09"), ("B3", "T1", "2026-09-10"), ("B4", "T2", "2026-09-10")):
        case.batch(code, quantity=1, due_date=due)
        case.operation(code, unit_us=3 * HOUR_US, op_type_id=kind, op_type_name=kind)
    case.config(algo_mode="improve", search_depth_tier="fast")
    run_ref, refs = compute(case, case.settings("B1", "B2", "B3", "B4", *extra_codes))
    assert len(refs) == 2
    return run_ref, refs


def candidate_api(case):
    return mount_route_client(
        case.app, "bl_candidates", register_run_candidate_routes, lambda: candidate_connect(case.path), read_only=True
    )


def stored_candidate_artifact(conn, ref):
    raw = conn.execute("SELECT artifact_json FROM WorkbenchRunCandidates WHERE candidate_ref=?", (ref,)).fetchone()[0]
    tasks = [
        {k: row[k] for k in ("op_id", "source", "machine_id", "operator_id", "start_us", "end_us", "retention_reason")}
        for row in conn.execute(
            "SELECT op_id,source,machine_id,operator_id,start_us,end_us,retention_reason FROM WorkbenchRunCandidateTasks WHERE candidate_ref=? ORDER BY ordinal",
            (ref,),
        )
    ]
    return {"artifact": json.loads(raw), "tasks": tasks}


def _default_adopt_clock(conn):
    def _read():
        row = conn.execute("SELECT accepted_at FROM WorkbenchRunJobs ORDER BY rowid DESC LIMIT 1").fetchone()
        return datetime.fromisoformat(row[0]) if row is not None and row[0] else datetime.now()

    return _read


def candidate_adopt_service(conn, enabled=True, *, clock=None):
    return WorkbenchRunCandidateAdoptionService(
        conn,
        integration_enabled=enabled,
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=_default_adopt_clock(conn) if clock is None else clock,
    )


def candidate(case, settings=None):
    return compute(case, settings)[1][0]


def candidate_adopt_preview(case, ref, *, clock=None):
    data = candidate_adopt_service(case.conn, clock=clock).preview(ref)
    assert data["validation"]["can_adopt"] is True, data
    return data["write_context"]["write_token"]


def _appended_source_rows(before, after, table):
    prev = {r[0]: r for r in before[table]}
    curr = {r[0]: r for r in after[table]}
    assert len(prev) == len(before[table]) and len(curr) == len(after[table]), table
    assert all(curr.get(k) == r for k, r in prev.items()), table
    assert len({r[1] for r in after[table]}) == len(after[table]), table
    return [r for k, r in curr.items() if k not in prev]


def assert_dashboard_task_appends(before, after):
    tasks = _appended_source_rows(before, after, "Schedule")
    items = _appended_source_rows(before, after, "WorkbenchDashboardItems")
    expected = Counter(
        (("str", cat), ("NoneType", None), r[3], ("NoneType", None)) for r in tasks for cat in ("actual", "downtime")
    )
    assert Counter(tuple(r[2:]) for r in items) == expected
    for r in items:
        k, v = r[1]
        assert k == "str" and isinstance(v, str) and len(v) == 48 and set(v) <= set("0123456789abcdef")


def assert_retained(before, after):
    append_only = {
        "Schedule",
        "ScheduleHistory",
        "ScheduleVersionBatches",
        "ScheduleDeferredOperations",
        "ScheduleFrozenSegments",
        "ScheduleVersionRelations",
        "ScheduleCriticalChain",
        "ScheduleVersionSeq",
        "OperationLogs",
        "WorkbenchCommandReceipts",
        "WorkbenchHistoryEntries",
        "WorkbenchPlanSourceRefs",
    }
    assert set(before) == set(after)
    for name, rows in before.items():
        if name == "WorkbenchDashboardItems":
            assert_dashboard_task_appends(before, after)
        elif name in append_only:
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
    sql = "SELECT 1 FROM WorkbenchRunJobs WHERE " + enum_predicate("state", RUN_UNFINISHED_STATE_VALUES) + " LIMIT 1"
    while True:
        with runtime._condition:
            wake_pending = runtime._wake_pending
        if not wake_pending:
            with closing(get_connection(runtime.db_path)) as conn:
                if conn.execute(sql).fetchone() is None:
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
    return {
        "input_ref": ref,
        "write_token": prev.get_json()["data"]["write_context"]["write_token"],
        "request_key": key,
    }


@contextmanager
def paused_compute(monkeypatch):
    entered, release, calls = threading.Event(), threading.Event(), []
    original = run_worker.compute_candidate_run

    def _compute(*args, **kwargs):
        calls.append(threading.get_ident())
        entered.set()
        assert release.wait(timeout=20), "test did not release compute"
        return original(*args, **kwargs)

    monkeypatch.setattr(run_worker, "compute_candidate_run", _compute)
    try:
        yield entered, release, calls
    finally:
        release.set()


# ---- Preflight ----
def preflight_seed(conn, count=1):
    seed_resources(conn, relations=True)
    conn.execute("UPDATE Machines SET status='active'")
    conn.execute("UPDATE Suppliers SET status='active'")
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
_ADOPTION_TIME_KEYS = {"accepted_at", "started_at", "finished_at", "adopted_at", "committed_at_utc", "schedule_time"}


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
def observe_adoption_encodings(conn, monkeypatch) -> Iterator[TransactionJsonLog]:
    real = history_writer.canonical_json
    with observe_transactions(conn, counted=(schedule_repo.stored_instants,)) as log, monkeypatch.context() as patch:

        def _enc(value):
            log.events.append(("call", "times_json" if value.keys() == _ADOPTION_TIME_KEYS else "entry_json"))
            return real(value)

        patch.setattr(history_writer, "canonical_json", _enc)
        yield log


def assert_adoption_write_pre_encoded(conn, log: TransactionJsonLog, adopted: Mapping, request_key: str) -> None:
    (write,) = [tx for tx in log.write_transactions() if tx.runs("INSERT INTO Schedule (")]
    assert write.end == "COMMIT" and write.runs("INSERT INTO WorkbenchHistoryEntries")
    version = adopted["data"]["official_plan"]["version"]
    rows = conn.execute(
        "SELECT start_time, end_time, start_us, end_us, is_point_event FROM Schedule WHERE version=?", (version,)
    ).fetchall()
    assert (
        rows
        and log.calls("stored_instants") == len(rows)
        and log.calls("entry_json") == 1
        and write.calls == ["times_json"]
    )
    assert all(
        (r["start_time"], r["end_time"], r["is_point_event"])
        == (us_to_iso(r["start_us"]), us_to_iso(r["end_us"]), int(r["start_us"] == r["end_us"]))
        for r in rows
    )
    head = conn.execute("SELECT adopted_at, schedule_time FROM ScheduleHistory WHERE version=?", (version,)).fetchone()
    (committed_at_utc,) = conn.execute(
        "SELECT committed_at_utc FROM WorkbenchCommandReceipts WHERE request_key=?", (request_key,)
    ).fetchone()
    (times_json,) = conn.execute(
        "SELECT times_json FROM WorkbenchHistoryEntries WHERE request_key=?", (request_key,)
    ).fetchone()
    assert json.loads(times_json) == {
        "accepted_at": None,
        "started_at": None,
        "finished_at": None,
        "adopted_at": head["adopted_at"],
        "committed_at_utc": committed_at_utc,
        "schedule_time": head["schedule_time"],
    }


class StepClock:
    def __init__(self, start: datetime) -> None:
        self.start, self.readings = start, 0

    def __call__(self) -> datetime:
        self.readings += 1
        return self.start + timedelta(milliseconds=self.readings)


def terminal_stamps(conn, run_ref: str) -> Tuple[str, str, str]:
    fin, rec, tj = conn.execute(
        "SELECT j.finished_at, r.recorded_at, h.times_json FROM WorkbenchRunJobs j "
        "JOIN WorkbenchRunReceipts r ON r.run_ref=j.run_ref JOIN WorkbenchHistoryEntries h ON h.entry_ref='run:' || j.run_ref WHERE j.run_ref=?",
        (run_ref,),
    ).fetchone()
    return fin, rec, json.loads(tj)["finished_at"]


def assert_terminal_writes_hold_no_json(log: TransactionJsonLog, *, ends: int) -> List[WriteTransaction]:
    assert log.json_calls_outside_write_transactions(), "no JSON call observed outside the write transactions"
    txs = log.write_transactions()
    terminal = [tx for tx in txs if tx.runs("INSERT INTO WorkbenchRunReceipts")]
    assert len(terminal) == ends, [tx.statements for tx in txs]
    for tx in terminal:
        assert (
            tx.end == "COMMIT"
            and tx.runs("UPDATE WorkbenchRunJobs SET state=", "finished_at=")
            and tx.runs("UPDATE WorkbenchHistoryEntries")
        )
    assert [tx.json_calls for tx in txs] == [[] for _ in txs]
    return terminal
