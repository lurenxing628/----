"""Trial delivery keeps saved route facts and uses the shared due contract."""

from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import material_row_key, normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_effort import public_effort_ledger
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.gantt_current_js import run_current_js
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import withdraw_batch
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.test_material_stage_release import add_requirement
from tests.workbench.trial_adoption_support import service as trial_adoption_service
from tests.workbench.trial_support import (
    batch_command,
    change,
    changed,
    create,
    load_verified_scenario,
    official,
    read_draft,
    read_scenario,
    service,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case


def assert_current_execution_quantities(item, quantity=3):
    """同批次没排上的工序也按建草稿时的真实执行投影展示执行目标量和剩余数量。"""
    for side in ("before", "after"):
        effort = item["operation_effort"][side]
        assert effort["execution_target_quantity"] == effort["remaining_quantity"] == quantity
        assert effort["execution_quantity_basis"] == "batch"


_FINISH_CHANGE_CELL_PROGRAM = r"""
const TrialResults = h.module('TrialResults.jsx').default;
h.runtime.history = {state: null};
h.setStub('TrialViewState.js', {useView: () => ({value: {mode: 'machine', baseline: true, only_changed: false, query: '', result_tab: 'delivery'}, change: () => true, reset() {}})});
const [data, batchId] = sourceData;
const table = h.walk(h.render(TrialResults.Results, {data, onSelect() {}})).find(node => node.type === 'table' && node.props['aria-label'] === '批次交付对比');
const header = h.walk(table).filter(node => node.type === 'th').map(h.text);
const row = h.walk(table).find(node => node.type === 'tbody').children[data.impacts.findIndex(r => r.batch_id === batchId)];
return h.text(row.children[header.indexOf('完工变化')]);
"""


def finish_change_cell(draft, batch_id):
    """试调「批次对比」页签里这一批「完工变化」格的可见文字。"""
    return run_current_js(_FINISH_CHANGE_CELL_PROGRAM, [draft, batch_id])["result"]


def test_unspecified_trial_due_is_excluded_without_losing_complete_finish(trial_case):
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='9999-12-31',part_name='Saved part'")
    draft = create(case, official(case))
    updated = changed(case, draft)
    row, = updated["impacts"]
    summary = updated["comparison"]["delivery_summary"]
    assert row["due_state"] == "unspecified" and row["after"]["risk"] == "not_applicable"
    assert row["after"]["delay_hours"] is None and row["after"]["delivery_deadline_exclusive"] is None
    assert row["after"]["completion_state"] == "complete"
    assert row["old_finish_at"] == "2026-09-09T11:00:00"
    assert row["new_finish_at"] == "2026-09-09T16:00:00"
    assert row["shift_hours"] == 5
    assert row["change_kinds"] == ["later", "operation_changed"]
    assert summary["state"] == "not_applicable" and summary["excluded_due_count"] == 1
    assert summary["due_eligible_count"] == summary["due_evaluation_count"] == 0
    assert updated["comparison"]["late_count"] is None
    assert updated["comparison"]["total_delay_hours"] is None


def test_trial_route_coverage_keeps_creation_snapshot_after_current_route_grows(trial_case):
    """建稿后批次路线多了一道工序：两侧仍按建稿时的来源成员计数，当前侧不再替这批担保完工，诚实标为待核。"""
    case = trial_case
    draft = create(case)
    created, = draft["impacts"]
    assert created["after"]["schedule_complete"] is True and created["new_finish_at"] is not None
    case.operation(seq=2)
    case.conn.commit()
    reread = read_draft(case.conn, draft["draft_ref"])
    row, = reread["impacts"]
    assert row["after"]["operation_count"] == row["before"]["operation_count"] == 1
    assert row["after"]["ordinary_unscheduled_operation_count"] == 0
    assert row["after"]["completion_state"] == "unknown" and "trial_constraints_blocked" in row["after"]["issues"]
    assert row["new_finish_at"] is None and row["after"]["partial_planned_finish"] is None
    # 两侧同为计划、当前侧没有整批完工时间：页面点明缺的是当前试调一侧。
    assert finish_change_cell(reread, "B1") == "当前试调无完工数据"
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
    row, = draft["impacts"]
    assert row["due_state"] == "invalid" and row["due_issue"] == "due_date_invalid"
    assert row["after"]["risk"] == "unknown" and row["after"]["delay_hours"] is None
    assert row["before"]["schedule_complete"] is row["after"]["schedule_complete"] is True
    assert row["after"]["completion_state"] == "complete" and row["new_finish_at"] is not None
    assert "trial_constraints_blocked" not in row["after"]["issues"]
    assert draft["comparison"]["delivery_summary"]["invalid_due_count"] == 1


def test_candidate_trial_retains_explicit_material_deferral_from_run_capture(trial_case):
    case = trial_case
    second = case.operation(seq=2)
    add_requirement(case, second, [])
    accepted = case.accept(settings=case.settings(material_strategy="stage"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    ref = result["candidates"][0]["candidate_ref"]
    draft = create(case, {"base": {"candidate_ref": ref}})
    assert draft["validation"]["constraints_status"] != "blocked", draft["validation"]
    assert draft["impacts"][0]["after"]["completion_state"] == "deferred"
    adopter = adoption_service(case.conn)
    preview = adopter.preview(ref)
    assert preview["validation"]["can_adopt"] is True, preview
    adopted = adopter.adopt(ref, preview["write_context"]["write_token"], "stage-source-delivery-adopt", INTENT)["data"]
    official_draft = create(case, {"base": {"plan_ref": adopted["official_plan"]["plan_ref"]}}, key="stage-source-official-trial")
    assert official_draft["impacts"][0]["after"]["completion_state"] == "deferred"
    assert official_draft["impacts"][0]["after"]["deferred_operation_count"] == 1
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
    current = create(case, {"base": {"plan_ref": adopted["official_plan"]["plan_ref"]}}, key="stage-source-current-formal-trial")
    current_saved = written_scenario(service(case.conn), service(case.conn).save(current["draft_ref"], {"name": "Current formal material deferral"},
        current["write_context"]["write_token"], "stage-source-current-formal-save"))
    # 读已保存方案只读不写，未安排清单与范围是否完整沿用保存时的结果。
    changes = case.conn.total_changes
    assert read_scenario(case.conn, current_saved["scenario_ref"]) == current_saved
    assert case.conn.total_changes == changes
    assert {"freeze_policy", "unplanned_execution", "continuation_tails", "merged_cycles"}.isdisjoint(current_saved)
    raw = load_verified_scenario(case.conn, current_saved["scenario_ref"])
    raw_saved, raw_head, raw_rows = raw.saved, raw.head, raw.rows
    # 归档头就是公开方案去掉读取时重建的部分：任务只存保存时的执行状态与保护判定，未安排清单不存读取时补回的工时，
    # 工时账本按整数微秒存、公开时才换成小时与天；另记保存时的不重排时段、有效未排成员的执行事实与各行有效续占尾段
    # （公开结果不外泄）。
    assert public_effort_ledger(raw_saved["operation_effort"]) == current_saved["operation_effort"]
    rebuilt_on_read = {"tasks", "capacity", "change_history", "resources", "impacts", "impact_summary", "time_scope",
                       "comparison", "operation_effort"}
    expected_compact = {key: value for key, value in current_saved.items() if key not in rebuilt_on_read}
    expected_compact.update(
        tasks=[{"execution": task["execution"], "locked": task["locked"]} for task in current_saved["tasks"]],
        unplanned_operations=[{key: value for key, value in item.items() if key != "operation_effort"}
                              for item in current_saved["unplanned_operations"]],
        freeze_policy={"hold_window": None}, continuation_tails={}, merged_cycles={},
        unplanned_execution={pending["operation_ref"]: raw_head["admission"]["execution"][pending["operation_ref"]]},
    )
    assert {key: value for key, value in raw_saved.items() if key != "operation_effort"} == expected_compact
    assert raw_saved["scope_complete"] is False
    assert "time_scope" not in raw_saved and "comparison" not in raw_saved
    assert {item["operation_ref"] for item in raw_saved["unplanned_operations"]} == {pending["operation_ref"]}
    assert raw_saved["task_count"] == len(raw_saved["tasks"]) == len(raw_rows) == len(current["tasks"])
    assert len(raw_rows) + len(raw_saved["unplanned_operations"]) == current["impacts"][0]["after"]["operation_count"]
    assert raw_head["admission"]["source"]["deferred_operation_refs"] == [pending["operation_ref"]]
    assert raw_head["admission"]["source"]["retired_deferred"] == []
    preflight = trial_adoption_service(case.conn).preview(current_saved["scenario_ref"])
    assert preflight["validation"]["can_adopt"] is True, preflight
    assert preflight["task_count"] == len(raw_rows)
    # 健康的待料批次保留已排部分的预计结束；建稿后路线又多了一道工序，读回时仍按建稿快照计数，当前侧改为待核、两个时刻都清空。
    created, = draft["impacts"]
    assert created["after"]["completion_state"] == "deferred" and created["after"]["risk"] == "unknown"
    assert created["new_finish_at"] is None and created["after"]["partial_planned_finish"] is not None
    assert draft["comparison"]["delivery_summary"]["deferred_batch_count"] == 1
    case.operation(seq=3)
    case.conn.commit()
    reread = read_draft(case.conn, draft["draft_ref"])
    row, = reread["impacts"]
    assert row["before"]["operation_count"] == row["after"]["operation_count"] == 2
    assert row["after"]["deferred_operation_count"] == 1
    assert row["after"]["ordinary_unscheduled_operation_count"] == 0
    assert row["after"]["completion_state"] == "unknown" and "trial_constraints_blocked" in row["after"]["issues"]
    assert row["new_finish_at"] is None and row["after"]["partial_planned_finish"] is None
    assert reread["comparison"]["delivery_summary"]["deferred_batch_count"] == 0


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
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    draft = create(case, {"base": {"candidate_ref": result["candidates"][0]["candidate_ref"]}})
    assert {task["batch_id"] for task in draft["tasks"]} == {"B1"}
    delivery = {row["batch_id"]: row for row in draft["impacts"]}
    assert set(delivery) == {"B1", "B2"}
    assert delivery["B2"]["after"]["completion_state"] == "deferred"
    assert delivery["B2"]["after"]["scheduled_operation_count"] == 0
    assert delivery["B2"]["after"]["deferred_operation_count"] == 1
    assert delivery["B2"]["op_changed"] == 0 and delivery["B2"]["machine_change_count"] == 0
    # 把 B1 唯一的工序改到 M2 上、仍由 O1 做：O1 没有 M2 的上机资格，这一行的阻断只挡 B1 的交付，整批待料的 B2 照旧。
    blocked = changed(case, draft, machine="M2", operator="O1", key="stage-two-batch-unauthorized-change")
    assert blocked["validation"]["constraints_status"] == "blocked", blocked["validation"]
    assert {item["task_ref"] for item in blocked["validation"]["issues"] if item["severity"] == "blocker"} == {
        draft["tasks"][0]["task_ref"]}, blocked["validation"]
    deliveries = {row["batch_id"]: row for row in blocked["impacts"]}
    assert deliveries["B1"]["after"]["completion_state"] == "unknown"
    assert deliveries["B1"]["new_finish_at"] is None and deliveries["B1"]["after"]["partial_planned_finish"] is None
    assert deliveries["B2"]["after"]["completion_state"] == "deferred"
    ref = result["candidates"][0]["candidate_ref"]
    adopter = adoption_service(case.conn)
    preview = adopter.preview(ref)
    adopted = adopter.adopt(ref, preview["write_context"]["write_token"], "stage-two-batch-delivery-adopt", INTENT)["data"]
    formal = create(case, {"base": {"plan_ref": adopted["official_plan"]["plan_ref"]}}, key="stage-two-batch-official-trial")
    assert {task["batch_id"] for task in formal["tasks"]} == {"B1"}
    assert {row["batch_id"]: row["after"]["completion_state"] for row in formal["impacts"]} == {"B1": "complete", "B2": "deferred"}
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
    saved = written_scenario(service(case.conn), service(case.conn).save(formal["draft_ref"], {"name": "Deferred batch execution scope"},
        formal["write_context"]["write_token"], "stage-two-batch-official-save"))
    # 整批待料的 B2 一道已排任务都没有：两种来源的未安排行都从这道工序自己的上下文交批次号与工序名，草稿与保存后读回同形。
    for value in (draft, formal, saved):
        pending, = value["unplanned_operations"]
        assert (pending["batch_id"], pending["process_label"]) == ("B2", "Turning")
    assert len({frozenset(value["unplanned_operations"][0]) for value in (formal, saved)}) == 1
    run_current_js(r"""
const TrialExport = h.module('TrialExport.js').default, TrialResults = h.module('TrialResults.jsx').default;
h.runtime.history = {state: null};
const table = output => output.text.trim().split('\r\n').map(row => row.split(',').map(cell => cell.replace(/^\uFEFF/, '').replace(/^"|"$/g, '')));
for (const data of sourceData) {
  const pending = data.unplanned_operations[0], csv = table(TrialExport.preparation(data)), column = name => csv[0].indexOf(name);
  // 准备需求两侧都写这道未安排工序的批次号与工序名，未排的任务编号留空。
  assert.deepEqual(csv.slice(1).filter(row => row[column('工序编号')] === pending.operation_ref).map(row => ['安排侧', '批次', '工序', '任务编号'].map(name => row[column(name)])),
    [['原安排', 'B2', 'Turning', ''], ['当前试调', 'B2', 'Turning', '']]);
  // 页面未安排工序列表的工序格在工序顺序下写“批次号 · 工序名”。
  h.setStub('TrialViewState.js', {useView: () => ({value: {mode: 'machine', baseline: true, only_changed: false, query: '', result_tab: 'unplanned'}, change: () => true, reset() {}})});
  const list = h.walk(h.render(TrialResults.Results, {data, onSelect() {}})).find(node => node.type === 'table' && node.props['aria-label'] === '未安排工序');
  assert.equal(h.text(h.walk(list).find(node => node.type === 'tbody').children[0].children[0]), pending.sequence + 'B2 · Turning');
  // 批次交付对比：有甘特可绘工序的 B1 渲染批次定位按钮，整批待料（0 可绘工序）的 B2 不渲染无效定位按钮。
  h.setStub('TrialViewState.js', {useView: () => ({value: {mode: 'machine', baseline: true, only_changed: false, query: '', result_tab: 'delivery'}, change: () => true, reset() {}})});
  const deliveryTable = h.walk(h.render(TrialResults.Results, {data, onSelect() {}, onFocusGantt() {}})).find(node => node.type === 'table' && node.props['aria-label'] === '批次交付对比');
  const deliveryHeader = h.walk(deliveryTable).filter(node => node.type === 'th').map(h.text);
  const batchCol = deliveryHeader.indexOf('批次 / 零件');
  const deliveryRows = h.walk(deliveryTable).find(node => node.type === 'tbody').children;
  const cellFor = batchId => deliveryRows[data.impacts.findIndex(r => r.batch_id === batchId)].children[batchCol];
  assert(h.walk(cellFor('B1')).some(node => node.type === 'button'), 'B1 有可绘工序，应渲染批次定位按钮');
  assert(!h.walk(cellFor('B2')).some(node => node.type === 'button'), '整批待料无甘特可绘工序的 B2 不渲染无效批次定位按钮');
}
return {unplanned_identity: true};
""", [draft, formal, saved])
    adopter = trial_adoption_service(case.conn)
    # 待料批次的执行投影进了建草稿快照；数据没变时采用复核照常通过。
    assert adopter.preview(saved["scenario_ref"])["validation"]["can_adopt"] is True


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
  const tree = TrialDetails({ data, selected: task.task_ref, commands: {}, onSelect() {}, onRecheck() {},
    guardOwner: 'trial', inspectFocus: { current: null }, onCollapse() {} });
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
    row, = draft["impacts"]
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
    # 自制工序的原工时依据是有效加工工时（trial/effort.py original_duration），详情只显示中文叫法。
    assert {value["basis"] for value in shown.values()} == {"原工时依据：有效加工工时"}


def test_trial_delivery_delta_marks_closed_out_report_correction_as_unknown(trial_case):
    """MAJOR 3a：已结案批次在原候选之后发生报工更正改变实绩时刻时，试调差值置为 unknown，不伪装成排程推迟或改善。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", unit_us=3_600_000_000)
    case.conn.commit()

    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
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
    same_b1 = next(row for row in same_draft["impacts"] if row["batch_id"] == "B1")
    assert same_b1["before"]["delivery_source"] == same_b1["after"]["delivery_source"] == "closed_out_actual"
    assert same_b1["shift_hours"] == 0.0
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
    corr_b1 = next(row for row in corrected_draft["impacts"] if row["batch_id"] == "B1")
    assert corr_b1["before"]["delivery_source"] == corr_b1["after"]["delivery_source"] == "closed_out_actual"
    assert corr_b1["old_finish_at"] == "2026-09-09T10:00:00"
    assert corr_b1["new_finish_at"] == "2026-09-09T12:00:00"
    assert corr_b1["shift_hours"] is None
    assert corr_b1["delay_delta_hours"] is None
    assert corr_b1["change_kinds"] == ["unknown"]


def test_trial_delivery_marks_in_window_completed_batch_as_completed_actual(trial_case):
    """MAJOR 3b：窗口内留在计划中的整批实绩固定批次标为 completed_actual（计入 complete_batch_count），跨来源及实绩更正均不可比、交付差值待确认。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-09' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=3_600_000_000)
    case.conn.commit()

    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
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

    # 1. 从原未完工候选建试调：before 为 planned，after 为 completed_actual -> 跨来源不可比，变化只记工序调整；仍计入 complete_batch_count。
    cross_draft = create(case, {"base": {"candidate_ref": cand_planned}}, key="m3-inwin-trial-cross")
    cross_b1 = next(row for row in cross_draft["impacts"] if row["batch_id"] == "B1")
    assert cross_b1["before"]["delivery_source"] == "planned"
    assert cross_b1["after"]["delivery_source"] == "completed_actual"
    assert cross_b1["new_finish_at"] == "2026-09-09T14:00:00"
    assert cross_b1["shift_hours"] is None
    assert cross_b1["delay_delta_hours"] is None
    assert cross_b1["comparable"] is False and cross_b1["change_kinds"] == ["operation_changed"]
    # 原侧计划、当前侧实绩：页面写交付依据不同，不把不可比说成暂无数据；下方照旧列出工序调整道数。
    assert finish_change_cell(cross_draft, "B1") == "交付依据或实绩时间不同调整 1/1 道"
    summary = cross_draft["comparison"]["delivery_summary"]
    assert summary["complete_batch_count"] == 2
    assert summary["closed_out_batch_count"] == 0
    assert summary["completed_actual_batch_count"] == 1

    # 2. 在 B1 已窗口内完工后生成新候选，再建试调：两侧同为 completed_actual 且时刻相同 -> 0.0 / unchanged。
    r_actual = worker.execute(case.accept(key="m3-inwin-cand2-run", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True))
    cand_actual = r_actual["candidates"][0]["candidate_ref"]
    same_draft = create(case, {"base": {"candidate_ref": cand_actual}}, key="m3-inwin-trial-same")
    same_b1 = next(row for row in same_draft["impacts"] if row["batch_id"] == "B1")
    assert same_b1["before"]["delivery_source"] == same_b1["after"]["delivery_source"] == "completed_actual"
    assert same_b1["shift_hours"] == 0.0
    assert same_b1["change_kinds"] == ["unchanged"]

    # 3. 撤销并更正窗口内完工时刻为 15:00，再从 cand_actual 建试调：同为 completed_actual 但实绩时刻变了 -> 不可比，变化只记工序调整。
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
    corr_b1 = next(row for row in corr_draft["impacts"] if row["batch_id"] == "B1")
    assert corr_b1["before"]["delivery_source"] == corr_b1["after"]["delivery_source"] == "completed_actual"
    assert corr_b1["old_finish_at"] == "2026-09-09T14:00:00"
    assert corr_b1["new_finish_at"] == "2026-09-09T15:00:00"
    assert corr_b1["shift_hours"] is None
    assert corr_b1["delay_delta_hours"] is None
    assert corr_b1["comparable"] is False and corr_b1["change_kinds"] == ["operation_changed"]


def test_official_trial_before_delivery_keeps_t0_schedule_and_frozen_seeds(trial_case):
    """R8 MAJOR 4：正式计划来源试调的 before 沿用 T0 计划安排与当时已固化实绩，不与 T1 建稿实绩混同。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-09' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=3_600_000_000)
    case.conn.commit()

    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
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
    cross_b1 = next(row for row in cross["impacts"] if row["batch_id"] == "B1")
    assert cross_b1["before"]["delivery_source"] == "planned"
    assert cross_b1["old_finish_at"] == "2026-09-09T11:00:00"
    assert cross_b1["after"]["delivery_source"] == "completed_actual"
    assert cross_b1["new_finish_at"] == "2026-09-09T15:00:00"
    assert cross_b1["shift_hours"] is None
    assert cross_b1["delay_delta_hours"] is None
    assert cross_b1["comparable"] is False and cross_b1["change_kinds"] == ["operation_changed"]

    # 发布含 B1 execution_seed（15:00）的 v2：从 v2 建试调，两侧同为 completed_actual 15:00 -> 0.0 / unchanged。
    r_v2 = worker.execute(
        case.accept(key="r8-m4-v2-run-0001", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_v2 = r_v2["candidates"][0]["candidate_ref"]
    prev_v2 = adopter.preview(cand_v2)
    v2 = adopter.adopt(cand_v2, prev_v2["write_context"]["write_token"], "r8-m4-v2-adopt-01", INTENT)["data"]["official_plan"]

    same_draft = create(case, {"base": {"plan_ref": v2["plan_ref"]}}, key="r8-m4-trial-v2-same")
    same_b1 = next(row for row in same_draft["impacts"] if row["batch_id"] == "B1")
    assert same_b1["before"]["delivery_source"] == same_b1["after"]["delivery_source"] == "completed_actual"
    assert same_b1["old_finish_at"] == same_b1["new_finish_at"] == "2026-09-09T15:00:00"
    assert same_b1["shift_hours"] == 0.0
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
    exited_b1 = next(row for row in exited_draft["impacts"] if row["batch_id"] == "B1")
    assert exited_b1["before"]["delivery_source"] == "completed_actual"
    assert exited_b1["after"]["delivery_source"] == "closed_out_actual"
    assert exited_b1["old_finish_at"] == exited_b1["new_finish_at"] == "2026-09-09T15:00:00"
    assert exited_b1["shift_hours"] is None
    assert exited_b1["delay_delta_hours"] is None
    assert exited_b1["change_kinds"] == ["unknown"]


@pytest.mark.parametrize("when", ["before_draft", "after_draft"])
@pytest.mark.parametrize("edit", ["quantity", "unit_hours"])
def test_changed_batch_work_leaves_only_its_current_delivery_unknown(trial_case, when, edit):
    """候选之后改了普通批次 B1 的数量（3 → 15）或单件工时（1 → 5）：建稿前改与建稿后改一样，原侧（before）保留候选的
    原测算，准备工时保留原安排（retained），当前侧只把 B1 标成待核（unknown / trial_constraints_blocked），工作没变的
    兄弟批次 B2 照常按期。"""
    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=3_600_000_000)
    case.conn.commit()
    ref = _candidate_ref(case, "work-change-cand-run", "B1", "B2")

    def change_work():
        if edit == "quantity":
            batch_command(case, "B1", quantity=15)
        else:
            case.conn.execute("UPDATE BatchOperations SET unit_us=18000000000 WHERE id=?", (case.op_id,))
            case.conn.commit()

    if when == "before_draft":
        change_work()
    draft = create(case, {"base": {"candidate_ref": ref}}, key="work-change-trial-create")
    if when == "after_draft":
        change_work()
        draft = read_draft(case.conn, draft["draft_ref"])
    deliveries = {row["batch_id"]: row for row in draft["impacts"]}
    b1, b2 = deliveries["B1"], deliveries["B2"]
    assert b1["old_finish_at"] == b1["before"]["planned_finish"] == "2026-09-09T11:00:00", b1
    assert "trial_constraints_blocked" in b1["after"]["issues"], b1["after"]
    assert b1["after"]["completion_state"] == "unknown" and b1["change_kinds"] == ["unknown"], b1
    assert "trial_constraints_blocked" not in b2["after"]["issues"], b2["after"]
    assert b2["after"]["risk"] == "on_time", b2
    assert b2["new_finish_at"] == b2["old_finish_at"], b2
    assert set(draft["comparison"]["preparation_common"]["coverage"]["after"]["retained"]) == {
        task["operation_ref"] for task in draft["tasks"]}


def test_whole_batch_completed_actuals_keep_their_finish_after_a_priority_change(trial_case):
    """B1 在 09-09 14:00 报齐完工，留在计划里按完工实绩固定；之后建稿前、建稿后各改一次它的优先级：整批完工时刻是现场
    仍然成立的历史实绩，当前侧照常按 14:00 实绩完工交付，不标待核。"""
    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=3_600_000_000)
    case.conn.commit()
    adopter = adoption_service(case.conn)
    planned = _candidate_ref(case, "actual-priority-v1-run", "B1", "B2")
    preview = adopter.preview(planned)
    v1 = adopter.adopt(planned, preview["write_context"]["write_token"], "actual-priority-v1-adopt", INTENT)["data"][
        "official_plan"]
    case.command("create", case.task(v1["version"], case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T14:00:00", effective_processing_hours=3.0))
    actual = _candidate_ref(case, "actual-priority-run", "B1", "B2")
    batch_command(case, "B1", priority="urgent")
    draft = create(case, {"base": {"candidate_ref": actual}}, key="actual-priority-trial")
    batch_command(case, "B1", priority="critical")
    for data in (draft, read_draft(case.conn, draft["draft_ref"])):
        b1 = next(row for row in data["impacts"] if row["batch_id"] == "B1")
        assert b1["after"]["delivery_source"] == "completed_actual", b1["after"]
        assert b1["new_finish_at"] == "2026-09-09T14:00:00", b1
        assert "trial_constraints_blocked" not in b1["after"]["issues"], b1["after"]


def _adopted_plan(case, key, *batch_ids, start_date="2026-09-09"):
    """排产 ``batch_ids`` 并把候选采用为正式计划；返回这版正式计划。"""
    adopter = adoption_service(case.conn)
    candidate_ref = _candidate_ref(case, key, *batch_ids, start_date=start_date)
    checked = adopter.preview(candidate_ref)
    return adopter.adopt(candidate_ref, checked["write_context"]["write_token"], key + "-adopt", INTENT)["data"]["official_plan"]


def _candidate_ref(case, key, *batch_ids, start_date="2026-09-09"):
    accepted = case.accept(key=key + "-run", settings=case.settings(*batch_ids, start_date=start_date))
    return WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True))["candidates"][0]["candidate_ref"]


def _batches(data):
    return {row["batch_id"]: row for row in data["impacts"]}


def _steel_on_b1(case, op_id, available, *, row_key=None):
    """经公开批次物料服务给 B1 的工序 ``op_id`` 登记（``row_key`` 为空）或改写一条 3 件钢材需求，现有 ``available`` 件。"""
    batch_ref = case.ref("batch", "B1")
    operation_ref = case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
                                      (str(op_id),)).fetchone()[0]
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({
            "removed_keys": [], "rows": [{"row_key": row_key, "material_ref": case.ref("material", "STEEL"),
                                          "required_quantity": 3, "available_quantity": available,
                                          "operation_ref": operation_ref, "arrivals": []}]}))


_UNDONE_COMPLETION_PROGRAM = r"""
const TrialExport = h.module('TrialExport.js').default, TrialDetails = h.module('TrialDetails.jsx').TrialDetails;
const TrialEditSession = h.module('TrialEditSession.js');
const TrialDetailHost = ({ basis, ...props }) => {
  const writeState = TrialEditSession.useDraftWriteState({ basis, data: props.data, commands: props.commands });
  const editSession = TrialEditSession.useTrialEditSession({ data: props.data, commands: props.commands, guardOwner: props.guardOwner, writeState });
  return h.runtime.React.createElement(TrialDetails, { ...props, editSession });
};
const table = output => output.text.trim().split('\r\n').map(row => row.split(',').map(cell => cell.replace(/^\uFEFF/, '').replace(/^"|"$/g, '')));
for (const data of sourceData) {
  const csv = table(TrialExport.csv(data)), column = name => csv[0].indexOf(name);
  const b1 = csv.slice(1).find(row => row[column('批次')] === 'B1');
  // 导出与页面同一份交付：当前侧既没有完工时刻，也没有已安排部分的预计结束。
  assert.equal(b1[column('试调预计完工 / 报工确认完工')], '');
  assert.equal(b1[column('试调已安排部分预计完工')], '');
  const task = data.tasks.find(item => item.batch_id === 'B1');
  // 写入依据照常可用：读回的草稿带着新签的写票，已保存方案没有写入上下文；这里只看工序详情的时间叫法。
  const tree = h.render(TrialDetailHost, {data, selected: task.task_ref, commands: {}, basis: {usable: () => true}, onSelect() {},
    onRecheck() {}, guardOwner: 'undone-completion', inspectFocus: {current: null}, onCollapse() {}});
  // 建稿时的完工实绩锚已与报工不符：不再提示“按实际开完工时间固定”，时间按原安排叫预计，不说成实际完工。
  assert(!h.text(tree).includes(task.execution_anchor.message), h.text(tree));
  const facts = h.text(h.walk(tree).find(node => node.type === 'dl' && h.text(node).includes('当前设备')));
  assert(facts.includes('预计开工') && facts.includes('预计完工') && !facts.includes('实际'), facts);
}
return {undone_completion: true};
"""


@pytest.mark.parametrize("undo", ["void", "short"])
def test_undone_only_completion_leaves_the_current_delivery_vouching_no_time(trial_case, undo):
    """B1 唯一一道工序在窗口内报齐完工，从之后的候选建稿时当前侧按实绩交付 B1。建稿后这条唯一的完工报工被撤销
    （void）或更正成不足量（short）：当前侧不再替 B1 担保任何时刻——完工与已安排部分的预计结束都清空、交付依据回到计划、
    实绩批次计数归零，保存、读回与导出同一口径，工序详情不再把建稿时的实绩时刻说成实际完工；健康的 B2 照旧。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-09' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=3_600_000_000)
    case.conn.commit()
    v1 = _adopted_plan(case, "undone-" + undo + "-v1", "B1", "B2")
    report = case.command("create", case.task(v1["version"], case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T14:00:00", effective_processing_hours=3.0,
    ))["data"]["rows"][0]
    draft = create(case, {"base": {"candidate_ref": _candidate_ref(case, "undone-" + undo + "-actual", "B1", "B2")}},
                   key="undone-" + undo + "-create")
    created = _batches(draft)["B1"]
    assert created["after"]["delivery_source"] == "completed_actual" and created["new_finish_at"] == "2026-09-09T14:00:00"
    assert draft["comparison"]["delivery_summary"]["completed_actual_batch_count"] == 1
    if undo == "void":
        outcome = case.command("report_void", report["report_ref"], {
            "original_revision_ref": report["revision_ref"], "reason": "误报撤销", "declared_operator": "班组长"})
    else:
        outcome = case.command("correct", report["report_ref"], {
            "original_revision_ref": report["revision_ref"], "completed_quantity": 2, "reason": "实际只完成 2 件"})
    assert outcome["result"] == "committed", outcome
    reread = read_draft(case.conn, draft["draft_ref"])
    b1_task = next(task for task in reread["tasks"] if task["batch_id"] == "B1")
    assert "scenario_execution_anchor_outdated" in {item["code"] for item in b1_task["issues"]}
    saved = written_scenario(service(case.conn), service(case.conn).save(reread["draft_ref"], {"name": "Undone completion " + undo},
                                    reread["write_context"]["write_token"], "undone-" + undo + "-save"))
    for data in (reread, saved):
        b1, b2 = _batches(data)["B1"], _batches(data)["B2"]
        assert b1["after"]["delivery_source"] == "planned" and b1["after"]["completion_state"] == "unknown"
        assert "trial_constraints_blocked" in b1["after"]["issues"]
        assert b1["new_finish_at"] is None and b1["after"]["partial_planned_finish"] is None
        assert b2["new_finish_at"] is not None and "trial_constraints_blocked" not in b2["after"]["issues"]
        summary = data["comparison"]["delivery_summary"]
        assert summary["completed_actual_batch_count"] == summary["closed_out_batch_count"] == 0
    run_current_js(_UNDONE_COMPLETION_PROGRAM, [reread, saved])


def test_planned_estimate_superseded_by_same_slot_actuals_is_no_longer_vouched_for(trial_case):
    """建稿时 B1 还没报工，当前侧按原安排测算 11:00 完工。建稿后 B1 恰好按原时段、原设备人员报齐完工：草稿里没有任何
    一行被拦，但旧草稿的计划测算已被实绩取代，当前侧标为待核；重新建稿则按实绩交付。"""
    case = trial_case
    base = official(case)
    draft = create(case, base, key="superseded-create")
    created, = draft["impacts"]
    assert created["after"]["delivery_source"] == "planned" and created["new_finish_at"] == "2026-09-09T11:00:00"
    outcome = case.command("create", case.task(1, case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=3.0))
    assert outcome["result"] == "committed", outcome
    reread = read_draft(case.conn, draft["draft_ref"])
    assert not [item for item in reread["validation"]["issues"] if "task_ref" in item], reread["validation"]
    row, = reread["impacts"]
    assert row["after"]["delivery_source"] == "planned" and row["after"]["completion_state"] == "unknown"
    assert "trial_constraints_blocked" in row["after"]["issues"]
    assert row["new_finish_at"] is None and row["after"]["partial_planned_finish"] is None
    fresh = create(case, base, key="superseded-recreate")
    row, = fresh["impacts"]
    assert row["after"]["delivery_source"] == "completed_actual" and row["new_finish_at"] == "2026-09-09T11:00:00"


def test_completed_actuals_moved_to_other_resources_at_the_same_finish_keep_the_batch_finish(trial_case):
    """B1（标准 3 小时，用 3 件钢材）在 09-09 08:00 至 10:00 由 M1/O1 报齐完工，钢材随之领用清零。之后同刻把实际设备
    人员更正为 M3/O3、完工时刻不变：从 v1 正式计划建的草稿（B1 有试调行、按完工实绩锚固定）与从起日 09-10 的候选建的
    草稿（B1 已整批结案、没有试调行）都照旧按 10:00 交付 B1。有行的那份不拿 2 小时实绩去对 3 小时标准工时报假的工时
    冲突，也不对已做完的工序再查钢材齐套，但原锚已与报工不符，照常拦住改这一行与正式采用。"""
    case = trial_case
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=3_600_000_000)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    _steel_on_b1(case, case.op_id, 3)
    v1 = _adopted_plan(case, "moved-actuals-v1", "B1", "B2")
    report = case.command("create", case.task(v1["version"], case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2.0,
    ))["data"]["rows"][0]
    _steel_on_b1(case, case.op_id, 0, row_key=material_row_key(case.ref("batch", "B1"), 1))
    later = _candidate_ref(case, "moved-actuals-later", "B1", "B2", start_date="2026-09-10")
    drafts = {"official": create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="moved-actuals-official"),
              "candidate": create(case, {"base": {"candidate_ref": later}}, key="moved-actuals-candidate")}
    sources = {"official": "completed_actual", "candidate": "closed_out_actual"}
    assert [task["batch_id"] for task in drafts["candidate"]["tasks"]] == ["B2"]
    for name, draft in drafts.items():
        assert _batches(draft)["B1"]["after"]["delivery_source"] == sources[name]
        assert _batches(draft)["B1"]["new_finish_at"] == "2026-09-09T10:00:00"
    outcome = case.command("correct", report["report_ref"], {
        "original_revision_ref": report["revision_ref"], "actual_machine_ref": case.ref("machine", "M3"),
        "actual_operator_ref": case.ref("operator", "O3"), "reason": "实际在 M3 上由 O3 完成"})
    assert outcome["result"] == "committed", outcome
    reread = {name: read_draft(case.conn, draft["draft_ref"]) for name, draft in drafts.items()}
    for name, data in reread.items():
        b1 = _batches(data)["B1"]
        assert b1["after"]["delivery_source"] == sources[name] and b1["new_finish_at"] == "2026-09-09T10:00:00", b1
        assert "trial_constraints_blocked" not in b1["after"]["issues"]
        assert not {item["code"] for item in data["validation"]["issues"]} & {
            "calendar_duration_conflict", "material_not_ready", "before_material_date"}, data["validation"]
    official_read = reread["official"]
    index, task = next((i, item) for i, item in enumerate(official_read["tasks"]) if item["batch_id"] == "B1")
    assert task["edit_context"]["blocked_reasons"][0]["code"] == "scenario_execution_anchor_outdated"
    with pytest.raises(WorkbenchCommandRejected) as caught:
        change(case, official_read, task=index, start="2026-09-09T13:00:00", machine="M1", operator="O1",
               key="moved-actuals-edit")
    assert caught.value.code == "scenario_execution_anchor_outdated"
    saved = service(case.conn).save(official_read["draft_ref"], {"name": "Moved actuals"},
                                    official_read["write_context"]["write_token"], "moved-actuals-save")["data"]
    checked = trial_adoption_service(case.conn).preview(saved["scenario_ref"])["validation"]
    assert checked["can_adopt"] is False
    assert "scenario_execution_anchor_outdated" in {item["code"] for item in checked["issues"]}


def _priorities(data, batch_id):
    """``batch_id`` 的工序详情与影响账单各自显示的优先级。"""
    tasks = {task["priority"] for task in data["tasks"] if task["batch_id"] == batch_id}
    bill, = (row for row in data["impacts"] if row["batch_id"] == batch_id)
    return tasks, bill["priority"]


def test_participating_batch_made_urgent_after_its_candidate_shows_urgent_in_detail_and_bill(trial_case):
    """候选排出 B1、B2 后、建稿前把参与批次 B1 改成紧急：B1 按建稿时的批次头显示，草稿、重读与保存后方案重开里
    工序详情与影响账单的优先级都是 urgent；兄弟批次 B2 仍是 normal。"""
    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=3_600_000_000)
    case.conn.commit()
    ref = _candidate_ref(case, "urgent-participant", "B1", "B2")
    batch_command(case, "B1", priority="urgent")
    draft = create(case, {"base": {"candidate_ref": ref}}, key="urgent-participant-create")
    saved = written_scenario(service(case.conn), service(case.conn).save(draft["draft_ref"], {"name": "Urgent participant"},
                                    draft["write_context"]["write_token"], "urgent-participant-save"))
    for data in (draft, saved):
        assert _priorities(data, "B1") == ({"urgent"}, "urgent"), data["impacts"]
        assert _priorities(data, "B2") == ({"normal"}, "normal"), data["impacts"]


