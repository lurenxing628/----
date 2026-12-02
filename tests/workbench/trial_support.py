"""CD-only real temporary SQLite, calendar, ledger, engine and API fixtures."""

import logging
import sqlite3
from contextlib import nullcontext
from datetime import date, datetime
from pathlib import Path

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.database import ensure_schema
from core.infrastructure.transaction import TransactionManager
from core.infrastructure.workbench_trial_schema import TRIAL_TABLES
from core.models.content import same
from core.models.schedule_config_runtime_fields import default_snapshot_values
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.batch.service import WorkbenchBatchService
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.system_journal import system_journal_directory
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial.facts import trial_source_state
from core.services.workbench.trial.service import WorkbenchTrialService
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.run_jobs_support import JobCase
from web.routes.workbench.trial import register_trial_routes
from web.routes.workbench.write_context import admit_write_context, issue_write_context
from web.runtime_host import install_wall_clock

NOW = datetime(2026, 9, 10, 12)
BASE = "/api/workbench/v1/trial"


def connect(path, factory=sqlite3.Connection):
    return open_test_connection(path, timeout=20, factory=factory)


def service(conn):
    return WorkbenchTrialService(conn, context_factory=issue_write_context,
        context_admitter=admit_write_context, clock=lambda: NOW,
        actor_provider=lambda: "trial-local-user")


def read_draft(conn, draft_ref):
    """One draft read as the draft route makes it: in one read transaction the draft header, the trial source state,
    then the projection."""
    trial = service(conn)
    with candidate_read_snapshot(conn):
        header = trial.require_draft_header(draft_ref)
        return trial.get(draft_ref, header=header, source_state=trial_source_state(conn))


def read_scenario(conn, scenario_ref):
    """One saved scenario read as the scenario route makes it: in one read transaction the scalar header, then the
    scenario projection."""
    trial = service(conn)
    with candidate_read_snapshot(conn):
        header = trial.require_scenario_scalar_header(scenario_ref)
        return trial.scenario(scenario_ref, header=header)


@pytest.fixture
def trial_case(tmp_path):
    path = tmp_path / "trial.sqlite"
    ensure_schema(str(path), logging.getLogger(__name__), schema_path=str(Path(__file__).resolve().parents[2] / "schema.sql"))
    conn = connect(path)
    # The saved plans in this fixture explicitly use the historical eight-hour shift.
    conn.execute("INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
                 ('[{"start":"08:00","end":"16:00","day_offset":0}]',))
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Original part')")
    for i in (1, 2, 3):
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", ("M" + str(i), "Lathe " + str(i)))
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T1')", ("M" + str(i),))
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES (?,?)", ("O" + str(i), "Operator " + str(i)))
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES (?,?)", ("O" + str(i), "M" + str(i)))
    for key, value in default_snapshot_values().items():
        conn.execute("INSERT OR REPLACE INTO ScheduleConfig(config_key,config_value) VALUES (?,?)", (key, str(value)))
    case = JobCase(conn)
    case.path = path
    case.batch("B1")
    case.op_id = case.operation(setup_hours=0, unit_hours=1)
    case.config(algo_mode="greedy", time_budget_seconds=60, freeze_window_enabled="no")
    case.app = Flask("trial-tests")
    install_wall_clock(case.app, datetime.now)
    case.app.config["DATABASE_PATH"] = str(path)
    case.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = system_journal_directory(str(path))
    with case.app.app_context():
        yield case
    conn.close()


def official(case, *, ids=None, start="2026-09-09T08:00:00", end="2026-09-09T11:00:00"):
    case.plan(1, ids or [case.op_id], start=start, end=end)
    return {"base": {"plan_ref": case.plan_ref(1)}}


def candidate(case):
    accepted = case.accept()
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "complete", result
    return {"base": {"candidate_ref": result["candidates"][0]["candidate_ref"]}}


def create(case, value=None, key="trial-create-00000001"):
    intent = value or official(case)
    svc = service(case.conn)
    preview = svc.preview_create(intent)
    result = svc.create(intent, preview["write_context"]["write_token"], key)
    assert result["ok"] is True
    return result["data"]


def change(case, draft, *, start="2026-09-09T13:00:00", machine="M2", operator="O2", task=0, key="trial-change-00000001"):
    value = {"task_ref": draft["tasks"][task]["task_ref"], "machine_ref": case.ref("machine", machine) if machine else None,
             "operator_ref": case.ref("operator", operator) if operator else None, "start": start}
    return service(case.conn).change(draft["draft_ref"], value, draft["write_context"]["write_token"], key)


def snapshot(conn):
    return {name: [tuple((type(value).__name__, value) for value in row) for row in conn.execute('SELECT rowid,* FROM "' + name + '" ORDER BY rowid')]
            for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")}


def assert_legacy_retained(before, after):
    for name in before:
        if name not in set(TRIAL_TABLES) | {"WorkbenchCommandReceipts", "WorkbenchSourceRevisions"}:
            assert same(before[name], after[name]), name


def api(case, factory=sqlite3.Connection):
    bp = Blueprint("trial_tests", __name__)
    register_trial_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def bind():
        g.db = connect(case.path, factory)

    @case.app.teardown_request
    def close(error):
        g.db.close()

    return case.app.test_client()


def batch_command(case, code, action, **fields):
    """经公开批次服务（batch.update / batch.delete 的同一准备与写入）改一个批次：``fields`` 是已规范化的字段。"""
    ref = case.ref("batch", code)
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=ref)
        batch_service = WorkbenchBatchService(case.conn)
        batch_service.apply_prepared(batch_service.preparation(scope).prepare(action, {"fields": fields}, ref))
