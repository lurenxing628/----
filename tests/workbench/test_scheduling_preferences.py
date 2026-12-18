"""Exact remembered scheduling input, ordinary command receipts and shared input freshness."""

import json
from contextlib import nullcontext
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Blueprint, g

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_preflight import SCHEDULING_PREFERENCES_KEY, admit_scheduling_preferences
from core.services.workbench.facts.archived_capture import ArchivedFactsCapture
from core.services.workbench.facts.candidate_facts import admit_generation_facts
from core.services.workbench.facts.production_capture import (
    ProductionFactsCapture,
    resolve_active_scope,
    validate_production_archive,
)
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.scheduling_preferences import prune_batches
from core.services.workbench.run.preferences import SchedulingPreferencesService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial.facts import saved_capture, trial_source_state
from core.shared.strict_json import canonical_json
from data.repositories.system_config_repo import SystemConfigRepository
from tests._support.node_runtime_support import run_node
from tests._support.production_facts_dump import production_facts
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.preflight_support import payload, read_only_snapshot, ref_for
from tests.workbench.preflight_support import pf as pf_fixture  # noqa: F401
from tests.workbench.run_jobs_support import RUN_NOW, run_public
from tests.workbench.run_jobs_support import job_case as job_case_fixture  # noqa: F401
from web.routes.workbench.preflight import register_preflight_routes
from web.routes.workbench.run_candidates import register_run_candidate_routes
from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes

ROOT = "/api/workbench/v1/scheduling/preferences"
PREFLIGHT = "/api/workbench/v1/scheduling/preflight"
RUN_KEY = "run-" + "a" * 48  # The browser's request key shape.


def read(pf):
    with read_only_snapshot(pf.conn):
        response = pf.get(ROOT)
    assert response.status_code == 200, response.get_json()
    assert response.headers["Cache-Control"] == "no-store"
    return response.get_json()["data"]


def save(pf, value, token, key="scheduling-preferences-0001"):
    return pf.post(ROOT, json={"request_key": key, "write_token": token, "input": value})


