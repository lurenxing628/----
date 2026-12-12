"""Exact remembered scheduling input, ordinary command receipts and shared input freshness."""

import json
from contextlib import nullcontext
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Blueprint, g

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_preflight import SCHEDULING_PREFERENCES_KEY, normalize_preflight_input
from core.services.workbench.facts.candidate_facts import admit_generation_facts
from core.services.workbench.facts.production_capture import (
    ProductionFactsCapture,
    resolve_active_scope,
    validate_production_archive,
)
from core.services.workbench.facts.scheduling_preferences import prune_batches
from core.services.workbench.run.preferences import SchedulingPreferencesService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial.facts import saved_capture, trial_source_state
from data.repositories.system_config_repo import SystemConfigRepository
from data.repositories.workbench_command_repo import WorkbenchCommandRepository
from tests._support.node_runtime_support import run_node
from tests._support.production_facts_dump import production_facts
from tests.workbench.preflight_support import payload, read_only_snapshot, ref_for
from tests.workbench.preflight_support import pf as pf_fixture  # noqa: F401
from tests.workbench.run_jobs_support import job_case as job_case_fixture  # noqa: F401
from web.routes.workbench.preflight import register_preflight_routes
from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes

ROOT = "/api/workbench/v1/scheduling/preferences"
RUN_KEY = "run-" + "a" * 48  # The browser's request key shape.


def read(pf):
    with read_only_snapshot(pf.conn):
        response = pf.get(ROOT)
    assert response.status_code == 200, response.get_json()
    assert response.headers["Cache-Control"] == "no-store"
    return response.get_json()["data"]


def save(pf, value, token, key="scheduling-preferences-0001"):
    return pf.post(ROOT, json={"request_key": key, "write_token": token, "input": value})


def assert_frontend_run_queries(preview, run, *, input_ref, run_ref):
    documents = {"input_ref": input_ref, "run_ref": run_ref}
    for name, response in (("preview", preview), ("run", run)):
        assert response.status_code == 200, response.get_json()
        assert response.headers["Cache-Control"] == "no-store"
        documents[name] = response.get_json()
    script = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const { compile } = require('./scripts/workbench/compile.cjs');