def test_withdrawn_reference_batch_made_urgent_keeps_its_source_priority_in_detail_and_bill(trial_case):
    """正式版 v1 排了 B1、B2；建稿前把 B2 撤出当前正式计划、再改成紧急，之后又改成特急：从 v1 建稿时 B2 已退出本次试调，
    只作对照，草稿、重读与保存后方案重开里它的工序详情与原安排账单都按 v1 冻结的批次头显示 normal。"""
    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=3_600_000_000)
    case.conn.commit()
    v1 = _adopted_plan(case, "withdrawn-reference", "B1", "B2")
    withdraw_batch(case.conn, "B2")
    batch_command(case, "B2", priority="urgent")
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="withdrawn-reference-create")
    batch_command(case, "B2", priority="critical")
    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(reread["draft_ref"], {"name": "Withdrawn reference"},
                                    reread["write_context"]["write_token"], "withdrawn-reference-save"))
    for data in (draft, reread, saved):
        bill, = (row for row in data["impacts"] if row["batch_id"] == "B2")
        assert bill["membership_state"] == "reference_only" and bill["after"] is None, bill
        assert _priorities(data, "B2") == ({"normal"}, "normal"), data["impacts"]


_TINY_SHIFT_TRIAL_PROGRAM = r"""
const TrialResults = h.module('TrialResults.jsx').default, TrialExport = h.module('TrialExport.js').default;
h.runtime.history = {state: null};
let activeTab = 'delivery';
h.setStub('TrialViewState.js', {useView: () => ({value: {mode: 'machine', baseline: true, only_changed: false, query: '', result_tab: activeTab}, change: () => true, reset() {}})});
const table = output => output.text.trim().split('\r\n').map(row => row.split(',').map(cell => cell.replace(/^\uFEFF/, '').replace(/^"|"$/g, '')));
const renderTabTable = (data, tab, ariaLabel) => {
  activeTab = tab;
  return h.walk(h.render(TrialResults.Results, {data, onSelect() {}})).find(node => node.type === 'table' && node.props['aria-label'] === ariaLabel);
};
return sourceData.map(data => {
  const rendered = renderTabTable(data, 'delivery', '批次交付对比');
  const header = h.walk(rendered).filter(node => node.type === 'th').map(h.text);
  const cell = h.walk(rendered).find(node => node.type === 'tbody').children[0].children[header.indexOf('完工变化')];
  const historyTable = renderTabTable(data, 'history', '调整记录');
  const historyHeader = h.walk(historyTable).filter(node => node.type === 'th').map(h.text);
  const historyCells = h.walk(historyTable).find(node => node.type === 'tbody').children[0].children;
  const tasksTable = renderTabTable(data, 'tasks', '全部工序安排');
  const tasksHeader = h.walk(tasksTable).filter(node => node.type === 'th').map(h.text);
  const tasksCells = h.walk(tasksTable).find(node => node.type === 'tbody').children[0].children;
  const csv = table(TrialExport.csv(data));
  return {
    change_text: h.text(cell.children[0]),
    cell_text: h.text(cell),
    history_before: h.text(historyCells[historyHeader.indexOf('调整前')]),
    history_after: h.text(historyCells[historyHeader.indexOf('调整后')]),
    tasks_start: h.text(tasksCells[tasksHeader.indexOf('预计开工')]),
    csv_improvement: csv[1][csv[0].indexOf('预计完工提前（小时，负数为延后）')],
  };
});
"""


