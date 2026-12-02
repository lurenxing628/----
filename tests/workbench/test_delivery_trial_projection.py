"""Trial delivery keeps saved route facts and uses the shared due contract."""

from contextlib import nullcontext
from copy import deepcopy
from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_trial_adoption import TrialAdoptionBlocked
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.trial_origin import TrialOrigin
from core.services.workbench.facts.trial_policy import load_draft_admission
from core.services.workbench.facts.trial_scenario_archive import load_verified_scenario
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial import projection
from core.services.workbench.trial.constraints import build_archived_trial_intervals
from core.services.workbench.trial.preparation import preparation_projection
from tests._support.gantt_current_js import run_current_js
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.test_material_stage_release import add_requirement
from tests.workbench.test_trial_effort_projection import compact_scenario_snapshot
from tests.workbench.trial_adoption_support import service as trial_adoption_service
from tests.workbench.trial_support import batch_command, change, create, official, read_draft, read_scenario, service
from tests.workbench.trial_support import trial_case as trial_case


def assert_current_execution_quantities(item, quantity=3):
    """同批次没排上的工序也按建草稿时的真实执行投影展示执行目标量和剩余数量。"""
    for side in ("before", "after"):
        effort = item["operation_effort"][side]
        assert effort["execution_target_quantity"] == effort["remaining_quantity"] == quantity
        assert effort["execution_quantity_basis"] == "batch"


def test_unspecified_trial_due_is_excluded_without_losing_complete_finish(trial_case):
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='9999-12-31',part_name='Saved part'")
    draft = create(case, official(case))
    updated = change(case, draft)["data"]
    row, = updated["comparison"]["batches"]
    summary = updated["comparison"]["delivery_summary"]
    assert row["due_state"] == "unspecified" and row["risk"] == "not_applicable"
    assert row["late_hours"] is None and row["due_exclusive"] is None
    assert row["completion_state"] == "complete"
    assert row["baseline_finish"] == "2026-09-09T11:00:00"
    assert row["finish"] == "2026-09-09T16:00:00"
    assert row["finish_delta_hours"] == 5 and row["improvement_hours"] == -5
    assert row["change_kinds"] == ["later"]
    assert summary["state"] == "not_applicable" and summary["excluded_due_count"] == 1
    assert summary["due_eligible_count"] == summary["due_evaluation_count"] == 0
    assert updated["comparison"]["late_count"] is None
    assert updated["comparison"]["total_delay_hours"] is None


def test_trial_route_coverage_keeps_creation_snapshot_after_current_route_grows(trial_case):
    case = trial_case
    draft = create(case)
    head, rows, source = load_draft_admission(service(case.conn).repo, draft["draft_ref"])
    case.operation(seq=2)
    current = projection.comparison(
        draft["tasks"], {"constraints_status": "valid"}, rows, TrialOrigin.saved(head["admission"], rows, source),
        trial_intervals=build_archived_trial_intervals(rows, execution=head["admission"]["execution"]),
        stale_batches=frozenset(),
    )
    row, = current["batches"]
    assert row["after"]["operation_count"] == row["before"]["operation_count"] == 1
    assert row["after"]["schedule_complete"] is True
    assert row["after"]["ordinary_unscheduled_operation_count"] == 0
    reread = read_draft(case.conn, draft["draft_ref"])
    assert reread["unplanned_operations"] == [] and reread["scope_complete"] is True
    assert set(reread["comparison"]["preparation_common"]["coverage"]["after"]["retained"]) == {
        task["operation_ref"] for task in draft["tasks"]}


def test_bad_trial_due_preserves_complete_chain_and_its_specific_reason(trial_case):
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='bad due'")
    draft = create(case)
    assert draft["validation"]["constraints_status"] == "blocked"
    issue, = draft["validation"]["issues"]
    assert issue["field"] == "due_date"
    row, = draft["comparison"]["batches"]
    assert row["due_state"] == "invalid" and row["due_issue"] == "due_date_invalid"
    assert row["risk"] == "unknown" and row["late_hours"] is None
    assert row["before"]["schedule_complete"] is row["after"]["schedule_complete"] is True
    assert row["completion_state"] == "complete" and row["finish"] is not None
    assert "trial_constraints_blocked" not in row["after"]["issues"]
    assert draft["comparison"]["delivery_summary"]["invalid_due_count"] == 1