const input = JSON.parse(fs.readFileSync(0, 'utf8')), window = {}, context = vm.createContext({window});
const files = ['shared/network/transport.js', 'WorkbenchTerms.js', 'RunGenerationContract.js', 'RunJobAPI.js', 'RunAdoptionAPI.js'];
const base = '/api/workbench/v1/scheduling';
for (const out of compile({ sources: files.map(name => ({ path: name, code: fs.readFileSync('frontend/workbench/app/' + name, 'utf8') })) }).outputs) {
  if (out.path === 'RunJobAPI.js') {
    // The real transport envelope check runs on each actual backend document; only the network is replaced.
    const T = context.__wbRuntime.getModule('shared/network/transport.js'), envelope = T.envelope;
    context.__wbRuntime.setStub('shared/network/transport.js', {
      envelope,
      preview: async (path, body) => { assert.equal(path, base + '/runs/preview'); assert.equal(JSON.stringify(body), JSON.stringify({input_ref: input.input_ref})); return envelope(input.preview); },
      read: async (path, query) => {
        assert.equal(path, base + '/runs/' + input.run_ref);
        assert.equal(JSON.stringify(query), '{}');
        return envelope(input.run);
      },
    });
  }
  vm.runInContext(out.code, context, {filename: out.path});
}
const RunJobAPI = context.__wbRuntime.getModule('RunJobAPI.js');
(async () => {
  const preview = await RunJobAPI.preview(input.input_ref);
  assert.ok(preview.write_context);
  const run = await RunJobAPI.get(input.run_ref);
  assert.equal(run.run_ref, input.run_ref);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    run_node(["-e", script], input=json.dumps(documents), cwd=Path(__file__).resolve().parents[2])


def test_default_save_reload_replay_and_unchanged_use_ordinary_command(pf):
    from core.models.workbench_preflight import default_preflight_date_window

    before = read(pf)
    assert before["input"] is None
    assert before["chassis_batch_refs"] == [ref_for(pf.conn, "B1")]
    expected_start, expected_end = default_preflight_date_window(date.today())
    assert before["default_date_window"] == {"start_date": expected_start, "end_date": expected_end}
    assert before["write_context"]["capabilities"] == {"scheduling.preferences.save": True}
    value = payload(pf, hold_window=None, material_strategy="stage")
    value["batch_refs"].append("f" * 48)  # Missing references remain selected for the real preflight to report.
    response = save(pf, value, before["write_context"]["write_token"])
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    expected = normalize_preflight_input(value)
    assert result["result"] == "committed" and result["data"] == {"input": expected, "audit_persisted": True}
    assert read(pf)["input"] == expected
    stored = SystemConfigRepository(pf.conn).get_value(SCHEDULING_PREFERENCES_KEY)
    assert stored is not None
    assert json.loads(stored) == {"version": 1, "input": expected}
    rejected = pf.post("/api/workbench/v1/scheduling/preflight", json=expected)
    assert rejected.status_code == 404 and rejected.get_json()["error"]["code"] == "entity_not_found"

    replayed = save(pf, value, "expired-token-is-not-revalidated").get_json()
    assert replayed["replayed"] is True and replayed["receipt_ref"] == result["receipt_ref"]
    refreshed = read(pf)
    unchanged = save(pf, value, refreshed["write_context"]["write_token"], "scheduling-preferences-0002").get_json()
    assert unchanged["result"] == "unchanged" and unchanged["data"]["audit_persisted"] is False
    assert pf.conn.execute("SELECT COUNT(*) FROM OperationLogs WHERE action='workbench_scheduling_preferences_save'").fetchone()[0] == 1


def test_stale_token_and_changed_request_key_content_do_not_overwrite_preferences(pf):
    token = read(pf)["write_context"]["write_token"]
    value = payload(pf)
    assert save(pf, value, token).status_code == 200
    changed = {**value, "end_date": "2026-09-10"}
    stale = save(pf, changed, token, "scheduling-preferences-stale")
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "stale_write"
    conflict = save(pf, changed, read(pf)["write_context"]["write_token"])
    assert conflict.status_code == 409 and conflict.get_json()["error"]["code"] == "request_key_conflict"
    assert read(pf)["input"] == {**value, "material_strategy": "strict"}


@pytest.mark.parametrize("stored", ("{", b"{}"))
def test_unreadable_saved_preferences_are_an_actionable_409_on_read_and_save(pf, stored):
    from core.models.content import StoredJsonCorrupt

    SystemConfigRepository(pf.conn).set(SCHEDULING_PREFERENCES_KEY, "{}")
    pf.conn.execute("UPDATE SystemConfig SET config_value=? WHERE config_key=?", (stored, SCHEDULING_PREFERENCES_KEY))
    pf.conn.commit()
    with read_only_snapshot(pf.conn):
        response = pf.get(ROOT)
    assert response.status_code == 409 and response.get_json()["error"]["code"] == "scheduling_preferences_invalid"
    service = SchedulingPreferencesService(pf.conn)
    with pytest.raises(WorkbenchCommandRejected) as read_error:
        service.snapshot()
    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    with pytest.raises(WorkbenchCommandRejected) as save_error:
        service.save(payload(pf), request_key="scheduling-preferences-0003", admit_context=lambda *_args: noop)
    for error in (read_error.value, save_error.value):
        assert (error.code, error.status) == ("scheduling_preferences_invalid", 409)
        assert isinstance(error.__context__, StoredJsonCorrupt)
    assert pf.conn.execute("SELECT COUNT(*) FROM WorkbenchCommandReceipts").fetchone()[0] == 0


@pytest.mark.parametrize(("patch", "message"), [
    ({"material_strategy": "split"}, "请选择整批齐套或按工序齐套。"),
    ({"material_strategy": "stage", "ready_check": False}, "按工序齐套需要开启齐套检查。"),
])
def test_material_strategy_accepts_only_whole_batch_or_stage_release(pf, patch, message):
    assert normalize_preflight_input(payload(pf, material_strategy="strict", ready_check=False))["material_strategy"] == "strict"
    with pytest.raises(WorkbenchCommandRejected) as error:
        normalize_preflight_input(payload(pf, **patch))
    assert (error.value.code, error.value.status, str(error.value)) == ("invalid_input", 422, message)


def test_preferences_save_does_not_expire_existing_preflight_or_worker_facts(pf):
    checked = pf.post("/api/workbench/v1/scheduling/preflight", json=payload(pf))
    assert checked.status_code == 200, checked.get_json()
    before = production_facts(pf.conn)
    captured = ProductionFactsCapture(pf.conn)
    # 运行账簿保存的是来源版本；排产任务据它判断现场有没有变。
    recorded = captured.revisions_record()
    assert save(pf, payload(pf), read(pf)["write_context"]["write_token"]).status_code == 200
    assert production_facts(pf.conn) == before
    assert ProductionFactsCapture(pf.conn).matches_recorded(recorded)
    from core.services.workbench.run.preflight_facts import PreflightFacts
    from web.routes.workbench.preflight import admit_preflight_input_token, evaluate_preflight_input_prepared

    with pf.application.app_context():
        admitted_input = admit_preflight_input_token(checked.get_json()["data"]["input_ref"])
        pf.conn.execute("BEGIN")
        try:
            with PreflightFacts.open(pf.conn) as facts:
                prepared = evaluate_preflight_input_prepared(
                    pf.conn,
                    admitted_input,
                    facts=facts,
                    material_day=date.today().isoformat(),
                    evaluated_at=datetime(2026, 9, 10, 12),
                )
            assert prepared.data["normalized_input"] == checked.get_json()["data"]["normalized_input"]
        finally:
            pf.conn.rollback()

    # SystemConfig 的普通维护配置改动只影响整库转储，不污染排产与运行事实的来源修订。
    SystemConfigRepository(pf.conn).set("auto_backup_enabled", "yes")
    pf.conn.commit()
    assert production_facts(pf.conn) != before
    assert ProductionFactsCapture(pf.conn).matches_recorded(recorded)


def test_saved_archive_admits_only_the_scoped_tables_under_current_declared_columns(pf):
    capture = ProductionFactsCapture(pf.conn)
    capture.bind_scope(resolve_active_scope(pf.conn, batch_refs=payload(pf)["batch_refs"]))
    scoped = capture.scoped_archive(payload(pf)["batch_refs"], baseline_version=None, busy_operation_refs=())
    validate_production_archive(scoped)
    assert capture.matches_admitted(scoped)
    assert admit_generation_facts({"facts": scoped, "execution": []}).archive is scoped
    columns, tables = scoped["columns"], scoped["tables"]
    parts = columns["Parts"]
    renamed = [column + "_x" if column == "remark" else column for column in columns["Machines"]]
    for broken in (
        # 存档少了批次与工序表：是损坏，不是“没有工序”。
        {**scoped, "columns": {k: v for k, v in columns.items() if k not in ("Batches", "BatchOperations")},
         "tables": {k: v for k, v in tables.items() if k not in ("Batches", "BatchOperations")}},
        {**scoped, "columns": {**columns, "Extra": ["x"]}, "tables": {**tables, "Extra": []}},
        {k: v for k, v in scoped.items() if k != "columns"},
        {k: v for k, v in scoped.items() if k != "tables"},
        {k: v for k, v in scoped.items() if k != "revisions"},
        {**scoped, "schema": []},
        {**scoped, "columns": {k: v for k, v in columns.items() if k != "WorkCalendar"}},
        {**scoped, "columns": {**columns, "Machines": renamed}},
        {**scoped, "columns": {**columns, "Parts": list(reversed(parts))},
         "tables": {**tables, "Parts": [list(reversed(row)) for row in tables["Parts"]]}},
        {**scoped, "columns": {**columns, "WorkCalendar": ["date", "date"]}},
        {**scoped, "tables": {**tables, "WorkCalendar": [{}]}},
        {**scoped, "tables": {**tables, "WorkCalendar": [42]}},
        {**scoped, "tables": {**tables, "Parts": [row[:-1] for row in tables["Parts"]]}},
        {**scoped, "revisions": {}},
        {**scoped, "revisions": {"production_inputs": 0}},
        {**scoped, "revisions": {"production_inputs": True}},
        {**scoped, "revisions": {"": 1}},
    ):
        with pytest.raises(ValueError, match="Corrupt production facts archive"):
            validate_production_archive(broken)
    for broken_recorded in (
        None,
        {},
        {"revisions": {}},
        {"revisions": {"parts": 0}},
        {"revisions": {"parts": True}},
        {"revisions": scoped["revisions"], "schema": []},
    ):
        with pytest.raises(ValueError, match="Corrupt production facts archive"):
            capture.matches_recorded(broken_recorded)
    source_state = trial_source_state(pf.conn)
    saved = saved_capture(pf.conn, {"facts": scoped}, source_state)
    assert saved.matches_admitted(scoped)


def test_receipt_failure_rolls_back_preference_and_audit_in_same_transaction(pf, monkeypatch):
    service = SchedulingPreferencesService(pf.conn)
    before, _ = service.snapshot()

    def failed_receipt(*args, **kwargs):
        raise RuntimeError("receipt write failed")

    monkeypatch.setattr(WorkbenchCommandRepository, "insert", failed_receipt)
    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    with pytest.raises(WorkbenchCommandRejected) as not_saved:
        service.save(payload(pf), request_key="scheduling-preferences-rollback", admit_context=lambda *_args: noop)
    assert not_saved.value.code == "storage_failure"
    assert service.snapshot()[0] == before
    assert not pf.conn.execute("SELECT 1 FROM OperationLogs WHERE action='workbench_scheduling_preferences_save'").fetchone()


@pytest.mark.parametrize("business_change", [False, True])
def test_public_preferences_during_real_worker_keep_admitted_scope_and_business_freshness(job_case, business_change, monkeypatch):
    case = job_case
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()
    dispatched = []
    case.app.config["WORKBENCH_RUN_JOBS_ENABLED"] = True
    case.app.extensions["workbench_run_dispatcher"] = SimpleNamespace(wake=lambda: dispatched.append(True))
    bp = Blueprint("workbench", __name__)
    register_preflight_routes(bp)
    register_scheduling_job_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def bind():
        g.db = case.conn

    client = case.app.test_client()
    original, changed = case.settings("B1"), case.settings("B2", end_date="2026-09-26")
    checked = client.post("/api/workbench/v1/scheduling/preflight", json=original)
    assert checked.status_code == 200, checked.get_json()
    checked_data = checked.get_json()["data"]
    admitted_input = checked_data["normalized_input"]
    assert {key: admitted_input[key] for key in original} == original
    assert admitted_input["time_budget_seconds"] == 60
    input_ref = checked_data["input_ref"]
    token = client.get(ROOT).get_json()["data"]["write_context"]["write_token"]
    assert save(client, original, token).status_code == 200
    # Remembering the form after preflight does not invalidate its input_ref or run authorization.
    preview = client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": input_ref})
    assert preview.status_code == 200, preview.get_json()
    context = preview.get_json()["data"]["write_context"]
    assert context["capabilities"]["scheduling.run"] is True
    accepted = client.post("/api/workbench/v1/scheduling/runs", json={"input_ref": input_ref,
        "write_token": context["write_token"], "request_key": RUN_KEY})
    assert accepted.status_code == 202, accepted.get_json()
    ref = accepted.get_json()["run_ref"]
    assert dispatched == [True]
    saved = []

    persist = WorkbenchRunWorker._persist

    def after_real_compute(worker, row, prepared):
        assert row["run_ref"] == ref and 1 <= len(prepared.candidates) <= 3
        selection = json.loads(prepared.result["result_json"])["selection"]
        candidate_refs = {candidate["candidate_ref"] for candidate in prepared.candidates}
        assert selection["selected_candidate_ref"] in candidate_refs
        assert set(selection["objective_winners"]) == set(selection["target_objectives"])
        assert set(selection["objective_winners"].values()) <= candidate_refs
        assert not saved and not case.conn.in_transaction
        token = client.get(ROOT).get_json()["data"]["write_context"]["write_token"]
        response = save(client, changed, token, "preferences-during-real-worker")
        assert response.status_code == 200, response.get_json()
        saved.append(response.get_json())
        if business_change:
            case.config(objective="min_tardiness")
        return persist(worker, row, prepared)

    # Preference changes happen after actual computation and before the real atomic write.
    monkeypatch.setattr(WorkbenchRunWorker, "_persist", after_real_compute)
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now)
    # T5-1: worker 只读受理归档并照常保存候选，不再因为计算期间配置/偏好变化而硬拒。
    assert worker.execute(ref, admit_claim=nullcontext(True))["state"] == "complete"
    assert len(saved) == 1 and client.get(ROOT).get_json()["data"]["input"] == {**changed, "material_strategy": "strict"}
    stored_input = case.conn.execute("SELECT normalized_input_json FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0]
    assert json.loads(stored_input) == admitted_input
    final_response = client.get("/api/workbench/v1/scheduling/runs/" + ref)
    assert_frontend_run_queries(preview, final_response, input_ref=input_ref, run_ref=ref)
    final = final_response.get_json()["data"]
    assert final["state"] == "complete" and final["result_persisted"] and 1 <= len(final["candidates"]) <= 3
    batches = {row[0] for row in case.conn.execute("SELECT DISTINCT b.batch_id FROM WorkbenchRunCandidateTasks t "
        "JOIN WorkbenchPlanSourceRefs r ON r.ref=t.operation_ref "
        "JOIN BatchOperations b ON CAST(b.id AS TEXT)=r.source_key")}
    assert batches == {"B1"}


def test_prune_batches_removes_targets_in_same_tx_and_ignores_missing_or_corrupt_preferences(pf):
    # 没有已存偏好时无副作用。
    prune_batches(pf.conn, ("f" * 48,))
    assert SystemConfigRepository(pf.conn).get_value(SCHEDULING_PREFERENCES_KEY) is None

    # 正常偏好只剔除目标批次，其余手选增补与规则原样保留，且随外层事务一起提交或回滚。
    keep_ref = ref_for(pf.conn)
    drop_ref = "e" * 48
    value = payload(pf, hold_window=None, material_strategy="stage")
    value["batch_refs"] = [keep_ref, drop_ref]
    token = read(pf)["write_context"]["write_token"]
    assert save(pf, value, token).status_code == 200

    pf.conn.execute("BEGIN IMMEDIATE")
    prune_batches(pf.conn, (drop_ref,))
    pf.conn.rollback()
    assert sorted(read(pf)["input"]["batch_refs"]) == sorted([keep_ref, drop_ref])

    pf.conn.execute("BEGIN IMMEDIATE")
    prune_batches(pf.conn, (drop_ref,))
    pf.conn.commit()
    after = read(pf)["input"]
    assert after["batch_refs"] == [keep_ref]
    assert after["material_strategy"] == "stage" and after["hold_window"] is None

    # 偏好 JSON 损坏时 prune_batches 静默跳过，不阻断正式计划落库或批次撤出；读取偏好仍报 409。
    pf.conn.execute("UPDATE SystemConfig SET config_value=? WHERE config_key=?", ("{", SCHEDULING_PREFERENCES_KEY))
    pf.conn.commit()
    pf.conn.execute("BEGIN IMMEDIATE")
    prune_batches(pf.conn, (keep_ref,))
    pf.conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as invalid:
        SchedulingPreferencesService(pf.conn).snapshot()
    assert (invalid.value.code, invalid.value.status) == ("scheduling_preferences_invalid", 409)
