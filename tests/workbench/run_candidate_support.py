"""BL-only fresh current-schema temporary databases and real engine fixtures."""

import json
import logging
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.database import ensure_schema
from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.infrastructure.schema_registry import schema_contract_issues
from core.infrastructure.schema_structure import SchemaStructure
from core.models.schedule_config_runtime_fields import default_snapshot_values
from core.services.workbench.facts.system_journal import system_journal_directory
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.run_jobs_support import JobCase
from web.routes.workbench.run_candidates import register_run_candidate_routes
from web.runtime_host import install_wall_clock

BASE = "/api/workbench/v1/scheduling"
PRIVATE = {"version", "op_id", "candidate_key", "raw", "facts_json", "revisions_json", "conditions_archive_json",
           "artifact_json", "payload_json", "machine_id", "operator_id", "supplier_id", "plan_ref", "task_ref",
           "source_key", "entity_key", "history"}


def connect(path):
    return open_test_connection(path)


@pytest.fixture(name="candidate_case")
def candidate_case(tmp_path):
    path = tmp_path / "bl-candidates.sqlite"
    ensure_schema(str(path), logging.getLogger(__name__), schema_path=str(Path(__file__).resolve().parents[2] / "schema.sql"))
    conn = connect(path)
    assert conn.execute("SELECT version FROM SchemaVersion WHERE id=1").fetchone()[0] == CURRENT_SCHEMA_VERSION
    assert schema_contract_issues(SchemaStructure(conn)) == []
    # Historical retained plans in this fixture were made for an explicit 08:00-16:00 shift.
    conn.execute("INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
                 ('[{"start":"08:00","end":"16:00","day_offset":0}]',))
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
    conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Original lathe')")
    conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Original operator')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Original part')")
    for key, value in default_snapshot_values().items():
        conn.execute("INSERT OR REPLACE INTO ScheduleConfig(config_key,config_value) VALUES (?,?)", (key, str(value)))
    case: Any = JobCase(conn)
    case.path = path
    case.batch("B1")
    case.op_id = case.operation()
    case.config(algo_mode="greedy", time_budget_seconds=60, freeze_window_enabled="no")
    case.app = Flask("bl-candidate-tests")
    install_wall_clock(case.app, datetime.now)
    case.app.extensions["aps.ensure_request_db"] = lambda: g.db
    case.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = system_journal_directory(str(path))
    with case.app.app_context():
        yield case
    conn.close()


def compute(case, settings=None):
    accepted = case.accept(settings=settings)
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    return result["run_ref"], [row["candidate_ref"] for row in result["candidates"]]


_OBJECTIVE_LABELS = {"min_overdue": "交期优先", "min_tardiness": "拖期更轻", "min_changeover": "切换更少"}


def install_representatives(monkeypatch, count):
    """Publish the real search winner as ``count`` per-objective representatives.

    The unified generator publishes one representative per distinct winning
    archive entry; tiny fixtures converge on one entry. This keeps the real
    search, validation, persistence and read models, and only splits the
    objective winners so a run carries several current-shape representatives.
    Tests then give the representatives different saved arrangements.
    """
    from core.services.workbench.run import compute as compute_module

    real = compute_module.run_candidate_comparison

    def representatives(**kwargs):
        outcome = real(**kwargs)
        (plan,) = outcome.candidates
        targets = list(outcome.target_objectives)
        groups = [targets[:len(targets) - count + 1]] + [[target] for target in targets[len(targets) - count + 1:]]
        plans = [replace(plan, sequence=index, candidate_key="business_" + str(index + 1), representative_objectives=group,
                         label=" · ".join(_OBJECTIVE_LABELS[target] for target in group))
                 for index, group in enumerate(groups)]
        winners = {target: plans[index].candidate_key for index, group in enumerate(groups) for target in group}
        selection = replace(outcome.selection, selected_candidate_key=plans[0].candidate_key, selected_plan=plans[0],
                            objective_winners=winners)
        return replace(outcome, candidates=plans, selection=selection)

    monkeypatch.setattr(compute_module, "run_candidate_comparison", representatives)


def compute_two_objectives(case):
    """Real unified search with two business representatives in the current saved shape.

    One machine runs two operation types in an eight-hour shift. Keeping the two
    09-09 batches on time costs two type changes; grouping the types saves one
    change but finishes B2 late. ``min_overdue``/``min_tardiness`` and
    ``min_changeover`` therefore select different archive entries.
    """
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.conn.execute("UPDATE Batches SET quantity=1,due_date='2026-09-09' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_hours=3 WHERE id=?", (case.op_id,))
    for code, kind, due in (("B2", "T2", "2026-09-09"), ("B3", "T1", "2026-09-10"), ("B4", "T2", "2026-09-10")):
        case.batch(code, quantity=1, due_date=due)
        case.operation(code, unit_hours=3, op_type_id=kind, op_type_name=kind)
    case.config(algo_mode="improve", time_budget_seconds=1)
    run_ref, refs = compute(case, case.settings("B1", "B2", "B3", "B4"))
    assert len(refs) == 2
    return run_ref, refs


def api(case):
    bp = Blueprint("bl_candidates", __name__)
    register_run_candidate_routes(bp)
    case.app.register_blueprint(bp)
    statements = []

    @case.app.before_request
    def bind():
        g.db = connect(case.path)
        g.db.execute("PRAGMA query_only=ON")
        g.db.set_trace_callback(statements.append)

    @case.app.teardown_request
    def close(error):
        g.db.close()

    return case.app.test_client(), statements


def read(client, path, **query):
    response = client.get(BASE + path, query_string=query)
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.headers["Cache-Control"] == "no-store"
    data = response.get_json()
    public(data)
    return data


def public(value, path=()):
    if type(value) is dict:
        private = PRIVATE - {"task_ref"} if path[-2:] == ("gantt_graph", "nodes") else PRIVATE
        if path[-2:] == ("generation", "baseline"):
            private = private - {"version"}
        assert not private.intersection(value)
        for key, child in value.items():
            public(child, path + (key,))
    elif type(value) is list:
        for child in value:
            public(child, path)


def state(conn):
    return tuple(conn.iterdump())


@contextmanager
def retained(conn):
    before, changes = state(conn), conn.total_changes
    try:
        yield
    finally:
        assert state(conn) == before
        assert conn.total_changes == changes


def stored_candidate_artifact(conn, ref):
    """A candidate's saved artifact beside its saved task rows, which alone hold the arrangement (D3-7)."""
    raw = conn.execute("SELECT artifact_json FROM WorkbenchRunCandidates WHERE candidate_ref=?", (ref,)).fetchone()[0]
    tasks = [
        {
            "op_id": row["op_id"],
            "source": row["source"],
            "machine_id": row["machine_id"],
            "operator_id": row["operator_id"],
            "start_us": row["start_us"],
            "end_us": row["end_us"],
            "retention_reason": row["retention_reason"],
        }
        for row in conn.execute(
            "SELECT op_id,source,machine_id,operator_id,start_us,end_us,retention_reason "
            "FROM WorkbenchRunCandidateTasks WHERE candidate_ref=? ORDER BY ordinal",
            (ref,),
        )
    ]
    return {"artifact": json.loads(raw), "tasks": tasks}