def test_trial_missing_origin_operation_never_claims_whole_batch_finish(trial_case):
    case = trial_case
    second = case.operation(seq=2)
    draft = create(case, official(case, ids=[case.op_id]))
    head, rows, source = load_draft_admission(service(case.conn).repo, draft["draft_ref"])
    comparison = projection.comparison(
        draft["tasks"], {"constraints_status": "valid"}, rows, TrialOrigin.saved(head["admission"], rows, source),
        trial_intervals=build_archived_trial_intervals(rows, execution=head["admission"]["execution"]),
        stale_batches=frozenset(),
    )
    row, = comparison["batches"]
    assert row["completion_state"] == "incomplete" and row["risk"] == "unknown"
    assert row["after"]["operation_count"] == 2
    assert row["after"]["ordinary_unscheduled_operation_count"] == 1
    assert row["finish"] is None and row["baseline_finish"] is None
    assert row["partial_finish"] == "2026-09-09T11:00:00"
    assert row["improvement_hours"] is None and row["delay_delta_hours"] is None
    assert comparison["delivery_summary"]["unknown_due_count"] == 1
    pending, = draft["unplanned_operations"]
    operation_ref = case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
                                      (str(second),)).fetchone()[0]
    assert pending["operation_ref"] == operation_ref and pending["batch_ref"] == case.ref("batch", "B1")
    assert pending["sequence"] == 2 and pending["piece_id"] is None
    assert "predecessor_refs" not in pending and pending["reason"]["message"] == "这道工序在基础方案中没有安排。"
    assert pending["operation_effort"]["after"]["allocation_state"] == "unplanned"
    assert_current_execution_quantities(pending)
    assert pending["operation_effort"]["after"]["standard"]["standard_total_hours"] == 0.75
    demand = draft["comparison"]["preparation_common"]["after"]["unplanned_setup_hours"]
    assert demand["value"] is None and demand["state"] == "unavailable" and demand["unknown_count"] == demand["total_count"] == 1
    assert draft["scope_complete"] is False
    saved = service(case.conn).save(draft["draft_ref"], {"name": "Ordinary unplanned work"},
        draft["write_context"]["write_token"], "ordinary-unplanned-trial-save")["data"]
    with pytest.raises(TrialAdoptionBlocked) as blocked:
        load_verified_scenario(case.conn, saved["scenario_ref"])
    assert blocked.value.code == "scenario_scope_incomplete"
    preflight = trial_adoption_service(case.conn).preview(saved["scenario_ref"])
    assert preflight["validation"]["can_adopt"] is False
    assert {item["code"] for item in preflight["validation"]["issues"]} == {"scenario_scope_incomplete"}