def routed_client(case, *registrars):
    bp = Blueprint("workbench", __name__)
    for register in registrars:
        register(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def bind():
        g.db = case.conn

    return case.app.test_client()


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
    expected = admit_scheduling_preferences(value)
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
    assert admit_scheduling_preferences(payload(pf, material_strategy="strict", ready_check=False))["material_strategy"] == "strict"
    with pytest.raises(WorkbenchCommandRejected) as error:
        admit_scheduling_preferences(payload(pf, **patch))
    assert (error.value.code, error.value.status, str(error.value)) == ("invalid_input", 422, message)


@pytest.mark.parametrize("hold", ["omitted", None, {"start": "2026-09-09T08:00:00", "end": "2026-09-09T12:00:00.500000"}])
def test_remembered_hold_window_keeps_omitted_null_and_explicit_apart(pf, hold):
    value = payload(pf) if hold == "omitted" else payload(pf, hold_window=hold)
    assert save(pf, value, read(pf)["write_context"]["write_token"]).status_code == 200
    remembered = read(pf)["input"]
    assert remembered == {**value, "material_strategy": "strict"}
    assert ("hold_window" in remembered) is (hold != "omitted")
    assert json.loads(SystemConfigRepository(pf.conn).get_value(SCHEDULING_PREFERENCES_KEY))["input"] == remembered


def _without(value, key):
    return {name: item for name, item in value.items() if name != key}


# 已存偏好按保存时同一套规则核对：多键、缺键、错类型、不存在的日期和残缺时段都按损坏报 409，读取与保存都不按 500 失败。
@pytest.mark.parametrize("broken", [
    lambda value: {**value, "search_depth_tier": "fast"},
    lambda value: _without(value, "material_strategy"),
    lambda value: _without(value, "batch_refs"),
    lambda value: [value],
    lambda value: {**value, "batch_refs": value["batch_refs"][0]},
    lambda value: {**value, "batch_refs": [None]},
    lambda value: {**value, "ready_check": "true"},
    lambda value: {**value, "missing_resource_policy": ["exclude"]},
    lambda value: {**value, "start_date": 20260909},
    lambda value: {**value, "end_date": "2026-02-30"},
    lambda value: {**value, "hold_window": ["2026-09-09T08:00:00", "2026-09-09T12:00:00"]},
    lambda value: {**value, "hold_window": {"start": "2026-09-09T08:00:00", "end": 12}},
], ids=["run_search_depth", "missing_material_strategy", "missing_batch_refs", "input_not_object", "batch_refs_not_list",
        "batch_ref_not_text", "ready_check_text", "policy_list", "start_date_number", "nonexistent_end_date",
        "hold_window_list", "hold_window_end_number"])
def test_stored_preferences_with_wrong_keys_or_types_are_corrupt(pf, broken):
    remembered = admit_scheduling_preferences(payload(pf, hold_window=None))
    stored = canonical_json({"version": 1, "input": broken(remembered)})
    SystemConfigRepository(pf.conn).set(SCHEDULING_PREFERENCES_KEY, stored)
    pf.conn.commit()
    with read_only_snapshot(pf.conn):
        response = pf.get(ROOT)
    assert response.status_code == 409 and response.get_json()["error"]["code"] == "scheduling_preferences_invalid"
    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    with pytest.raises(WorkbenchCommandRejected) as save_error:
        SchedulingPreferencesService(pf.conn).save(payload(pf), request_key="scheduling-preferences-0004",
                                                   admit_context=lambda *_args: noop)
    assert (save_error.value.code, save_error.value.status) == ("scheduling_preferences_invalid", 409)
    assert pf.conn.execute("SELECT COUNT(*) FROM WorkbenchCommandReceipts").fetchone()[0] == 0
    # 正式计划落库或撤出批次时不碰损坏的偏好：原样留给维护处理。
    pf.conn.execute("BEGIN IMMEDIATE")
    prune_batches(pf.conn, remembered["batch_refs"])
    pf.conn.commit()
    assert SystemConfigRepository(pf.conn).get_value(SCHEDULING_PREFERENCES_KEY) == stored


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
    from core.services.workbench.run.preflight_facts import LivePreflightFacts
    from web.routes.workbench.preflight import (
        admit_preflight_input_token,
        evaluate_preflight_input,
        load_preflight_input,
    )

    with pf.application.app_context():
        admitted_input = admit_preflight_input_token(checked.get_json()["data"]["input_ref"])
        with LivePreflightFacts.open(pf.conn) as facts:
            loaded = load_preflight_input(pf.conn, admitted_input, facts=facts)
        prepared = evaluate_preflight_input(
            loaded, admitted_input, material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
        )
        assert prepared.data["normalized_input"] == checked.get_json()["data"]["normalized_input"]

    # SystemConfig 的普通维护配置改动只影响整库转储，不污染排产与运行事实的来源修订。
    SystemConfigRepository(pf.conn).set("auto_backup_enabled", "yes")
    pf.conn.commit()
    assert production_facts(pf.conn) != before
    assert ProductionFactsCapture(pf.conn).matches_recorded(recorded)


def test_saved_archive_admits_only_the_scoped_tables_under_current_declared_columns(pf):
    capture = ProductionFactsCapture(pf.conn)
    capture.bind_scope(resolve_active_scope(pf.conn, batch_refs=payload(pf)["batch_refs"]))
    scoped = capture.scoped_archive(capture.prepare_scoped_archive(payload(pf)["batch_refs"], baseline_version=None, busy_operations={}))
    validate_production_archive(scoped)
    assert capture.matches_admitted(ArchivedFactsCapture(scoped))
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
    admitted = ArchivedFactsCapture(scoped)
    # 与生产一样，在同一读快照里先读试调来源修订，再按它建这次事务的捕获。
    with candidate_read_snapshot(pf.conn):
        saved = saved_capture(pf.conn, {"facts": admitted}, trial_source_state(pf.conn))
    assert saved.matches_admitted(admitted)


@pytest.mark.parametrize("business_change", [False, True])
def test_public_preferences_during_real_worker_keep_admitted_scope_and_business_freshness(job_case, business_change, monkeypatch):
    case = job_case
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()
    dispatched = []
    case.app.config["WORKBENCH_RUN_JOBS_ENABLED"] = True
    case.app.extensions["workbench_run_dispatcher"] = SimpleNamespace(wake=lambda: dispatched.append(True))
    client = routed_client(case, register_preflight_routes, register_scheduling_job_routes)
    original, changed = case.settings("B1"), case.settings("B2", end_date="2026-09-26")
    checked = client.post(PREFLIGHT, json=original)
    assert checked.status_code == 200, checked.get_json()
    checked_data = checked.get_json()["data"]
    admitted_input = checked_data["normalized_input"]
    assert {key: admitted_input[key] for key in original} == original
    assert admitted_input["search_depth_tier"] == "deep"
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

    def after_real_compute(worker, prepared, terminal):
        assert terminal.run_ref == ref and 1 <= len(prepared.candidates) <= 3
        selection = prepared.result_body.selection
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
        return persist(worker, prepared, terminal)

    # Preference changes happen after actual computation and before the real atomic write.
    monkeypatch.setattr(WorkbenchRunWorker, "_persist", after_real_compute)
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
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


def test_run_search_depth_stays_with_one_check_and_never_becomes_a_remembered_preference(job_case):
    """运行配置默认快速档；从一次深入档运行「改期重排」、改结束日期再检查：偏好只记范围与规则（裁掉在用计划批次、
    保留不重排时段 null），带当次档位直发偏好被拒；这次检查仍按深入；全新打开读回偏好按默认快速档检查。"""
    case = job_case
    case.batch("B2")
    case.operation("B2")
    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                                          "start_time": "2026-09-11T08:00:00", "end_time": "2026-09-11T08:45:00"}])
    case.conn.commit()
    case.config(search_depth_tier="fast")
    chassis, manual = case.ref("batch", "B1"), case.ref("batch", "B2")
    run_ref, _ = run_public(case, case.settings("B2", hold_window=None, search_depth_tier="deep"), now=RUN_NOW,
                            run_key="run-" + "d" * 48)
    client = routed_client(case, register_preflight_routes, register_run_candidate_routes)
    decision = client.get("/api/workbench/v1/scheduling/runs/" + run_ref + "/decision")
    assert decision.status_code == 200, decision.get_json()
    replan = decision.get_json()["data"]["replan_input"]
    assert (replan["search_depth_tier"], replan["hold_window"], replan["batch_refs"]) == ("deep", None, sorted([chassis, manual]))

    # 页面草稿 = 长期偏好投影 + 当次档位；保存只送前者。
    draft = {**replan, "end_date": "2026-09-26"}
    preference = {key: value for key, value in draft.items() if key != "search_depth_tier"}
    token = client.get(ROOT).get_json()["data"]["write_context"]["write_token"]
    with_depth = save(client, draft, token, "scheduling-preferences-depth")
    assert with_depth.status_code == 422 and with_depth.get_json()["error"]["code"] == "invalid_input"
    assert SystemConfigRepository(case.conn).get_value(SCHEDULING_PREFERENCES_KEY) is None
    saved = save(client, preference, token)
    assert saved.status_code == 200, saved.get_json()
    remembered = {**preference, "batch_refs": [manual]}
    assert saved.get_json()["data"]["input"] == remembered
    assert json.loads(SystemConfigRepository(case.conn).get_value(SCHEDULING_PREFERENCES_KEY)) == {"version": 1, "input": remembered}

    # 这次检查：服务端确认的偏好 + 草稿档位，仍按深入，在用计划批次照常带入。
    checked = client.post(PREFLIGHT, json={**remembered, "search_depth_tier": "deep"})
    assert checked.status_code == 200, checked.get_json()
    data = checked.get_json()["data"]
    assert (data["normalized_input"]["search_depth_tier"], data["run_options"]["search_depth_tier"]) == ("deep", "deep")
    assert data["normalized_input"]["batch_refs"] == sorted([chassis, manual])
    assert (data["normalized_input"]["end_date"], data["normalized_input"]["hold_window"]) == ("2026-09-26", None)

    # 全新打开：读回的偏好不带档位，检查按运行配置的默认快速档。
    reopened = client.get(ROOT).get_json()["data"]
    assert reopened["input"] == remembered and reopened["chassis_batch_refs"] == [chassis]
    fresh = client.post(PREFLIGHT, json=reopened["input"])
    assert fresh.status_code == 200, fresh.get_json()
    fresh_data = fresh.get_json()["data"]
    assert (fresh_data["normalized_input"]["search_depth_tier"], fresh_data["run_options"]["search_depth_tier"]) == ("fast", "fast")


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
