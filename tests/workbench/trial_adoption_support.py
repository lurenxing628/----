"""CQ-owned temporary SQLite helpers; real trial, scheduler, ledger and commands."""

import json
import sqlite3
from collections import Counter
from datetime import datetime

from flask import Blueprint, g

from core.services.workbench.trial.adoption import WorkbenchTrialAdoptionService
from core.services.workbench.trial.service import WorkbenchTrialService
from tests.workbench.field_workspace_support import BASE as FIELD_BASE
from tests.workbench.field_workspace_support import FieldAPI, success
from tests.workbench.trial_support import changed as changed_draft
from tests.workbench.trial_support import connect, create, draft_view, read_scenario, scenario_view
from tests.workbench.trial_support import service as trial_service
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from web import public_token_registry
from web.routes.workbench.trial_adoption import register_trial_adoption_routes
from web.routes.workbench.write_context import admit_write_context, issue_write_context
from web.runtime_host import install_wall_clock

INTENT = {"reason": "Saved scenario approved", "declared_operator": "Declared planner"}
KEY = "trial-adoption-request-0001"
BASE = "/api/workbench/v1/trial/scenarios/"


def service(conn, enabled=True, *, clock=datetime.now):
    return WorkbenchTrialAdoptionService(conn, integration_enabled=enabled,
        context_factory=issue_write_context, context_admitter=admit_write_context,
        clock=clock)


def sync_clocks(case, monkeypatch, now_box):
    clock = lambda: now_box[0]  # noqa: E731
    install_wall_clock(case.app, clock)
    monkeypatch.setattr(public_token_registry.time, "time", lambda: now_box[0].timestamp())
    field_api = FieldAPI(case)
    install_wall_clock(field_api.app, clock)
    return clock, field_api


def field_create(field_api: FieldAPI, task_ref: str, values: dict):
    task = next(row for row in field_api.read()["data"]["tasks"] if row["task_ref"] == task_ref)
    return field_api.create(values, task)


def field_void(field_api: FieldAPI, task_ref: str, report_ref: str, reason: str):
    task = next(row for row in field_api.read()["data"]["tasks"] if row["task_ref"] == task_ref)
    rec = next(row for row in field_api.detail(task)["execution"]["reports"] if row["report_ref"] == report_ref)
    payload = {"original_revision_ref": rec["revision_ref"], "reason": reason, "declared_operator": "班长"}
    prev = success(field_api.client.post(f"{FIELD_BASE}/reports/{report_ref}/void-preview", json={"input": payload}))["data"]
    assert prev["can_confirm"] is True, prev
    return success(field_api.client.post(f"{FIELD_BASE}/reports/{report_ref}/void", json=field_api.body(prev["write_context"], payload)))


def clocked_trial_service(conn, *, clock):
    return WorkbenchTrialService(
        conn,
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=clock,
        actor_provider=lambda: "trial-local-user",
    )


def create_draft_with_clock(conn, payload, *, clock, key: str):
    """Create a draft with the trial service on ``clock`` and read it with the same service."""
    svc = clocked_trial_service(conn, clock=clock)
    prev = svc.preview_create(payload)
    return draft_view(svc, svc.create(payload, prev["write_context"]["write_token"], key)["data"]["draft_ref"])


def save_scenario_with_clock(conn, draft, *, clock, name: str, key: str):
    """Save the draft view ``draft`` with the trial service on ``clock`` and read the scenario with the same service."""
    svc = clocked_trial_service(conn, clock=clock)
    saved = svc.save(draft["draft_ref"], {"name": name}, draft["write_context"]["write_token"], key)["data"]
    return scenario_view(svc, saved["scenario_ref"])


def reopen_scenario_with_clock(conn, scenario_ref: str, *, clock):
    return scenario_view(clocked_trial_service(conn, clock=clock), scenario_ref)


def op_ref(conn, op_id: int) -> str:
    return conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?",
        (str(op_id),),
    ).fetchone()[0]


def task_of(data, batch_id: str, seq: int):
    return next(item for item in data["tasks"] if item["batch_id"] == batch_id and item["sequence"] == seq)


def set_shift(conn, start: str, end: str) -> None:
    conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        (json.dumps([{"start": start, "end": end, "day_offset": 0}]),),
    )
    conn.commit()


