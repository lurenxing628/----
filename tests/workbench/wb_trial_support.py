"""Layer-2 workbench trial, trial-adoption, piece-chain, and decision-history test support (depth <= 2)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from datetime import date, datetime

import pytest
from flask import Blueprint, g

from core.infrastructure.transaction import TransactionManager
from core.models.duration import DAY_US, HOUR_US
from core.models.workbench_process_commands import normalize_process_input
from core.services.process.workflow_settlement import settle_part_workflows
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.command_prefetch import run_with_stamp_retry
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.system_journal import system_journal_directory
from core.services.workbench.facts.trial_scenario_archive import load_verified_scenario_for_store
from core.services.workbench.process.mutations import WorkbenchProcessMutationService
from core.services.workbench.process.queries import WorkbenchProcessQueryService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial.adoption import WorkbenchTrialAdoptionService, WorkbenchTrialSaveAndAdoptService
from core.services.workbench.trial.facts import trial_source_state
from core.services.workbench.trial.scenario_view import scenario_view as project_scenario
from core.services.workbench.trial.service import WorkbenchTrialService
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from tests._support.runtime_config_defaults import default_snapshot_values
from tests._support.schema_template import clone_schema_db
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_catalog_support import (
    NOW,
    insert_row,
    record_template_births,
    typed_snapshot,
)
from tests.workbench.wb_run_support import (
    CANDIDATE_ADOPT_INTENT,
    JobCase,
    assert_retained,
    candidate_adopt_preview,
    candidate_adopt_service,
    candidate_connect,
    compute,
    mount_route_client,
    stored_candidate_artifact,
)
from tests.workbench.wb_web_api_support import (
    make_isolated_app,
    process_hours_input,
    process_op_ref,
    process_ref_for,
)
from web.routes.workbench.batches import register_batch_routes
from web.routes.workbench.decision_history import register_decision_history_routes
from web.routes.workbench.trial_adoption import register_trial_adoption_routes
from web.routes.workbench.write_context import admit_write_context, issue_write_context

TRIAL_ADOPT_INTENT = {"reason": "Saved scenario approved", "declared_operator": "Declared planner"}
TRIAL_ADOPT_KEY = "trial-adoption-request-0001"
HISTORY_BASE = "/api/workbench/v1/scheduling/decision-history"


def trial_connect(path, factory=sqlite3.Connection):
    return open_test_connection(path, timeout=20, factory=factory)


def trial_service(conn):
    return WorkbenchTrialService(
        conn,
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=lambda: NOW,
        actor_provider=lambda: "trial-local-user",
    )


def draft_view(trial, draft_ref):
    def _read():
        with candidate_read_snapshot(trial.conn):
            header = trial.require_draft_header(draft_ref)
            loaded = trial.load_draft(draft_ref, header=header, source_state=trial_source_state(trial.conn))
        return trial.draft(loaded)

    return run_with_stamp_retry(_read)


def scenario_view(trial, scenario_ref):
    def _read():
        with candidate_read_snapshot(trial.conn):
            loaded = trial.load_scenario(header=trial.require_scenario_scalar_header(scenario_ref))
        return project_scenario(loaded)

    return run_with_stamp_retry(_read)


def written_scenario(trial, outcome):
    assert outcome["ok"] is True, outcome
    return scenario_view(trial, outcome["data"]["scenario_ref"])


def read_draft(conn, draft_ref):
    return draft_view(trial_service(conn), draft_ref)


def read_scenario(conn, scenario_ref):
    return scenario_view(trial_service(conn), scenario_ref)


def load_verified_scenario(conn, scenario_ref):
    return load_verified_scenario_for_store(CandidateStore(conn), scenario_ref)


@contextmanager
def _open_trial_case(directory):
    path = directory / "trial.sqlite"
    clone_schema_db(path)
    conn = trial_connect(path)
    conn.execute(
        "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Original part')")
    for i in (1, 2, 3):
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", ("M" + str(i), "Lathe " + str(i)))
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T1')", ("M" + str(i),))
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES (?,?)", ("O" + str(i), "Operator " + str(i)))
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES (?,?)", ("O" + str(i), "M" + str(i)))
    for k, v in default_snapshot_values().items():
        conn.execute("INSERT OR REPLACE INTO ScheduleConfig(config_key,config_value) VALUES (?,?)", (k, str(v)))
    case = JobCase(conn)
    case.path = path
    case.batch("B1")
    case.op_id = case.operation(setup_us=0, unit_us=HOUR_US)
    case.config(algo_mode="greedy", search_depth_tier="deep", freeze_window_enabled="no")
    case.app = make_isolated_app(
        "trial-tests", DATABASE_PATH=str(path), WORKBENCH_SYSTEM_JOURNAL_DIR=system_journal_directory(str(path))
    )
    try:
        with case.app.app_context():
            yield case
    finally:
        conn.close()


@pytest.fixture
def trial_case(tmp_path):
    with _open_trial_case(tmp_path) as case:
        yield case


def official(case, *, ids=None, start="2026-09-09T08:00:00", end="2026-09-09T11:00:00"):
    case.plan(1, ids or [case.op_id], start=start, end=end)
    return {"base": {"plan_ref": case.plan_ref(1)}}


def trial_candidate(case):
    accepted = case.accept()
    res = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert res["state"] == "complete", res
    return {"base": {"candidate_ref": res["candidates"][0]["candidate_ref"]}}


def trial_create(case, value=None, key="trial-create-00000001", *, scenario_ref=None):
    intent = {"base": {"scenario_ref": scenario_ref}} if scenario_ref is not None else (value or official(case))
    svc = trial_service(case.conn)
    prev = svc.preview_create(intent)
    res = svc.create(intent, prev["write_context"]["write_token"], key)
    assert res["ok"] is True
    return draft_view(svc, res["data"]["draft_ref"])


def trial_change(
    case, draft, *, start="2026-09-09T13:00:00", machine="M2", operator="O2", task=0, key="trial-change-00000001"
):
    val = {
        "task_ref": draft["tasks"][task]["task_ref"],
        "machine_ref": case.ref("machine", machine) if machine else None,
        "operator_ref": case.ref("operator", operator) if operator else None,
        "start": start,
        "cascade_downstream": False,
    }
    return trial_service(case.conn).change(draft["draft_ref"], val, draft["write_context"]["write_token"], key)


def trial_changed(case, draft, **kwargs):
    out = trial_change(case, draft, **kwargs)
    assert out["ok"] is True, out
    return read_draft(case.conn, draft["draft_ref"])


def trial_snapshot(conn):
    return typed_snapshot(conn, with_rowid=True)


def sync_operations(case, batch_id, key):
    app = make_isolated_app(
        "trial-batch-sync", WORKBENCH_SYSTEM_JOURNAL_DIR=case.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"]
    )
    bp = Blueprint("workbench", __name__)
    register_batch_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind():
        g.db = case.conn

    client = app.test_client()
    path = "/api/workbench/v1/entities/batch/" + case.ref("batch", batch_id)
    snap_ref = client.get(path).get_json()["meta"]["snapshot_ref"]
    prev = client.post(path + "/sync-preview", json={"input": {}, "snapshot_ref": snap_ref})
    assert prev.status_code == 200, prev.get_json()
    data = prev.get_json()["data"]
    ok = client.post(
        path + "/sync-confirm",
        json={
            "request_key": key,
            "write_token": data["write_context"]["write_token"],
            "input": {"preview_ref": data["preview_ref"]},
        },
    )
    assert ok.status_code == 200 and ok.get_json()["result"] == "committed", ok.get_json()
    return [
        r[0] for r in case.conn.execute("SELECT id FROM BatchOperations WHERE batch_id=? ORDER BY seq", (batch_id,))
    ]


def settle_part_template(conn, part_no="P1"):
    with TransactionManager(conn).transaction(begin_immediate=True):
        conn.execute("UPDATE Parts SET route_parsed='yes' WHERE part_no=?", (part_no,))
        settle_part_workflows(conn, [part_no], now=NOW)


def revise_template_hours(conn, key, operations, groups=(), part_no="P1"):
    changed_ops = {process_op_ref(conn, seq, part_no): fields for seq, fields in dict(operations).items()}
    days = {process_ref_for(conn, "template_external_group", gid): total for gid, total in dict(groups).items()}
    cur = process_hours_input(conn, part_no)
    payload = {
        "operations": [{**r, **changed_ops.get(r["ref"], {})} for r in cur["operations"]],
        "groups": [{**r, "total_days": days.get(r["ref"], r["total_days"])} for r in cur["groups"]],
    }
    ident = WorkbenchIdentityRepository(conn).active_map("part", [part_no])[part_no]
    mut = WorkbenchProcessMutationService(conn)
    norm = normalize_process_input("hours_confirm", payload)
    reader = WorkbenchProcessQueryService(conn, part_ref=ident.ref)

    def _guard(_t):
        with reader.read_snapshot() as scope:
            return mut.prepare_checked("hours_confirm", norm, scope.resolve(ident.ref), scope)

    out = WorkbenchCommandService(conn).execute(
        request_key=key,
        action="process.hours_confirm",
        context_ref=ident.ref,
        normalized_input=norm,
        admit_ticket=lambda: None,
        guard=_guard,
        mutate=lambda prep: mut.apply_prepared(prep, now=NOW),
    )
    assert out["result"] == "committed", out


# ---- Trial adoption ----
def trial_adoption_service(conn, enabled=True, *, clock=datetime.now):
    return WorkbenchTrialAdoptionService(
        conn,
        integration_enabled=enabled,
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=clock,
    )


def save_and_adopt_service(conn, *, clock=datetime.now):
    return WorkbenchTrialSaveAndAdoptService(
        conn,
        integration_enabled=True,
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=clock,
    )


def saved_scenario(case, value=None, *, changed=True, suffix="0001"):
    draft = trial_create(case, value, key="cq-trial-create-" + suffix)
    if changed:
        draft = trial_changed(case, draft, key="cq-trial-change-" + suffix)
    saved = trial_service(case.conn).save(
        draft["draft_ref"],
        {"name": "Saved trial " + suffix},
        draft["write_context"]["write_token"],
        "cq-trial-save-" + suffix,
    )["data"]
    return read_scenario(case.conn, saved["scenario_ref"])


def trial_adoption_preview(case, saved):
    res = trial_adoption_service(case.conn).preview(saved["scenario_ref"])
    assert res["validation"]["can_adopt"] is True, res
    return res["write_context"]["write_token"]


def trial_adoption_api(case, enabled=True, factory=sqlite3.Connection):
    case.app.config["WORKBENCH_CANDIDATE_ADOPTION_ENABLED"] = enabled
    return mount_route_client(
        case.app, "cq_trial_adoption", register_trial_adoption_routes, lambda: trial_connect(case.path, factory)
    )


def external_operation(case):
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    insert_row(
        case.conn,
        "ExternalGroups",
        dict(
            group_id="EG", part_no="P1", start_seq=2, end_seq=2, merge_mode="separate", total_us=None, supplier_id="S1"
        ),
    )
    insert_row(
        case.conn,
        "PartOperations",
        dict(
            part_no="P1",
            seq=2,
            op_type_id="EXT",
            op_type_name="Heat treatment",
            source="external",
            supplier_id="S1",
            ext_group_id="EG",
            ext_us=2 * DAY_US,
            setup_us=None,
            unit_us=None,
            status="active",
        ),
    )
    tpl_id = case.conn.execute("SELECT id FROM PartOperations WHERE part_no='P1' AND seq=2").fetchone()[0]
    with TransactionManager(case.conn).transaction():
        writer = TemplateLineageWriter(case.conn)
        facts = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat())).load()
        rows = [r for r in facts["PartOperations"] if r["id"] == tpl_id]
        groups = {r["group_id"]: r for r in facts["ExternalGroups"] if r["part_no"] == "P1"}
        writer.copy_prepared_templates(
            [TemplateCopyTarget("B1", writer.prepare_templates(rows, facts=facts, groups=groups))]
        )
    op_id = case.conn.execute("SELECT id FROM BatchOperations WHERE batch_id='B1' AND seq=2").fetchone()[0]
    case.conn.commit()
    return op_id


# ---- Piece chain ----
def piece_candidate(case):
    unit = HOUR_US // 4
    case.conn.execute("UPDATE Batches SET quantity=3 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET seq=10,unit_us=? WHERE id=?", (unit, case.op_id))
    ids = {(None, 10): case.op_id}
    for i, piece in enumerate(("item-A", "item-B", "item-C"), 1):
        for seq in (20, 30):
            ids[piece, seq] = case.operation(
                seq=seq,
                piece_id=piece,
                op_code=piece + "-" + str(seq),
                unit_us=unit,
                machine_id="M" + str(i),
                operator_id="O" + str(i),
            )
    ids[None, 40] = case.operation(seq=40, unit_us=unit)
    case.conn.commit()
    run_ref, refs = compute(case)
    row = case.conn.execute("SELECT * FROM WorkbenchRunJobs WHERE run_ref=?", (run_ref,)).fetchone()
    assert row["state"] == "complete", dict(row)
    return ids, run_ref, refs


def artifact(case, ref):
    return stored_candidate_artifact(case.conn, ref)


def adopt_candidate(case, ref, key="ef-candidate-adopt-0001"):
    svc = candidate_adopt_service(case.conn)
    prev = svc.preview(ref)
    assert prev["validation"]["can_adopt"], prev
    before = trial_snapshot(case.conn)
    res = svc.adopt(ref, prev["write_context"]["write_token"], key, CANDIDATE_ADOPT_INTENT)
    assert res["ok"], res
    assert_retained(before, trial_snapshot(case.conn))
    return res


def saved_trial(case, base, *, op_id=None):
    draft = trial_create(case, {"base": base}, key="ef-piece-trial-create-0001")
    assert draft["validation"]["constraints_status"] == "valid", draft["validation"]
    op_ref = (
        None
        if op_id is None
        else case.conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_id),)
        ).fetchone()[0]
    )
    idx = (
        len(draft["tasks"]) - 1
        if op_id is None
        else next(i for i, r in enumerate(draft["tasks"]) if r["operation_ref"] == op_ref)
    )
    moved = trial_changed(case, draft, task=idx, start="2026-09-09T13:00:00", key="ef-piece-trial-change-0001")
    assert moved["validation"]["constraints_status"] == "valid", moved["validation"]
    saved = trial_service(case.conn).save(
        moved["draft_ref"],
        {"name": "EF exact split work"},
        moved["write_context"]["write_token"],
        "ef-piece-trial-save-0001",
    )
    return draft, moved, written_scenario(trial_service(case.conn), saved)


def adopt_trial(case, saved, key="ef-piece-trial-adopt-0001"):
    svc = trial_adoption_service(case.conn)
    prev = svc.preview(saved["scenario_ref"])
    assert prev["validation"]["can_adopt"], prev
    before = trial_snapshot(case.conn)
    res = svc.adopt(saved["scenario_ref"], prev["write_context"]["write_token"], key, CANDIDATE_ADOPT_INTENT)
    assert res["ok"], res
    assert_retained(before, trial_snapshot(case.conn))
    return res


# ---- Decision history ----
def exported_history_references(headers, rows):
    cols = {label: i for i, label in enumerate(headers)}
    groups = {}
    for row in rows:
        kind = row[cols["记录类型"]]
        if kind == "指标值":
            continue
        assert kind in ("范围成员", "指标覆盖成员")
        metric = row[cols["指标标识"]] or None
        assert (metric is None) == (kind == "范围成员")
        groups.setdefault((row[cols["历史记录编号"]], metric, row[cols["成员项"]]), []).append(row)
    result = {}
    for key, members in groups.items():
        cnt = members[0][cols["成员数量"]]
        member_name = members[0][cols["成员名称"]]
        member_kind = members[0][cols["成员类别"]]
        assert member_name and member_kind
        is_null = cnt in (None, "")
        if is_null:
            assert len(members) == 1
            result[key] = None
        else:
            expected_count = int(cnt)
            assert expected_count >= 0 and len(members) == max(1, expected_count)
            result[key] = []
        for pos, row in enumerate(members, 1):
            ref, order = row[cols["成员编号"]], row[cols["成员顺序"]]
            assert row[cols["成员数量"]] == cnt
            assert row[cols["成员名称"]] == member_name and row[cols["成员类别"]] == member_kind
            if is_null or int(cnt) == 0:
                assert ref in (None, "") and order in (None, "")
            else:
                assert int(order) == pos and ref not in (None, "")
                result[key].append(ref[1:] if isinstance(ref, str) and ref.startswith("'") else ref)
    return result


def _adopt_selected(case, run_ref, request_key):
    receipt = json.loads(
        case.conn.execute("SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (run_ref,)).fetchone()[0]
    )
    cand_ref = receipt["selection"]["selected_candidate_ref"]
    adopted = candidate_adopt_service(case.conn).adopt(
        cand_ref, candidate_adopt_preview(case, cand_ref), request_key, CANDIDATE_ADOPT_INTENT
    )
    return cand_ref, adopted


@contextmanager
def four_source_case(directory):
    with _open_trial_case(directory) as case:
        run_ref, cands = compute(case)
        cand_ref, adopted = _adopt_selected(case, run_ref, "history-candidate-adopt-0001")
        official_plan = adopted["data"]["official_plan"]
        orig_periods = case.conn.execute(
            "SELECT periods_json FROM WorkbenchCalendarDefaults WHERE singleton=1"
        ).fetchone()[0]
        case.conn.execute(
            "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
            ('[{"start":"08:00","end":"12:00","day_offset":0}]',),
        )
        case.conn.commit()
        saved = saved_scenario(case, {"base": {"candidate_ref": cand_ref}}, changed=False, suffix="history-0001")
        trial = trial_adoption_service(case.conn).adopt(
            saved["scenario_ref"], trial_adoption_preview(case, saved), "history-trial-adopt-0001", TRIAL_ADOPT_INTENT
        )
        case.conn.execute("UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1", (orig_periods,))
        case.conn.commit()
        second_run_ref, _ = compute(case, key="history-second-run-00000001")
        second_ref, second = _adopt_selected(case, second_run_ref, "history-candidate-adopt-0002")
        case.history_refs = {
            "run_ref": run_ref,
            "candidate_ref": cand_ref,
            "candidate_refs": cands,
            "candidate_receipt_ref": adopted["receipt_ref"],
            "candidate_plan_ref": official_plan["plan_ref"],
            "candidate_version": official_plan["version"],
            "scenario_ref": saved["scenario_ref"],
            "draft_ref": saved["draft_ref"],
            "trial_receipt_ref": trial["receipt_ref"],
            "trial_plan_ref": trial["data"]["official_plan"]["plan_ref"],
            "trial_version": trial["data"]["official_plan"]["version"],
            "second_run_ref": second_run_ref,
            "second_candidate_ref": second_ref,
            "second_candidate_receipt_ref": second["receipt_ref"],
            "second_candidate_plan_ref": second["data"]["official_plan"]["plan_ref"],
            "second_candidate_version": second["data"]["official_plan"]["version"],
        }
        yield case


def copy_case(source, directory):
    path = directory / "history.sqlite"
    conn = candidate_connect(path)
    source.conn.backup(conn)
    case = JobCase(conn)
    case.path, case.op_id, case.history_refs = path, source.op_id, deepcopy(source.history_refs)
    case.app = make_isolated_app("decision-history-tests")
    return case


def history_api(case):
    return mount_route_client(
        case.app,
        "p7_decision_history",
        register_decision_history_routes,
        lambda: candidate_connect(case.path),
        read_only=True,
    )


def history_read(client, **query):
    if isinstance(query.get("metric_keys"), list):
        query["metric_keys"] = ",".join(query["metric_keys"])
    resp = client.get(HISTORY_BASE, query_string=query)
    assert resp.status_code == 200 and resp.headers["Cache-Control"] == "no-store", resp.get_data(as_text=True)
    return resp.get_json()


__all__ = [
    "HISTORY_BASE",
    "TRIAL_ADOPT_INTENT",
    "TRIAL_ADOPT_KEY",
    "adopt_candidate",
    "adopt_trial",
    "artifact",
    "copy_case",
    "draft_view",
    "exported_history_references",
    "external_operation",
    "four_source_case",
    "history_api",
    "history_read",
    "load_verified_scenario",
    "official",
    "piece_candidate",
    "read_draft",
    "read_scenario",
    "record_template_births",
    "revise_template_hours",
    "save_and_adopt_service",
    "saved_scenario",
    "saved_trial",
    "scenario_view",
    "settle_part_template",
    "sync_operations",
    "trial_adoption_api",
    "trial_adoption_preview",
    "trial_adoption_service",
    "trial_candidate",
    "trial_case",
    "trial_change",
    "trial_changed",
    "trial_connect",
    "trial_create",
    "trial_service",
    "trial_snapshot",
    "written_scenario",
]