def test_trial_ten_second_delay_shows_sub_hundredth_and_keeps_raw_csv_delta(trial_case):
    """R20-A4 / R21-A5：试调把开工延后 10 秒，草稿与保存重开后的「完工变化」显示「延后不到 0.01 小时」，调整记录与全部工序安排清晰保留秒级时间，导出 CSV 保留原始非零差值。"""
    case = trial_case
    draft = create(case, official(case), key="tiny-10s-create-01")
    updated = changed(case, draft, start="2026-09-09T08:00:10", key="tiny-10s-shift-01")
    saved = service(case.conn).save(
        updated["draft_ref"],
        {"name": "Tiny 10s shift"},
        updated["write_context"]["write_token"],
        "tiny-10s-save-01",
    )["data"]
    reopened = read_scenario(case.conn, saved["scenario_ref"])
    for data in (updated, reopened):
        row, = data["impacts"]
        assert 0 < row["shift_hours"] < 0.005, row
    checks = run_current_js(_TINY_SHIFT_TRIAL_PROGRAM, [updated, reopened])["result"]
    for data, checked in zip((updated, reopened), checks):
        row, = data["impacts"]
        assert checked["change_text"] == "延后不到 0.01 小时", checked
        assert "0.00" not in checked["cell_text"], checked
        assert "2026-09-09 08:00:00" in checked["history_before"] and "2026-09-09 08:00:10" not in checked["history_before"], checked
        assert "2026-09-09 08:00:10" in checked["history_after"] and "2026-09-09 08:00:00" not in checked["history_after"], checked
        assert checked["tasks_start"] == "2026-09-09 08:00:10", checked
        raw = float(checked["csv_improvement"])
        assert raw < 0 and raw == pytest.approx(-row["shift_hours"]), checked