def saved_scenario(case, value=None, *, changed=True, suffix="0001"):
    """A saved scenario's view: a draft created (and, when ``changed``, moved once), saved and read back."""
    draft = create(case, value, key="cq-trial-create-" + suffix)
    if changed:
        draft = changed_draft(case, draft, key="cq-trial-change-" + suffix)
    saved = trial_service(case.conn).save(draft["draft_ref"], {"name": "Saved trial " + suffix},
        draft["write_context"]["write_token"], "cq-trial-save-" + suffix)["data"]
    return read_scenario(case.conn, saved["scenario_ref"])


def preview(case, saved):
    result = service(case.conn).preview(saved["scenario_ref"])
    assert result["validation"]["can_adopt"] is True, result
    return result["write_context"]["write_token"]


def api(case, enabled=True, factory=sqlite3.Connection):
    case.app.config["WORKBENCH_CANDIDATE_ADOPTION_ENABLED"] = enabled
    bp = Blueprint("cq_trial_adoption", __name__)
    register_trial_adoption_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def bind():
        g.db = connect(case.path, factory)

    @case.app.teardown_request
    def close(error):
        g.db.close()

    return case.app.test_client()


def _appended_source_rows(before, after, table):
    previous = {row[0]: row for row in before[table]}
    current = {row[0]: row for row in after[table]}
    assert len(previous) == len(before[table]) and len(current) == len(after[table]), table
    assert all(current.get(key) == row for key, row in previous.items()), table
    assert len({row[1] for row in after[table]}) == len(after[table]), table
    return [row for key, row in current.items() if key not in previous]


def assert_dashboard_task_appends(before, after):
    # v29+ creates exactly two source mappings per new Schedule task, not handling history.
    tasks = _appended_source_rows(before, after, "Schedule")
    items = _appended_source_rows(before, after, "WorkbenchDashboardItems")
    expected = Counter(
        (("str", category), ("NoneType", None), row[3], ("NoneType", None))
        for row in tasks
        for category in ("actual", "downtime")
    )
    actual = Counter(tuple(row[2:]) for row in items)
    assert actual == expected, "WorkbenchDashboardItems must map exactly the newly appended task refs"
    for row in items:
        kind, value = row[1]
        assert kind == "str" and isinstance(value, str) and len(value) == 48, "dashboard item ref"
        assert set(value) <= set("0123456789abcdef"), "dashboard item ref"


def external_operation(case):
    """An external heat treatment by supplier ``S1`` after the case's turning, on its own two-day cycle."""
    from datetime import date

    from core.infrastructure.transaction import TransactionManager
    from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.scope import BatchFactScope
    from tests.workbench.identity_metadata_support import insert_row

    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    insert_row(case.conn, "ExternalGroups", dict(group_id="EG", part_no="P1", start_seq=2, end_seq=2,
               merge_mode="separate", total_days=None, supplier_id="S1"))
    insert_row(case.conn, "PartOperations", dict(part_no="P1", seq=2, op_type_id="EXT", op_type_name="Heat treatment",
               source="external", supplier_id="S1", ext_group_id="EG", ext_days=2, setup_hours=None, unit_hours=None,
               status="active"))
    tpl_id = case.conn.execute("SELECT id FROM PartOperations WHERE part_no='P1' AND seq=2").fetchone()[0]
    with TransactionManager(case.conn).transaction():
        writer = TemplateLineageWriter(case.conn)
        facts = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat())).load()
        rows = [row for row in facts["PartOperations"] if row["id"] == tpl_id]
        groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == "P1"}
        prepared_tpl = writer.prepare_templates(rows, facts=facts, groups=groups)
        writer.copy_prepared_templates([TemplateCopyTarget("B1", prepared_tpl)])
    op_id = case.conn.execute("SELECT id FROM BatchOperations WHERE batch_id='B1' AND seq=2").fetchone()[0]
    case.conn.commit()
    return op_id


def full_plan(case):
    from tests.workbench.execution_ledger_support import publish_official_plan

    second = case.operation(seq=2)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": second, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T11:45:00"},
        ],
    )
    case.conn.commit()
    return {"base": {"plan_ref": case.plan_ref(1)}}, second