def test_candidate_trial_retains_explicit_material_deferral_from_run_capture(trial_case):
    case = trial_case
    second = case.operation(seq=2)
    add_requirement(case, second, [])
    accepted = case.accept(settings=case.settings(material_strategy="stage"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    ref = result["candidates"][0]["candidate_ref"]
    draft = create(case, {"base": {"candidate_ref": ref}})
    assert draft["validation"]["constraints_status"] != "blocked", draft["validation"]
    assert draft["comparison"]["batches"][0]["completion_state"] == "deferred"
    adopter = adoption_service(case.conn)
    preview = adopter.preview(ref)
    assert preview["validation"]["can_adopt"] is True, preview
    adopted = adopter.adopt(ref, preview["write_context"]["write_token"], "stage-source-delivery-adopt", INTENT)["data"]
    official_draft = create(case, {"base": {"plan_ref": adopted["official_plan"]["plan_ref"]}}, key="stage-source-official-trial")
    assert official_draft["comparison"]["batches"][0]["completion_state"] == "deferred"
    assert official_draft["comparison"]["batches"][0]["after"]["deferred_operation_count"] == 1
    candidate_pending, = draft["unplanned_operations"]
    pending, = official_draft["unplanned_operations"]
    assert pending["operation_ref"] == candidate_pending["operation_ref"]
    assert pending["batch_ref"] == case.ref("batch", "B1") and pending["sequence"] == 2
    assert "status" not in pending and "predecessor_refs" not in pending
    assert "predecessor_refs" in candidate_pending
    assert pending["reason"]["message"] == candidate_pending["reason"]["message"] == "这道工序在基础方案中因待料暂缓安排。"
    assert pending["operation_effort"]["after"]["allocation_state"] == "deferred"
    demand = official_draft["comparison"]["preparation_common"]
    assert demand["coverage"]["after"]["deferred"] == [pending["operation_ref"]]
    assert demand["after"]["deferred_setup_hours"]["state"] == "unavailable"
    assert demand["after"]["deferred_setup_hours"]["unknown_count"] == demand["after"]["deferred_setup_hours"]["total_count"] == 1
    assert demand["after"]["deferred_processing_hours"]["value"] is None
    assert pending["operation_effort"]["after"]["required_standard_hours"] is None
    for item in (candidate_pending, pending):
        assert_current_execution_quantities(item)
    assert official_draft["scope_complete"] is False
    official_head, official_rows, official_source = load_draft_admission(service(case.conn).repo, official_draft["draft_ref"])
    historical = deepcopy(official_head["admission"])
    historical["source"]["operation_effort"] = None
    # A historical source without a requirement ledger, and no current ledger: both sides admit to an empty index.
    pairs, unknown = preparation_projection(historical, {}, {},
                                            current_evidence={"kind": "trial", "draft_ref": official_draft["draft_ref"]},
                                            contexts=TrialOrigin.saved(historical, official_rows, official_source).contexts(official_rows))
    assert pairs[pending["operation_ref"]]["after"]["allocation_state"] == "deferred"
    assert pairs[pending["operation_ref"]]["after"]["required_standard_hours"] is None
    assert unknown["after"]["deferred_setup_hours"]["value"] is None
    assert unknown["after"]["deferred_setup_hours"]["state"] == "unavailable"
    assert unknown["after"]["deferred_setup_hours"]["unknown_count"] == unknown["after"]["deferred_setup_hours"]["total_count"] == 1
    current = create(case, {"base": {"plan_ref": adopted["official_plan"]["plan_ref"]}}, key="stage-source-current-formal-trial")
    current_saved = service(case.conn).save(current["draft_ref"], {"name": "Current formal material deferral"},
        current["write_context"]["write_token"], "stage-source-current-formal-save")["data"]
    # 读已保存方案只读不写，未安排清单与范围是否完整沿用保存时的结果。
    changes = case.conn.total_changes
    assert read_scenario(case.conn, current_saved["scenario_ref"]) == current_saved
    assert case.conn.total_changes == changes
    raw = load_verified_scenario(case.conn, current_saved["scenario_ref"])
    raw_saved, raw_head, raw_rows = raw.saved, raw.head, raw.rows
    assert raw_saved == compact_scenario_snapshot(current_saved) and raw_saved["scope_complete"] is False
    assert {item["operation_ref"] for item in raw_saved["unplanned_operations"]} == {pending["operation_ref"]}
    assert raw_saved["task_count"] == len(raw_saved["tasks"]) == len(raw_rows) == len(current["tasks"])
    assert len(raw_rows) + len(raw_saved["unplanned_operations"]) == current["comparison"]["batches"][0]["after"]["operation_count"]
    assert raw_head["admission"]["source"]["deferred_operation_ids"] == [second]
    preflight = trial_adoption_service(case.conn).preview(current_saved["scenario_ref"])
    assert preflight["validation"]["can_adopt"] is True, preflight
    assert preflight["task_count"] == len(raw_rows)
    head, rows, source = load_draft_admission(service(case.conn).repo, draft["draft_ref"])
    case.operation(seq=3)
    comparison = projection.comparison(
        draft["tasks"], {"constraints_status": "valid"}, rows, TrialOrigin.saved(head["admission"], rows, source),
        trial_intervals=build_archived_trial_intervals(rows, execution=head["admission"]["execution"]),
        stale_batches=frozenset(),
    )
    row, = comparison["batches"]
    assert row["completion_state"] == "deferred" and row["risk"] == "unknown"
    assert row["after"]["operation_count"] == 2
    assert row["after"]["deferred_operation_count"] == 1
    assert row["after"]["ordinary_unscheduled_operation_count"] == 0
    assert row["finish"] is None and row["partial_finish"] is not None
    assert comparison["delivery_summary"]["deferred_batch_count"] == 1


def test_trial_includes_selected_batch_with_only_material_deferred_operations(trial_case):
    case = trial_case
    case.batch("B2")
    second = case.operation(batch="B2")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    operation_ref = case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
                                      (str(second),)).fetchone()[0]
    with TransactionManager(case.conn).transaction():
        batch_ref = case.ref("batch", "B2")
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True, mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({"removed_keys": [], "rows": [{
            "row_key": None, "material_ref": case.ref("material", "STEEL"), "required_quantity": 3,
            "available_quantity": 0, "operation_ref": operation_ref, "arrivals": []}]}))
    accepted = case.accept(settings=case.settings("B1", "B2", material_strategy="stage"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    draft = create(case, {"base": {"candidate_ref": result["candidates"][0]["candidate_ref"]}})
    assert {task["batch_id"] for task in draft["tasks"]} == {"B1"}
    delivery = {row["batch_id"]: row for row in draft["comparison"]["batches"]}
    assert set(delivery) == {"B1", "B2"}
    assert delivery["B2"]["completion_state"] == "deferred"
    assert delivery["B2"]["after"]["scheduled_operation_count"] == 0
    assert delivery["B2"]["after"]["deferred_operation_count"] == 1
    assert delivery["B2"]["changed"] is False and delivery["B2"]["moved"] is False
    head, rows, source = load_draft_admission(service(case.conn).repo, draft["draft_ref"])
    checked = {"constraints_status": "blocked", "issues": [{"code": "calendar_duration_conflict", "severity": "blocker",
                                                             "task_ref": draft["tasks"][0]["task_ref"]}]}
    scoped = projection.comparison(
        draft["tasks"], checked, rows, TrialOrigin.saved(head["admission"], rows, source),
        trial_intervals=build_archived_trial_intervals(rows, execution=head["admission"]["execution"]),
        stale_batches=frozenset(),
    )
    deliveries = {row["batch_id"]: row for row in scoped["batches"]}
    assert deliveries["B1"]["completion_state"] == "unknown"
    assert deliveries["B2"]["completion_state"] == "deferred"
    ref = result["candidates"][0]["candidate_ref"]
    adopter = adoption_service(case.conn)
    preview = adopter.preview(ref)
    adopted = adopter.adopt(ref, preview["write_context"]["write_token"], "stage-two-batch-delivery-adopt", INTENT)["data"]
    formal = create(case, {"base": {"plan_ref": adopted["official_plan"]["plan_ref"]}}, key="stage-two-batch-official-trial")
    assert {task["batch_id"] for task in formal["tasks"]} == {"B1"}
    assert {row["batch_id"]: row["completion_state"] for row in formal["comparison"]["batches"]} == {"B1": "complete", "B2": "deferred"}
    for value in (draft, formal):
        pending, = value["unplanned_operations"]
        assert pending["operation_ref"] == operation_ref and pending["batch_ref"] == case.ref("batch", "B2")
        assert pending["operation_effort"]["after"]["allocation_state"] == "deferred"
        assert value["scope_complete"] is False
        demand = value["comparison"]["preparation_common"]
        assert demand["coverage"]["after"]["deferred"] == [operation_ref]
        assert demand["after"]["deferred_setup_hours"]["unknown_count"] == demand["after"]["deferred_setup_hours"]["total_count"] == 1
        assert demand["after"]["deferred_processing_hours"]["value"] is None
        assert_current_execution_quantities(pending)
    saved = service(case.conn).save(formal["draft_ref"], {"name": "Deferred batch execution scope"},
        formal["write_context"]["write_token"], "stage-two-batch-official-save")["data"]
    # 整批待料的 B2 一道已排任务都没有：两种来源的未安排行都从这道工序自己的上下文交批次号与工序名，保存、读回同形。
    reread = read_scenario(case.conn, saved["scenario_ref"])
    for value in (draft, formal, saved, reread):
        pending, = value["unplanned_operations"]
        assert (pending["batch_id"], pending["process_label"]) == ("B2", "Turning")
    assert len({frozenset(value["unplanned_operations"][0]) for value in (formal, saved, reread)}) == 1
    run_current_js(r"""
const TrialExport = h.module('TrialExport.js').default, TrialResults = h.module('TrialResults.jsx').default,
  TrialViewState = h.module('TrialViewState.js');
h.runtime.history = {state: null};
const table = output => output.text.trim().split('\r\n').map(row => row.split(',').map(cell => cell.replace(/^\uFEFF/, '').replace(/^"|"$/g, '')));
for (const data of sourceData) {
  const pending = data.unplanned_operations[0], csv = table(TrialExport.preparation(data)), column = name => csv[0].indexOf(name);
  // 准备需求两侧都写这道未安排工序的批次号与工序名，未排的任务编号留空。
  assert.deepEqual(csv.slice(1).filter(row => row[column('工序编号')] === pending.operation_ref).map(row => ['安排侧', '批次', '工序', '任务编号'].map(name => row[column(name)])),
    [['原安排', 'B2', 'Turning', ''], ['当前试调', 'B2', 'Turning', '']]);
  // 页面未安排工序列表的工序格在工序顺序下写“批次号 · 工序名”。
  h.setStub('TrialViewState.js', {useView: () => ({value: {...TrialViewState.defaults(data), result_tab: 'unplanned'}, change: () => true, reset() {}})});
  const list = h.walk(h.render(TrialResults.Results, {data, onSelect() {}})).find(node => node.type === 'table' && node.props['aria-label'] === '未安排工序');
  assert.equal(h.text(h.walk(list).find(node => node.type === 'tbody').children[0].children[0]), pending.sequence + 'B2 · Turning');
}
return {unplanned_identity: true};
""", [draft, formal, reread])
    adopter = trial_adoption_service(case.conn)
    # 待料批次的执行投影进了建草稿快照；数据没变时采用复核照常通过。
    assert adopter.preview(saved["scenario_ref"])["validation"]["can_adopt"] is True
    # 经公开批次更新只改待料批次的数量：待料原成员和已排工序同一口径核对原样，采用复核按方案原工作已变拦下。
    batch_command(case, "B2", "update", quantity=4)
    blocked = adopter.preview(saved["scenario_ref"])["validation"]
    assert blocked["can_adopt"] is False
    assert [item["code"] for item in blocked["issues"]] == ["scenario_work_changed"]


_TRIAL_DUE_PROGRAM = r"""
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('./scripts/workbench/compile.cjs');
const app = path.join(process.cwd(), 'frontend/workbench/app'), source = name => fs.readFileSync(path.join(app, name), 'utf8');
const h = (type, props, ...children) => ({ type, props: props || {}, children: children.flat(Infinity).filter(v => v !== null && v !== undefined && v !== false) });
const React = { createElement: h, Fragment: 'fragment', useMemo: make => make(), useRef: current => ({ current }), useEffect() {}, useState: v => [v, () => {}] };
const w = { document: {} }, context = vm.createContext({ window: w, React, AbortController, URLSearchParams, setTimeout, clearTimeout });
const files = ['WorkbenchFormat.js', 'WorkbenchTerms.js', 'PointContract.js',
  'shared/network/transport.js', 'RunCandidateAPI.js', 'TrialContract.js'];
for (const out of compile({ sources: files.map(name => ({ path: name, code: source(name) })) }).outputs)
  vm.runInContext(out.code, context, { filename: out.path });
context.__wbRuntime.setStubs({
  'TrialControls.jsx': { Button: 'button', Issues: 'issues', number: String, timeLabel: String, hours: String },
  'TrialGantt.jsx': { resourceNames: () => ref => ref },
  'RunOperationEffort.jsx': { Effort: 'effort' },
});
vm.runInContext(compile({ sources: [{ path: 'TrialDetails.jsx', code: source('TrialDetails.jsx') }] }).outputs[0].code, context);
const TrialDetails = context.__wbRuntime.getModule('TrialDetails.jsx').TrialDetails;
const text = node => node == null ? '' : typeof node !== 'object' ? String(node) : node.children.map(text).join('');
const walk = node => !node || typeof node !== 'object' ? [] : [node, ...node.children.flatMap(walk)];
const shown = {};
for (const [state, data] of Object.entries(JSON.parse(fs.readFileSync(0, 'utf8')))) {
  const task = data.tasks[0];
  const tree = TrialDetails({ data, selected: task.task_ref, commands: {}, onSelect() {}, onEditing() {}, onRecheck() {},
    guardOwner: 'trial', editorRevision: 0, inspectFocus: { current: null }, onCollapse() {} });
  const facts = walk(tree).find(node => node.type === 'dl');
  const pair = facts.children.find(node => text(node.children[0]) === '交期');
  // 「编号与原始依据」里的原工时依据与「原安排与保存时的工时」同一套中文叫法，不把内部码上屏。
  const references = walk(tree).find(node => typeof node.type === 'function' && node.type.name === 'References');
  const basis = walk(references.type(references.props)).find(node => node.type === 'div' && text(node).startsWith('原工时依据：'));
  shown[state] = { due: text(pair.children[1]), basis: text(basis) };
}
process.stdout.write(JSON.stringify(shown));
"""


@pytest.mark.parametrize("raw, expected, gap", [
    ("2026-09-20", ("2026-09-20", "specified", None), None),
    ("9999-12-31", ("9999-12-31", "unspecified", None), None),
    (None, (None, "invalid", "due_date_missing"), None),
    ("bad due", (None, "invalid", "due_date_invalid"), None),
    (b"\x20", (None, "invalid", "due_date_invalid"), "bytes"),
])
def test_trial_task_due_uses_the_shared_stored_due_contract(trial_case, raw, expected, gap):
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date=?", (raw,))
    draft = create(case)
    task, = draft["tasks"]
    assert (task["due_date"], task["due_state"], task["due_issue"]) == expected
    row, = draft["comparison"]["batches"]
    assert (row["due_date"], row["due_state"], row["due_issue"]) == expected
    assert [item["storage_type"] for item in task["data_gaps"] if item["field"] == "due_date"] == ([gap] if gap else [])
    reread = read_draft(case.conn, draft["draft_ref"])
    assert (reread["tasks"][0]["due_date"], reread["tasks"][0]["due_state"], reread["tasks"][0]["due_issue"]) == expected


def test_trial_detail_shows_due_from_exact_contract_without_guessing_from_empty(trial_case):
    import json
    from pathlib import Path

    from tests._support.node_runtime_support import run_node

    case = trial_case
    base, drafts = official(case), {}
    for index, raw in enumerate(("2026-09-20", "9999-12-31", None, "bad due")):
        case.conn.execute("UPDATE Batches SET due_date=?", (raw,))
        case.conn.commit()
        drafts[str(raw)] = create(case, base, key=f"trial-due-create-{index:04d}")
    root = Path(__file__).resolve().parents[2]
    result = run_node(["-e", _TRIAL_DUE_PROGRAM], input=json.dumps(drafts), cwd=root, timeout=60)
    shown = json.loads(result.stdout)
    assert {state: value["due"] for state, value in shown.items()} == {"2026-09-20": "2026-09-20", "9999-12-31": "未指定交期",
                                                                      "None": "交期缺失", "bad due": "交期无效"}
    # 自制工序的原工时依据是有效加工工时（trial/calendar.py original_duration），详情只显示中文叫法。
    assert {value["basis"] for value in shown.values()} == {"原工时依据：有效加工工时"}


def test_trial_delivery_delta_marks_closed_out_report_correction_as_unknown(trial_case):
    """MAJOR 3a：已结案批次在原候选之后发生报工更正改变实绩时刻时，试调差值置为 unknown，不伪装成排程推迟或改善。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", unit_hours=1.0)
    case.conn.commit()

    worker = WorkbenchRunWorker(case.conn, clock=datetime.now)
    adopter = adoption_service(case.conn)
    r_v1 = worker.execute(case.accept(key="m3-closeout-v1-run", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True))
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    prev_v1 = adopter.preview(cand_v1)
    v1 = adopter.adopt(cand_v1, prev_v1["write_context"]["write_token"], "m3-closeout-adopt-v1", INTENT)["data"]["official_plan"]

    # B1 在 09-09T10:00 结案完工（早于新起日 09-10），生成候选。
    created_report = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2.0),
    )["data"]["rows"][0]
    r_cand = worker.execute(case.accept(key="m3-closeout-cand-run", settings=case.settings("B1", "B2", start_date="2026-09-10"))["run_ref"], admit_claim=nullcontext(True))
    cand_ref = r_cand["candidates"][0]["candidate_ref"]

    # 未更正报工前创建试调：两侧同为 closed_out_actual 且实绩时刻一致 -> 0.0 / unchanged。
    same_draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="m3-closeout-trial-same")
    same_b1 = next(row for row in same_draft["comparison"]["batches"] if row["batch_id"] == "B1")
    assert same_b1["before"]["delivery_source"] == same_b1["after"]["delivery_source"] == "closed_out_actual"
    assert same_b1["finish_delta_hours"] == 0.0
    assert same_b1["delay_delta_hours"] == 0.0
    assert same_b1["change_kinds"] == ["unchanged"]

    # 撤销原报工并重报为 09-09T12:00 完工（仍结案但实绩时刻更正推后 2 小时）。
    case.command(
        "report_void",
        created_report["report_ref"],
        {"original_revision_ref": created_report["revision_ref"], "reason": "更正完工时刻", "declared_operator": "班组长"},
    )
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T12:00:00", effective_processing_hours=2.0),
    )

    corrected_draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="m3-closeout-trial-corrected")
    corr_b1 = next(row for row in corrected_draft["comparison"]["batches"] if row["batch_id"] == "B1")
    assert corr_b1["before"]["delivery_source"] == corr_b1["after"]["delivery_source"] == "closed_out_actual"
    assert corr_b1["baseline_finish"] == "2026-09-09T10:00:00"
    assert corr_b1["finish"] == "2026-09-09T12:00:00"
    assert corr_b1["finish_delta_hours"] is None
    assert corr_b1["delay_delta_hours"] is None
    assert corr_b1["improvement_hours"] is None
    assert corr_b1["change_kinds"] == ["unknown"]


def test_trial_delivery_marks_in_window_completed_batch_as_completed_actual(trial_case):
    """MAJOR 3b：窗口内留在计划中的整批实绩固定批次标为 completed_actual（计入 complete_batch_count），跨来源及实绩更正均标 unknown。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-09' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_hours=1.0)
    case.conn.commit()

    worker = WorkbenchRunWorker(case.conn, clock=datetime.now)
    adopter = adoption_service(case.conn)
    r_v1 = worker.execute(case.accept(key="m3-inwin-v1-run-01", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True))
    cand_planned = r_v1["candidates"][0]["candidate_ref"]
    prev_v1 = adopter.preview(cand_planned)
    v1 = adopter.adopt(cand_planned, prev_v1["write_context"]["write_token"], "m3-inwin-adopt-v1", INTENT)["data"]["official_plan"]

    # B1 在窗口内（09-09 14:00）完工，留在计划内作为 completed_actuals 执行锚（非结案退出）。
    rep = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T14:00:00", effective_processing_hours=3.0),
    )["data"]["rows"][0]

    # 1. 从原未完工候选建试调：before 为 planned，after 为 completed_actual -> 跨来源 unknown；仍计入 complete_batch_count。
    cross_draft = create(case, {"base": {"candidate_ref": cand_planned}}, key="m3-inwin-trial-cross")
    cross_b1 = next(row for row in cross_draft["comparison"]["batches"] if row["batch_id"] == "B1")
    assert cross_b1["before"]["delivery_source"] == "planned"
    assert cross_b1["after"]["delivery_source"] == "completed_actual"
    assert cross_b1["finish"] == "2026-09-09T14:00:00"
    assert cross_b1["finish_delta_hours"] is None
    assert cross_b1["delay_delta_hours"] is None
    assert cross_b1["change_kinds"] == ["unknown"]
    summary = cross_draft["comparison"]["delivery_summary"]
    assert summary["complete_batch_count"] == 2
    assert summary["closed_out_batch_count"] == 0
    assert summary["completed_actual_batch_count"] == 1

    # 2. 在 B1 已窗口内完工后生成新候选，再建试调：两侧同为 completed_actual 且时刻相同 -> 0.0 / unchanged。
    r_actual = worker.execute(case.accept(key="m3-inwin-cand2-run", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True))
    cand_actual = r_actual["candidates"][0]["candidate_ref"]
    same_draft = create(case, {"base": {"candidate_ref": cand_actual}}, key="m3-inwin-trial-same")
    same_b1 = next(row for row in same_draft["comparison"]["batches"] if row["batch_id"] == "B1")
    assert same_b1["before"]["delivery_source"] == same_b1["after"]["delivery_source"] == "completed_actual"
    assert same_b1["finish_delta_hours"] == 0.0
    assert same_b1["change_kinds"] == ["unchanged"]

    # 3. 撤销并更正窗口内完工时刻为 15:00，再从 cand_actual 建试调：同为 completed_actual 但实绩时刻变了 -> unknown。
    case.command(
        "report_void",
        rep["report_ref"],
        {"original_revision_ref": rep["revision_ref"], "reason": "更正窗口内完工时刻", "declared_operator": "班组长"},
    )
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T15:00:00", effective_processing_hours=3.0),
    )
    corr_draft = create(case, {"base": {"candidate_ref": cand_actual}}, key="m3-inwin-trial-corr")
    corr_b1 = next(row for row in corr_draft["comparison"]["batches"] if row["batch_id"] == "B1")
    assert corr_b1["before"]["delivery_source"] == corr_b1["after"]["delivery_source"] == "completed_actual"
    assert corr_b1["baseline_finish"] == "2026-09-09T14:00:00"
    assert corr_b1["finish"] == "2026-09-09T15:00:00"
    assert corr_b1["finish_delta_hours"] is None
    assert corr_b1["delay_delta_hours"] is None
    assert corr_b1["change_kinds"] == ["unknown"]