_PRIORITY_BADGE_TRIAL_PROGRAM = r"""
const TrialResults = h.module('TrialResults.jsx').default;
h.runtime.history = {state: null};
h.setStub('TrialViewState.js', {useView: () => ({value: {mode: 'machine', baseline: true, only_changed: false, query: '', result_tab: 'delivery'}, change: () => true, reset() {}})});
const table = h.walk(h.render(TrialResults.Results, {data: sourceData, onSelect() {}})).find(node => node.type === 'table' && node.props['aria-label'] === '批次交付对比');
const header = h.walk(table).filter(node => node.type === 'th').map(h.text);
const tierIndex = header.indexOf('影响档位');
const tbody = h.walk(table).find(node => node.type === 'tbody');
return Object.fromEntries(sourceData.impacts.map((row, idx) => [row.batch_id, h.text(tbody.children[idx].children[tierIndex])]));
"""


def test_trial_results_renders_three_value_priority_without_is_rush(trial_case):
    """V53 删 is_rush 后，试调结果直接按三值 priority 区分特急、急件与普通件。"""
    case = trial_case
    case.batch("B2", priority="urgent", due_date="2026-09-25")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=3_600_000_000)
    case.batch("B3", priority="critical", due_date="2026-09-25")
    case.operation("B3", machine_id="M2", operator_id="O2", unit_us=3_600_000_000)
    case.conn.commit()
    ref = _candidate_ref(case, "trial-priority-3val", "B1", "B2", "B3")
    draft = create(case, {"base": {"candidate_ref": ref}}, key="trial-priority-3val-draft")
    assert all("is_rush" not in row for row in draft["impacts"])
    assert {row["batch_id"]: row["priority"] for row in draft["impacts"]} == {
        "B1": "normal", "B2": "urgent", "B3": "critical",
    }
    cells = run_current_js(_PRIORITY_BADGE_TRIAL_PROGRAM, draft)["result"]
    assert "特急" in cells["B3"] and "急件" not in cells["B3"], cells
    assert "急件" in cells["B2"] and "特急" not in cells["B2"], cells
    assert "急件" not in cells["B1"] and "特急" not in cells["B1"], cells