def test_official_trial_before_delivery_keeps_t0_schedule_and_frozen_seeds(trial_case):
    """R8 MAJOR 4：正式计划来源试调的 before 沿用 T0 计划安排与当时已固化实绩，不与 T1 建稿实绩混同。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-09' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_hours=1.0)
    case.conn.commit()

    worker = WorkbenchRunWorker(case.conn, clock=datetime.now)
    adopter = adoption_service(case.conn)
    r_v1 = worker.execute(
        case.accept(key="r8-m4-v1-run-0001", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    prev_v1 = adopter.preview(cand_v1)
    v1 = adopter.adopt(cand_v1, prev_v1["write_context"]["write_token"], "r8-m4-v1-adopt-01", INTENT)["data"]["official_plan"]

    # T1：v1 原排 B1 08:00-11:00（planned），建试调前补报 B1 窗口内 08:00-15:00 完工（completed_actual）。
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T15:00:00", effective_processing_hours=3.0),
    )

    cross = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="r8-m4-trial-v1-cross")
    cross_b1 = next(row for row in cross["comparison"]["batches"] if row["batch_id"] == "B1")
    assert cross_b1["before"]["delivery_source"] == "planned"
    assert cross_b1["baseline_finish"] == "2026-09-09T11:00:00"
    assert cross_b1["after"]["delivery_source"] == "completed_actual"
    assert cross_b1["finish"] == "2026-09-09T15:00:00"
    assert cross_b1["finish_delta_hours"] is None
    assert cross_b1["delay_delta_hours"] is None
    assert cross_b1["improvement_hours"] is None
    assert cross_b1["change_kinds"] == ["unknown"]

    # 发布含 B1 execution_seed（15:00）的 v2：从 v2 建试调，两侧同为 completed_actual 15:00 -> 0.0 / unchanged。
    r_v2 = worker.execute(
        case.accept(key="r8-m4-v2-run-0001", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_v2 = r_v2["candidates"][0]["candidate_ref"]
    prev_v2 = adopter.preview(cand_v2)
    v2 = adopter.adopt(cand_v2, prev_v2["write_context"]["write_token"], "r8-m4-v2-adopt-01", INTENT)["data"]["official_plan"]

    same_draft = create(case, {"base": {"plan_ref": v2["plan_ref"]}}, key="r8-m4-trial-v2-same")
    same_b1 = next(row for row in same_draft["comparison"]["batches"] if row["batch_id"] == "B1")
    assert same_b1["before"]["delivery_source"] == same_b1["after"]["delivery_source"] == "completed_actual"
    assert same_b1["baseline_finish"] == same_b1["finish"] == "2026-09-09T15:00:00"
    assert same_b1["finish_delta_hours"] == 0.0
    assert same_b1["change_kinds"] == ["unchanged"]

    # 次日发布 v3（B1 整批结案退出当前正式计划）后再从 v2 建试调：
    # before 保留 v2 当时固化的 completed_actual 15:00，after 为 T1 结案退出的 closed_out_actual 15:00 -> 跨源 unknown。
    r_v3 = worker.execute(
        case.accept(key="r8-m4-v3-run-0001", settings=case.settings("B2", start_date="2026-09-10"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_v3 = r_v3["candidates"][0]["candidate_ref"]
    prev_v3 = adopter.preview(cand_v3)
    adopter.adopt(cand_v3, prev_v3["write_context"]["write_token"], "r8-m4-v3-adopt-01", INTENT)
    exited_draft = create(case, {"base": {"plan_ref": v2["plan_ref"]}}, key="r8-m4-trial-v2-exited")
    exited_b1 = next(row for row in exited_draft["comparison"]["batches"] if row["batch_id"] == "B1")
    assert exited_b1["before"]["delivery_source"] == "completed_actual"
    assert exited_b1["after"]["delivery_source"] == "closed_out_actual"
    assert exited_b1["baseline_finish"] == exited_b1["finish"] == "2026-09-09T15:00:00"
    assert exited_b1["finish_delta_hours"] is None
    assert exited_b1["delay_delta_hours"] is None
    assert exited_b1["change_kinds"] == ["unknown"]