def test_r7_a2_ready_check_off_trial_delivery_and_saved_scenario_ignore_ready_status_change(trial_case):
    """R7-A2 端到端：关闭齐套检查（ready_check=False）下，候选根与正式计划根试调草稿通过公开批次接口把 ready_status
    从 yes 改为 no 后，草稿交付仍为 complete（未知批次数 0），保存方案回读的影响账单与交付同样保持一致。"""
    case = trial_case
    accepted = case.accept(
        key="r7-a2-ready-off-run-01",
        settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-12", ready_check=False),
    )
    run_result = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0), solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run_result is not None and run_result["state"] == "complete", run_result
    cand_ref = run_result["candidates"][0]["candidate_ref"]

    adopter = adoption_service(case.conn)
    preview = adopter.preview(cand_ref)
    official_plan = adopter.adopt(
        cand_ref,
        preview["write_context"]["write_token"],
        "r7-a2-ready-off-adopt-01",
        INTENT,
    )["data"]["official_plan"]

    cand_draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="r7-a2-cand-draft-01")
    plan_draft = create(case, {"base": {"plan_ref": official_plan["plan_ref"]}}, key="r7-a2-plan-draft-01")

    batch_command(case, "B1", ready_status="no")

    for tag, draft in (("candidate", cand_draft), ("official_plan", plan_draft)):
        reread = read_draft(case.conn, draft["draft_ref"])
        row, = reread["impacts"]
        assert row["after"]["completion_state"] == "complete", (tag, row)
        assert "trial_constraints_blocked" not in row["after"]["issues"], (tag, row)
        assert reread["comparison"]["delivery_summary"]["state"] == "complete", (tag, reread["comparison"])
        assert reread["comparison"]["delivery_summary"]["unknown_count"] == 0, (tag, reread["comparison"])
        assert reread["validation"]["constraints_status"] == "valid", (tag, reread["validation"])

        saved = written_scenario(service(case.conn), service(case.conn).save(
            reread["draft_ref"],
            {"name": f"R7-A2-{tag}"},
            reread["write_context"]["write_token"],
            f"r7-a2-save-{tag}-01",
        ))
        saved_row, = saved["impacts"]
        assert saved_row["after"]["completion_state"] == "complete", (tag, saved_row)
        assert saved_row["new_finish_at"] == row["new_finish_at"], (tag, saved_row)
        assert saved["comparison"]["delivery_summary"]["state"] == "complete", (tag, saved["comparison"])
        assert saved["comparison"]["delivery_summary"]["unknown_count"] == 0, (tag, saved["comparison"])
