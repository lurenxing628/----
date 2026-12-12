'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const { routeFetch, file, browser, loadTransport } = require('./route_fetch.cjs');
const root = path.resolve(__dirname, '../..'), app = path.join(root, 'frontend/workbench/app');
const ref = n => n.toString(16).padStart(48, '0'), run = ref(1), chosen = ref(2), baseline = ref(3), plan = ref(4), batch = ref(5), machine = ref(6), token = 's'.repeat(32);
const start = '2026-12-01T08:00:00', end = '2026-12-08T08:00:00', clone = value => JSON.parse(JSON.stringify(value));
const h = (type, props, ...children) => ({ type, props: props || {}, children: children.flat(Infinity).filter(value => value != null && value !== false) });
const nodes = node => !node || typeof node !== 'object' ? [] : [node, ...node.children.flatMap(nodes)];
const text = node => node == null ? '' : typeof node !== 'object' ? String(node) : node.children.map(text).join(' ');
const visibleText = node => node == null ? '' : typeof node !== 'object' ? String(node) : node.type === 'details' && !node.props.open ? visibleText(node.children.find(child => child && child.type === 'summary')) : node.children.map(visibleText).join(' ');
const fieldText = (tree, label) => text(nodes(tree).find(node => node.type === 'div' && node.children.some(child => child && child.type === 'dt' && text(child) === label)).children.find(child => child && child.type === 'dd'));
function expand(node) { if (!node || typeof node !== 'object') return node; if (typeof node.type === 'function') return expand(node.type({ ...node.props, children: node.children })); return { ...node, children: node.children.map(expand) }; }
function hooks() {
  let cursor = 0; const slots = [], effects = [], same = (a, b) => a && b && a.length === b.length && a.every((value, i) => value === b[i]);
  return { React: { createElement: h, Fragment: 'fragment', useContext: context => context._currentValue, useId: () => 'prep-id', useRef(initial) { const i = cursor++; if (!slots[i]) slots[i] = { current: initial }; return slots[i]; },
    useState(initial) { const i = cursor++; if (!slots[i]) slots[i] = { value: typeof initial === 'function' ? initial() : initial }; return [slots[i].value, update => { slots[i].value = typeof update === 'function' ? update(slots[i].value) : update; }]; },
    useMemo(make, deps) { const i = cursor++; if (!slots[i] || !same(slots[i].deps, deps)) slots[i] = { deps, value: make() }; return slots[i].value; },
    useEffect(effect, deps) { const i = cursor++, old = slots[i]; if (!old || !same(old.deps, deps)) { slots[i] = { deps, cleanup: old && old.cleanup }; effects.push(() => { if (slots[i].cleanup) slots[i].cleanup(); slots[i].cleanup = effect(); }); } },
    useLayoutEffect() {},
    useReducer(reducer, initial) { const [value, set] = this.useState(initial); return [value, action => set(old => reducer(old, action))]; } },
    render(fn) { cursor = 0; return fn(); }, flush() { while (effects.length) effects.shift()(); } };
}
const sources = ['resource-contract.js', 'shared/session/query.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'FieldContract.js', 'RunGenerationContract.js', 'PointContract.js', 'GanttGraph.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunCandidateAPI.js', 'RunOperationEffort.jsx', 'RunDecisionAPI.js', 'RunDecisionMetrics.jsx', 'RunDecisionExport.jsx', 'RunDecisionRecommendation.jsx', 'RunDecisionComparison.jsx', 'RunDecisionPreparation.jsx'];
const built = compile({ sources: sources.map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })) }).outputs;
// Requests run through the real APIs and APSWorkbenchTransport; only the network answer comes from these routes.
const routes = {}, network = routeFetch(routes);
const getMod = (win, rel) => win.__wbRuntime.getModule(rel);
function runtime(state = hooks()) {
  const window = {
    __wbStubs: {
      'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error-box', Pager: 'pager' },
      'WorkbenchReferences.jsx': { WorkbenchReference: 'reference', default: { WorkbenchReference: 'reference' } },
      'RunCandidateControls.jsx': { Status: 'candidate-status', ErrorBox: 'error-box' },
      'RunReasons.jsx': { Reasons: 'reasons' },
    },
  };
  const context = vm.createContext({ React: state.React, window, AbortController, DOMException, Blob, setTimeout, clearTimeout, URLSearchParams });
  browser(context, network);
  loadTransport(context);
  for (const output of built) vm.runInContext(output.code, context, { filename: output.path });
  return { context, window, state };
}
const initialRuntime = runtime(), { window } = initialRuntime;
const A = getMod(window, 'RunDecisionAPI.js'), P = getMod(window, 'RunDecisionPreparation.jsx'), E = getMod(window, 'RunOperationEffort.jsx'), M = getMod(window, 'RunDecisionMetrics.jsx');
const RunCandidateAPI = getMod(window, 'RunCandidateAPI.js'), WorkbenchTerms = getMod(window, 'WorkbenchTerms.js'), WorkbenchFormat = getMod(window, 'WorkbenchFormat.js');
const prepKeys = ['pending_setup_hours', 'scheduled_setup_hours', 'unplanned_setup_hours', 'deferred_setup_hours', 'pending_processing_hours', 'scheduled_processing_hours', 'unplanned_processing_hours', 'deferred_processing_hours'];
const prepDefinitions = [
  ['pending_setup_hours', '本次准备标准工时需求', false],
  ['scheduled_setup_hours', '新安排准备标准工时', true],
  ['unplanned_setup_hours', '其他未安排准备标准工时', false],
  ['deferred_setup_hours', '缺料未安排准备标准工时', false],
  ['pending_processing_hours', '本次加工标准工时需求', false],
  ['scheduled_processing_hours', '新安排加工标准工时', false],
  ['unplanned_processing_hours', '其他未安排加工标准工时', false],
  ['deferred_processing_hours', '缺料未安排加工标准工时', false],
].map(([key, label, common]) => ({
  key, label, group: 'preparation', unit: '小时', precision: 3, improvement: 'neutral',
  scope: 'full_admission', source: 'runtime_operation_effort', common, metric_version: 'decision-preparation-v4',
})).concat([
  { key: 'type_changeover_count', label: '工种切换次数', group: 'preparation', unit: '次', precision: 0, improvement: 'lower', scope: 'fixed_changeover_window', source: 'archived_changeover_events', common: true, metric_version: 'type_changeover_v2' },
  { key: 'changed_machine_count', label: '有切换设备数', group: 'preparation', unit: '台', precision: 0, improvement: 'lower', scope: 'fixed_changeover_window', source: 'archived_changeover_events', common: false, metric_version: 'type_changeover_v2' },
]);
const common = { selected_candidate_ref: chosen, reference_candidate_ref: baseline, resource_view: 'selected_batches', range_start: start, range_end: end };
const metric = (value, member_unit = 'operation') => ({ value, state: 'complete', known_subtotal: value, known_count: 23, unknown_count: 0, total_count: 23, reason: null, member_unit });
// 差值按两侧实际原值计（facts/preparation_projection.py 的 preparation_delta）。
const delta = (reference, selected) => ({ value: selected - reference, state: 'comparable', direction: selected === reference ? 'equal' : 'neutral', reference_value: reference, selected_value: selected });
// 汇总与总览差值走 facts/decision_metrics.py 的 metric_delta：在逐工序差值之外交出两侧各自的状态。
const sideDelta = (before, after) => ({ ...delta(before.value, after.value), reference_state: before.state, selected_state: after.state });
// 准备工时汇总的生产形状（facts/preparation_projection.py 的 metric_summary）：count 道工时都已知的工序、每道 hours 小时；零道是不适用的空组。
const requirement = (count, hours) => ({ value: count * hours, known_subtotal: count * hours, state: count ? 'complete' : 'not_applicable', known_count: count, unknown_count: 0, total_count: count,
  scope: 'full_admission', metric_version: 'decision-preparation-v4', member_unit: 'operation', reason: null });
// 夹具的 23 道工序都保留原安排：新排、待安排各组都没有工序，八项都是空组，并带生产的分组覆盖（preparation_summary 的 _GROUPS）。
const prepGroups = { pending: ['new_schedule', 'unplanned', 'deferred', 'unknown'], scheduled: ['new_schedule', 'unknown'], unplanned: ['unplanned'], deferred: ['deferred'] };
const emptyPreparation = () => Object.fromEntries(prepKeys.map(key => [key, { ...requirement(0, 0), coverage_groups: prepGroups[key.split('_')[0]] }]));
// 未报工、保留原安排的整批工序（tests/schedule/service/test_operation_effort_input.py 的保留需求样例）：原保存需求 10 件 7 小时，
// 当前报工目标与剩余都是 20 件；保留工序的准备状态沿用保存的“尚需准备”（scheduler/run/operation_effort.py 的 _seed_effort）。
function effort() { return { source: 'internal', quantity_basis: 'batch', target_quantity: 10, execution_target_quantity: 20, execution_quantity_basis: 'batch', remaining_quantity: 20,
  setup_standard_hours: 2, processing_standard_hours: 5, required_standard_hours: 7, setup_state: 'pending', requirement_role: 'retained', allocation_state: 'retained',
  external_cycle_days: null, external_group_id: null, external_merge_mode: null, effort_basis: 'runtime_requirement_v1', evidence_source: { kind: 'run', run_ref: run, candidate_ref: baseline }, state: 'complete', data_gaps: [],
  standard: { basis: 'archived_operation_standard', setup_standard_hours: 3, unit_standard_hours: 0.4, standard_total_hours: 11, target_quantity: 20, remaining_quantity: 20, state: 'complete', reason: null },
  machine: { ref: machine, label: '车床01' }, arrangement: null }; }
function drill(q, operation, side = 'selected') { const official = side === 'reference' && q.comparison_mode === 'admission_official'; return { run_ref: run, candidate_ref: side === 'reference' && !official ? baseline : chosen,
  operation_ref: operation, comparison_mode: q.comparison_mode || 'candidates', resource_view: q.resource_view || 'selected_batches', range_start: start, range_end: end,
  ...(official ? { reference_view: true, plan_ref: plan } : {}) }; }
// 换型汇总两侧恒带投影事实（decision_changeovers.py public_summary）。
const changeoverFacts = section => section === 'preparation' ? {} : { state: 'complete', conflict: false, conflict_count: 0, unknown_count: 0, issues: [] };
function fixture(query = {}, section = 'preparation') {
  query = { ...common, ...query }; if (query.comparison_mode === 'admission_official') delete query.reference_candidate_ref; const q = A.preparationScope(run, query, section), official = q.comparison_mode === 'admission_official';
  const operationRefs = Array.from({ length: 23 }, (_, i) => ref(100 + i));
  const scope = { run_ref: run, selected_candidate_ref: chosen, comparison_mode: q.comparison_mode, resource_view: q.resource_view, range_start: start, range_end: end, batch_count: 1, operation_count: operationRefs.length, resource_refs: { machine: [machine], operator: [] },
    reference_state: 'available', reference: official ? { kind: 'admission_official', baseline_ref: plan } : { kind: 'candidate', candidate_ref: baseline } };
  const fields = ['sort', 'order', 'machine_ref', ...(section === 'preparation' ? ['batch_ref', 'allocation_state', 'work_scope'] : ['event_side'])], filters = { section, ...Object.fromEntries(fields.map(key => [key, q[key] || null])) };
  const sectionMetricVersion = section === 'preparation' ? 'decision-preparation-v4' : 'type_changeover_v2';
  const values = section === 'preparation' ? emptyPreparation() : Object.fromEntries(['type_changeover_count', 'changed_machine_count'].map(key => [key, { ...metric(2, key === 'changed_machine_count' ? 'machine' : 'operation'), metric_version: sectionMetricVersion }]));
  // 角色汇总按分页前的全部明细计（facts/preparation_projection.py 的 preparation_summary）：明细都是保留原安排的工序，已开工与已报完工两桶为空。
  const roles = Object.fromEntries(['retained', 'execution', 'completed'].map(role => { const count = role === 'retained' ? operationRefs.length : 0;
    return [role, { count, setup_standard_hours: requirement(count, 2), processing_standard_hours: requirement(count, 5), required_standard_hours: requirement(count, 7) }]; }));
  let items = operationRefs.map((operation_ref, i) => { const before = effort(), after = effort(); return { operation_ref, batch_ref: batch, batch_label: 'B-01', batch_id: 'B-01', part_label: '分件轴', process_label: '车削', piece_id: 'A', sequence: i + 1,
    before, after, deltas: Object.fromEntries(['setup_standard_hours', 'processing_standard_hours', 'required_standard_hours'].map(key => [key, delta(before[key], after[key])])), data_gaps: [], drill: { selected: drill(q, operation_ref), reference: drill(q, operation_ref, 'reference') } }; });
  if (section === 'changeovers') items = [{ event_ref: 'reference:' + ref(700) + ':' + ref(701), event_side: 'reference', machine_ref: machine, machine_label: '车床01', sequence: 1,
    previous_operation_ref: ref(90), next_operation_ref: ref(100), previous_row_ref: ref(700), next_row_ref: ref(701), previous_type: '磨削', next_type: '车削', previous_start: '2026-11-30T08:00:00', previous_end: '2026-11-30T12:00:00', next_start: start, next_end: '2026-12-01T12:00:00',
    previous: { operation_ref: ref(90), batch_ref: ref(91), batch_label: '旧正式批次', process_label: '磨削', type_ref: ref(600), type_label: '磨削工种' }, next: { operation_ref: ref(100), batch_ref: batch, batch_label: 'B-01', process_label: '车削', type_ref: ref(601), type_label: '车削工种' },
    predecessor_outside_window: true, overlap: false, state: 'complete', data_gaps: [], drill: { previous: { ...drill(q, ref(90), 'reference'), resource_view: 'full_candidate', selected_row_ref: ref(700) }, next: { ...drill(q, ref(100), 'reference'), selected_row_ref: ref(701) } } }];
  const sides = { before: { ...clone(values), ...changeoverFacts(section) }, after: { ...clone(values), ...changeoverFacts(section) } };
  return { ok: true, schema_version: 1, warnings: [], meta: { request_ref: '1'.repeat(32), source: 'production', time_basis: 'factory_local', snapshot_ref: token, as_of: end }, data: { run_ref: run, scope,
    candidate: { candidate_ref: chosen, label: '所选候选' }, baseline: official ? { kind: 'admission_official', baseline_ref: plan, label: '受理时正式计划 v2', state: 'available' } : { kind: 'candidate', candidate_ref: baseline, label: '候选基准', state: 'available' },
    filters, filter_options: { batches: [{ ref: batch, label: 'B-01' }], machines: [{ ref: machine, label: '车床01', kind: 'machine' }] }, selected_machine: q.machine_ref === machine ? { ref: machine, label: '车床01', kind: 'machine' } : null, items: items.slice((q.page - 1) * q.size, q.page * q.size), page: { number: q.page, size: q.size, total: items.length, pages: Math.max(1, Math.ceil(items.length / q.size)), has_more: q.page * q.size < items.length },
    metric_version: sectionMetricVersion, resource_business_codes: {}, summary: { scope: section === 'preparation' ? 'full_admission' : 'fixed_changeover_window', before: sides.before, after: sides.after, deltas: Object.fromEntries(Object.keys(values).map(key => [key, sideDelta(sides.before[key], sides.after[key])])), ...(section === 'preparation' ? { role_totals: { before: clone(roles), after: clone(roles) } } : {}) } } };
}
async function identities() {
  const archive = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/decision_preparation_workspace.json'), 'utf8'));
  let workspaceAnswer = archive.payload;
  routes['GET /api/workbench/v1/scheduling/candidates/*/workspace'] = () => workspaceAnswer;
  assert.deepEqual((await RunCandidateAPI.workspace(archive.candidate_ref, { batch_ref: archive.batch_ref })).data, archive.payload.data, '实际已排和待料workspace保留永久工种与compact需求');
  for (const dueCase of [
    { due_date: '2026-10-16', due_state: 'specified', due_issue: null, deadline: '2026-10-17T00:00:00' },
    { due_date: null, due_state: 'invalid', due_issue: 'due_date_missing', deadline: null },
    { due_date: null, due_state: 'invalid', due_issue: 'due_date_invalid', deadline: null },
    { due_date: '9999-12-31', due_state: 'unspecified', due_issue: null, deadline: null }
  ]) {
    const varied = clone(archive.payload), { deadline, ...dueFields } = dueCase;
    Object.assign(varied.data.tasks[0], dueFields);
    Object.assign(varied.data.unplanned_operations[0], dueFields);
    Object.assign(varied.data.delivery_risks.items[0], dueFields, { delivery_deadline_exclusive: deadline,
      risk: dueCase.due_state === 'unspecified' ? 'not_applicable' : 'unknown' });
    workspaceAnswer = varied;
    assert.deepEqual((await RunCandidateAPI.workspace(archive.candidate_ref, { batch_ref: archive.batch_ref })).data, varied.data);
  }
  const compact = value => Object.fromEntries(Object.entries(value).filter(([key]) => !['machine', 'arrangement'].includes(key)));
  let runAnswer;
  routes['GET /api/workbench/v1/scheduling/runs/**'] = () => runAnswer;
  const readSection = async (value, q, section = 'preparation') => { runAnswer = value; return (await A[section](run, A.preparationScope(run, q, section))).data; };
  const operationPayload = fixture(); operationPayload.data.filters = { section: 'operations', sort: 'sequence', order: 'asc', change_kind: 'all', batch_ref: null, resource_ref: null };
  operationPayload.data.items.forEach(row => { row.runtime_effort = { before: compact(row.before), after: compact(row.after) }; });
  runAnswer = operationPayload;
  assert.deepEqual((await A.decisionDetails(run, A.detailScope(run, common, 'operations'), 'operations')).data, operationPayload.data, '工序变化沿用已单列的安排，需求字段采用compact合同');
  for (const section of ['preparation', 'changeovers']) for (const comparison_mode of ['candidates', 'admission_official']) {
    const q = { ...common, comparison_mode, ...(comparison_mode === 'admission_official' ? { reference_candidate_ref: undefined } : {}) }, value = fixture(q, section);
    assert.deepEqual(await readSection(value, q, section), value.data);
  }
  assert.equal(A.preparationScope(run, common).work_scope, 'all', '准备需求默认读取全部受理工序');
  assert.equal(A.preparationScope(run, { ...common, work_scope: 'remaining' }).work_scope, 'remaining');
  assert.equal(A.preparationScope(run, { ...common, work_scope: 'remaining' }, 'changeovers').work_scope, undefined, '剩余需求筛选只属于准备需求');
  assert.throws(() => A.preparationScope(run, { ...common, work_scope: 'unfinished' }), /筛选/);
  for (const work_scope of ['all', 'remaining']) {
    const q = { ...common, work_scope }, value = fixture(q);
    assert.deepEqual(await readSection(value, q), value.data);
  }
  const remainingQuery = { ...common, work_scope: 'remaining', batch_ref: batch, machine_ref: machine, allocation_state: 'unplanned', size: 50 }, remaining = fixture(remainingQuery);
  remaining.data.items = [remaining.data.items.at(-1)]; remaining.data.items[0].after.allocation_state = 'unplanned';
  remaining.data.page.total = 1; remaining.data.page.pages = 1; remaining.data.page.has_more = false;
  assert.deepEqual(await readSection(remaining, remainingQuery), remaining.data);
  assert.equal(remaining.data.summary.scope, 'full_admission', '剩余明细保留完整受理汇总');
  const located = [], tableRuntime = runtime(), tablePrep = getMod(tableRuntime.window, 'RunDecisionPreparation.jsx'), tableProps = { data: remaining.data, onDrill: value => located.push(value) };
  let remainingTree = tableRuntime.state.render(() => expand(h(tablePrep.PreparationTable, tableProps)));
  assert.deepEqual(nodes(remainingTree).filter(node => node.props['data-decision-preparation']).map(node => node.props['data-decision-preparation']), [ref(122)], '准备页精确展示服务返回的单行，不扩宽到全部受理工序');
  nodes(remainingTree).find(node => node.type === 'button' && text(node) === '看甘特').props.onClick();
  assert.strictEqual(located[0], remaining.data.items[0].drill.selected); assert.equal(located[0].operation_ref, ref(122)); assert.equal(located[0].candidate_ref, chosen);
  nodes(remainingTree).find(node => node.props['data-preparation-operation'] === ref(122)).props.onClick();
  assert.strictEqual(located[1], remaining.data.items[0].drill.selected, '点击工序名直接走同一永久工序定位路径');
  assert.equal(text(nodes(remainingTree).find(node => node.props['data-decision-preparation']).children[1]), '2', '相同准备工时主行显示一次');
  nodes(remainingTree).find(node => node.props['data-preparation-detail'] === ref(122)).props.onClick();
  remainingTree = tableRuntime.state.render(() => expand(h(tablePrep.PreparationTable, tableProps)));
  assert(nodes(remainingTree).some(node => node.props.className === 'rd-preparation-expanded'), '工时详情在紧邻全宽行打开完整需求');
  const closedPrep = fixture({ comparison_mode: 'admission_official' }).data;
  closedPrep.items = [closedPrep.items[0]];
  closedPrep.page = { number: 1, size: 20, total: 1, pages: 1, has_more: false };
  closedPrep.items[0].after.allocation_state = 'completed';
  closedPrep.items[0].drill = { selected: null, reference: closedPrep.items[0].drill.reference };
  const closedOpRef = closedPrep.items[0].operation_ref;
  assert.equal(closedPrep.filters.work_scope, 'all');
  assert.equal(closedPrep.filters.allocation_state, 'all');
  const closedDrills = [], closedTableRuntime = runtime(), closedTablePrep = getMod(closedTableRuntime.window, 'RunDecisionPreparation.jsx');
  const closedTableProps = { data: closedPrep, onDrill: value => closedDrills.push(value) };
  let closedPrepTree = closedTableRuntime.state.render(() => expand(h(closedTablePrep.PreparationTable, closedTableProps)));
  assert.equal(nodes(closedPrepTree).find(node => node.props['data-preparation-operation'] === closedOpRef).props.disabled, true, '结案工序 drill.selected 为空时禁用工序名甘特跳转');
  assert.equal(nodes(closedPrepTree).find(node => node.type === 'button' && text(node) === '看甘特').props.disabled, true, '结案工序 drill.selected 为空时禁用看甘特');
  nodes(closedPrepTree).find(node => node.props['data-preparation-detail'] === closedOpRef).props.onClick();
  closedPrepTree = closedTableRuntime.state.render(() => expand(h(closedTablePrep.PreparationTable, closedTableProps)));
  assert.equal(nodes(closedPrepTree).find(node => node.type === 'button' && text(node) === '查看当前甘特').props.disabled, true, '结案工序展开详情中禁用查看当前甘特');
  const closedRefBtn = nodes(closedPrepTree).find(node => node.type === 'button' && text(node) === '查看对照甘特');
  assert.equal(closedRefBtn.props.disabled, false, '结案工序有对照链接时仍可查看对照甘特');
  closedRefBtn.props.onClick();
  assert.deepEqual(closedDrills, [closedPrep.items[0].drill.reference]);
  assert.throws(() => A.preparationScope(run, { ...common, allocation_state: 'saved_locked' }), /筛选/);
  assert.throws(() => A.preparationScope(run, { ...common, sort: 'after_setup_hours' }, 'changeovers'), /排序/);
  const original = effort(), originalJson = JSON.stringify(original), originalTree = expand(h(E.Effort, { value: original, showMachines: true, resourceCodes: {} })), labels = WorkbenchTerms.operation_effort_labels;
  assert(fieldText(originalTree, labels.target_quantity).startsWith('10'), '原保存10件需求单独显示');
  assert(fieldText(originalTree, labels.execution_target_quantity).startsWith('20'), '当前AJ20件目标单独显示');
  assert.equal(fieldText(originalTree, labels.remaining_quantity), '20', '当前AJ余20件独立显示');
  assert(nodes(originalTree).some(node => node.type === 'small' && text(node).replace(/\s+/g, ' ').includes(labels.required_standard_hours + ' 7 小时')), '原7h直接显示不从AJ目标改算');
  assert.equal(fieldText(originalTree, labels.standard_total_hours), '11 小时', '原标准单列不冒充运行需求'); assert.equal(JSON.stringify(original), originalJson);
  const requirement = effort(); requirement.allocation_state = 'unplanned'; requirement.machine_basis = 'admission_requirement';
  const requirementText = text(expand(h(E.Effort, { value: requirement, showMachines: true, resourceCodes: {} })));
  assert(requirementText.includes('所需设备') && requirementText.includes(requirement.machine.label) && !requirementText.includes('安排设备'), '未安排工序的设备要求与保存安排设备分开标明');
  assert(!text(originalTree).includes('实际设备'), '没有实际报工分段的安排不另列实际设备');
  const split = effort(), second = { ref: ref(7), label: '车床02' }, operator = { ref: ref(8), label: '张三' };
  split.machine_basis = 'saved_arrangement';
  split.arrangement = { row_ref: ref(9), start, end: '2026-12-01T10:00:00', machine: split.machine, operator, source: 'internal', occupied_segments: [
    { start, end: '2026-12-01T09:00:00', machine: split.machine, operator }, { start: '2026-12-01T09:00:00', end: '2026-12-01T09:30:00', machine: split.machine, operator },
    { start: '2026-12-01T09:30:00', end: '2026-12-01T10:00:00', machine: second, operator }] };
  const splitText = text(expand(h(E.Effort, { value: split, showMachines: true, resourceCodes: {} }))).replace(/\s+/g, ' ');
  assert(splitText.includes('安排设备 车床01') && splitText.includes('实际设备 车床01、车床02'), '按第二段设备筛出的工序同时列出各段实际设备，相邻同一设备只列一次');
  const large = effort(); large.execution_target_quantity = '9223372036854775807'; assert(text(expand(h(E.Effort, { value: large }))).includes('9,223,372,036,854,775,807'), '大整数量保留原十进制文本');
  const old = effort(); Object.assign(old, { effort_basis: null, target_quantity: null, quantity_basis: 'unknown', setup_standard_hours: null, processing_standard_hours: null, required_standard_hours: null, state: 'unavailable' });
  const oldTree = expand(h(E.Effort, { value: old })), oldRequired = nodes(oldTree).find(node => node.type === 'small' && text(node).includes(labels.required_standard_hours));
  assert(fieldText(oldTree, labels.execution_target_quantity).startsWith('20')); assert.equal(fieldText(oldTree, labels.standard_total_hours), '11 小时');
  assert(!text(oldRequired).includes('11'), '旧标准不回填缺失runtime需求');
  const deferred = clone(old); Object.assign(deferred, { effort_basis: 'runtime_requirement_v1', allocation_state: 'deferred', requirement_role: 'not_scheduled', data_gaps: [{ code: 'runtime_requirement_not_constructed', message: '工序未进入本次排槽需求构造，实际标准需求未知。' }] }); deferred.standard.setup_standard_hours = 0.5;
  const deferredTree = expand(h(E.Effort, { value: deferred })), deferredRequired = nodes(deferredTree).find(node => node.type === 'small' && text(node).includes(labels.required_standard_hours));
  assert(!text(deferredRequired).includes('0.5') && !text(deferredRequired).includes('11'), '未构造的本轮需求保持缺项');
  assert.equal(visibleText(deferredTree).split('工时需求未生成').length - 1, 1, '未生成工时需求只保留一处默认状态');
  assert.equal(deferred.setup_standard_hours, null); assert.equal(deferred.processing_standard_hours, null); assert.equal(deferred.required_standard_hours, null, '未生成需求保持null');
  assert(text(deferredRequired).includes('—') && !text(deferredRequired).includes('0 小时'), '原生工时资料保持缺项，不补零');
  assert(text(deferredTree).includes('0.5'), '未进入排槽的已保存账与已知标准0.5h分别显示');
  assert.strictEqual(nodes(deferredTree).find(node => node.type === 'reasons').props.rows, deferred.data_gaps, '缺项原因直接沿用保存记录');
  // 逐道工时格先看状态（RunOperationEffort.hours）：外协在对照里没进槽（三项为空，scheduler/run/operation_effort.py 的 _seed_effort）、
  // 当前新排进槽（三项为 0，algorithm_runtime/operation_effort.py 的 external_operation_effort），两侧都写“外协按周期”且只写一次；
  // 自制零准备工时照写 0，自制缺值写“待确认”。外协的归档标准按 operation_effort_evidence.py 的 archived_standard_effort。
  const externalStandard = { basis: 'archived_operation_standard', setup_standard_hours: null, unit_standard_hours: null, standard_total_hours: null, target_quantity: 20, remaining_quantity: 20,
    state: 'not_applicable', reason: { code: 'external_cycle', message: '外协按周期安排。' } };
  const externalSide = slotted => ({ ...effort(), source: 'external', setup_state: 'external', state: 'not_applicable', standard: externalStandard,
    requirement_role: slotted ? 'new_schedule' : 'not_scheduled', allocation_state: slotted ? 'external' : 'deferred', external_cycle_days: slotted ? 2 : null,
    setup_standard_hours: slotted ? 0 : null, processing_standard_hours: slotted ? 0 : null, required_standard_hours: slotted ? 0 : null,
    data_gaps: slotted ? [] : [{ field: 'external_cycle_days', code: 'external_cycle_not_constructed', message: '工序未进入本次外协排槽需求构造，实际外协周期未知。' }] });
  const effortCells = fixture().data; effortCells.items = effortCells.items.slice(0, 4);
  Object.assign(effortCells.items[0], { before: externalSide(false), after: externalSide(true) });
  for (const side of ['before', 'after']) Object.assign(effortCells.items[1][side], { setup_standard_hours: 0, required_standard_hours: 5 });
  Object.assign(effortCells.items[2].after, { setup_standard_hours: null, processing_standard_hours: null, required_standard_hours: null, state: 'unavailable', effort_basis: null });
  const continuationSide = () => ({ ...effort(), state: 'retained_continuation', setup_state: 'retained_in_execution', setup_standard_hours: null, processing_standard_hours: null, required_standard_hours: null });
  Object.assign(effortCells.items[3], { before: continuationSide(), after: continuationSide() });
  const effortRuntime = runtime(), effortTree = effortRuntime.state.render(() => expand(h(getMod(effortRuntime.window, 'RunDecisionPreparation.jsx').PreparationTable, { data: effortCells, onDrill: () => {} })));
  const effortRow = index => nodes(effortTree).find(node => node.props['data-decision-preparation'] === effortCells.items[index].operation_ref).children.slice(1, 4).map(cell => text(cell));
  assert.deepEqual(effortRow(0), ['外协按周期', '外协按周期', '外协按周期'], '外协两侧同写外协按周期，只写一次');
  assert.deepEqual(effortRow(1), ['0', '5', '5'], '自制零准备工时照写 0');
  assert.deepEqual(effortRow(2), ['2 → 待确认', '5 → 待确认', '7 → 待确认'], '自制缺值写待确认');
  assert.deepEqual(effortRow(3), ['按预计完工续占，本次不计标准工时', '按预计完工续占，本次不计标准工时', '按预计完工续占，本次不计标准工时'], '在制续占两侧同写专用文案，不显示待确认');
  const contEffortTree = expand(h(E.Effort, { value: continuationSide() }));
  assert(text(contEffortTree).includes('按预计完工续占，本次不计标准工时') && !text(contEffortTree).includes('工时需求待确认') && fieldText(contEffortTree, labels.standard_total_hours) === '11 小时', '在制续占工时详情保留归档标准定额且不报缺项');
  for (const slotted of [false, true]) {
    const basis = text(nodes(expand(h(E.Effort, { value: externalSide(slotted) }))).find(node => node.type === 'details' && text(node.children[0]) === '需求依据与数量')).replace(/\s+/g, ' ');
    assert(basis.includes('准备 外协按周期 · 加工 外协按周期') && basis.includes(labels.required_standard_hours + ' 外协按周期') && !basis.includes('0 小时') && !basis.includes('—'), basis);
  }
  const changed = { ...delta(2, 0), state: 'different_coverage', direction: 'neutral' }, changeText = M.deltaText(changed, { source: 'runtime_operation_effort', precision: 3, unit: '小时' });
  assert(changeText.includes('减少 2 小时') && changeText.includes('工序计量对象不同')); assert(!changeText.includes('节省')); assert.equal(M.deltaText(delta(2, 2), { source: 'runtime_operation_effort' }), '相同');
  const event = fixture({ comparison_mode: 'admission_official' }, 'changeovers').data, clicks = [], eventTree = initialRuntime.state.render(() => expand(h(P.ChangeoverTable, { data: event, onDrill: value => clicks.push(value) })));
  assert(text(nodes(eventTree).find(node => node.type === 'caption')).includes('按后一段实占的开始时间筛选'), 'ChangeoverTable caption matches v2 segment-start semantics');
  assert(text(eventTree).includes('前序在范围外')); nodes(eventTree).find(node => node.type === 'button' && text(node) === '看前序甘特').props.onClick(); assert.equal(clicks[0].operation_ref, ref(90)); assert.equal(clicks[0].plan_ref, plan); assert.equal(clicks[0].reference_view, true); assert.equal(clicks[0].resource_view, 'full_candidate'); assert.equal(clicks[0].selected_row_ref, ref(700));
  assert.equal(text(nodes(eventTree).find(node => node.props['data-decision-changeover']).children[1]), WorkbenchFormat.dateTime(event.items[0].next_start), '切换主时间取后序开始，前序完整时间留详情');
  nodes(eventTree).find(node => node.props['data-changeover-operation'] === ref(90)).props.onClick();
  assert.strictEqual(clicks[1], event.items[0].drill.previous, '前序工序名保留正式基准身份和定位');
  // 前序是所选候选没有排程行的归档完工实绩：facts/changeovers.py 的 unarranged_actual_arrangements 只进候选侧，按工序与实占段
  // 排（row_ref 为 null、segment_index 从 0 起）；decision_changeovers.py 按前序工序命名事件（changeover_event_ref），drill.previous
  // 为 null，后序按所选候选的排程行定位。两处前序定位都禁用并提示当前方案无该前序排程行，后序照常定位。
  const actual = fixture({ comparison_mode: 'candidates' }, 'changeovers').data, actualClicks = [], [arranged] = actual.items;
  actual.items[0] = { ...arranged, event_side: 'selected', previous_row_ref: null, previous_segment_index: 0, next_segment_index: null,
    event_ref: ['selected', machine, 'actual:' + arranged.previous_operation_ref, '0', arranged.next_row_ref, ''].join(':'),
    drill: { previous: null, next: { ...drill({ comparison_mode: 'candidates' }, arranged.next_operation_ref), selected_row_ref: arranged.next_row_ref } } };
  const actualTree = initialRuntime.state.render(() => expand(h(P.ChangeoverTable, { data: actual, onDrill: value => actualClicks.push(value) })));
  const actualRow = nodes(actualTree).find(item => item.props['data-decision-changeover'] === actual.items[0].event_ref);
  assert(text(actualRow.children[0]).includes(WorkbenchTerms.changeover_sides.selected), '候选侧事件标明所选候选');
  for (const node of [nodes(actualTree).find(item => item.type === 'button' && item.props['data-changeover-operation'] === arranged.previous_operation_ref),
    nodes(actualTree).find(item => item.type === 'button' && text(item) === '看前序甘特')]) {
    assert.equal(node.props.disabled, true, '前序没有排程行时禁用前序甘特定位');
    assert.equal(node.props.title, '当前方案无该前序排程行');
  }
  for (const node of [nodes(actualTree).find(item => item.type === 'button' && item.props['data-changeover-operation'] === arranged.next_operation_ref),
    nodes(actualTree).find(item => item.type === 'button' && text(item) === '看后序甘特')]) {
    assert.equal(node.props.disabled, false, '后序仍可定位');
    node.props.onClick();
  }
  assert.equal(actualClicks.length, 2);
  assert(actualClicks.every(value => value === actual.items[0].drill.next), '后序两处定位都按所选候选的排程行');
  event.summary.after.issues = [{ code: 'process_type_unknown', message: '保存安排缺少实际工种身份，切换次数保留已知小计。', operation_ref: ref(101) }];
  const diagnostics = expand(h(P.Summary, { data: event, definitions: prepDefinitions, section: 'changeovers' })); assert(nodes(diagnostics).some(node => node.props.className === 'rd-changeover-diagnostics')); assert.equal(nodes(diagnostics).find(node => node.type === 'reasons').props.rows[0].code, 'process_type_unknown');
  // 同机同一对工序的两段重叠（上午、下午两段实绩被同一道安排覆盖）逐对各占一行、两端各写起止，不并进按同文合并的缺项；
  // 去掉上午那段、下午段改编为第 0 段后，下午这一行的键不变。
  const overlap = (low, high, index) => ({ code: 'arrangement_conflict', message: '设备上的不同工序安排重叠，工种切换统计附冲突状态。', machine_ref: machine, machine_label: '车床01',
    previous_operation_ref: ref(102), previous_row_ref: ref(702), previous_segment_index: null, previous_display_segment_index: null, previous_start: '2026-12-01T08:30:00', previous_end: '2026-12-01T16:00:00',
    next_operation_ref: ref(103), next_row_ref: ref(703), next_segment_index: index, next_display_segment_index: index, next_start: '2026-12-01T' + low, next_end: '2026-12-01T' + high });
  const gap = event.summary.after.issues[0], morning = overlap('09:00:00', '10:00:00', 0), afternoon = overlap('14:00:00', '15:00:00', 1);
  const overlapTree = issues => { event.summary.after.issues = issues; return expand(h(P.Summary, { data: event, definitions: prepDefinitions, section: 'changeovers' })); };
  const overlapRows = tree => nodes(tree).filter(node => node.props['data-changeover-overlap']);
  const bothTree = overlapTree([morning, gap, afternoon]), both = overlapRows(bothTree);
  assert.equal(both.length, 2, '同机同一对工序的两段重叠逐对展示，不按同文合并');
  assert.notEqual(both[0].props.key, both[1].props.key, '两段重叠的行键互异');
  for (const [row, issue] of [[both[0], morning], [both[1], afternoon]]) {
    assert(text(row).includes('车床01') && text(row).includes(WorkbenchFormat.rangeParts(issue.previous_start, issue.previous_end).title) && text(row).includes(WorkbenchFormat.rangeParts(issue.next_start, issue.next_end).title), '重叠行写设备与两端各自精确起止: ' + text(row));
  }
  // 两条报工 08:30:00–09:00:30 与 09:00:10–10:00:00 真实重叠 20 秒：两端起止写到秒，交界不再都显示成 09:00。
  const [seconds] = overlapRows(overlapTree([{ ...overlap('09:00:10', '10:00:00', null), previous_start: '2026-12-01T08:30:00', previous_end: '2026-12-01T09:00:30' }]));
  assert(text(seconds).includes('2026-12-01 08:30:00 至 2026-12-01 09:00:30') && text(seconds).includes('2026-12-01 09:00:10 至 2026-12-01 10:00:00'), '重叠交界保留秒数: ' + text(seconds));
  assert.deepEqual(nodes(bothTree).find(node => node.type === 'reasons').props.rows, [gap], '资料缺项照旧交给同文合并，不混入设备重叠');
  const [rest] = overlapRows(overlapTree([gap, { ...afternoon, next_segment_index: 0, next_display_segment_index: 0 }]));
  assert.equal(rest.props.key, both[1].props.key, '去掉上午那段后，下午这一行的键不变');
  const [unnamed] = overlapRows(overlapTree([{ ...afternoon, machine_label: null }]));
  assert(text(unnamed).includes(WorkbenchTerms.changeover_name_missing.machine), '设备名称缺失时写词表文案，不留空白: ' + text(unnamed));
  const absent = fixture({ comparison_mode: 'admission_official' }).data; absent.baseline.state = 'absent'; absent.scope.reference_state = 'absent';
  // 受理时没有正式计划（decision_baseline.py 交出空的正式侧）：基准侧 23 道受理工序都是“安排方式待确认”，按 preparation_summary 的 available 为假
  // 八项都不可用（缺料组与三个角色是 0 道），差值因基准缺失也不可用。
  const missingSide = count => ({ value: null, known_subtotal: null, state: 'unavailable', known_count: 0, unknown_count: count, total_count: count,
    scope: 'full_admission', metric_version: 'decision-preparation-v4', member_unit: 'operation', reason: { code: 'reference_required', message: '此比较没有可用的基准需求。' } });
  absent.summary.before = Object.fromEntries(prepKeys.map(key => [key, { ...missingSide(key.startsWith('deferred_') ? 0 : 23), coverage_groups: prepGroups[key.split('_')[0]] }]));
  absent.summary.deltas = Object.fromEntries(prepKeys.map(key => [key, { value: null, state: 'unavailable', direction: 'neutral', reference_value: null, selected_value: absent.summary.after[key].value,
    reference_state: 'unavailable', selected_state: absent.summary.after[key].state, reason: absent.summary.before[key].reason }]));
  absent.summary.role_totals.before = Object.fromEntries(['retained', 'execution', 'completed'].map(role => [role, { count: 0, setup_standard_hours: missingSide(0), processing_standard_hours: missingSide(0), required_standard_hours: missingSide(0) }]));
  const missing = text(expand(h(P.Summary, { data: absent, definitions: prepDefinitions, section: 'preparation' }))); assert(missing.includes('排产时尚无正式计划'));
  // 角色道数只由 RoleTotals 渲染：每个角色分基准、当前方案两栏。
  const roleColumns = data => nodes(expand(h(P.RoleTotals, { data }))).find(node => node.props.className === 'rd-preparation-role-grid').children
    .map(role => [text(role.children[0]), ...role.children.slice(1).map(side => [text(side.children[0]), text(nodes(side).find(node => node.type === 'span')).replace(/\s+/g, ' ').trim()])]);
  const roleCounts = [['retained', 23], ['execution', 0], ['completed', 0]].map(([role, count]) => [WorkbenchTerms.effort_roles[role], count + ' 道工序']);
  assert.deepEqual(roleColumns(fixture().data), roleCounts.map(([name, count]) => [name, ['基准', count], ['当前方案', count]]), '保留原安排 23 道，已开工与已报完工两侧都是 0 道');
  assert.deepEqual(roleColumns(absent), roleCounts.map(([name, count]) => [name, ['基准', '比较基准缺失'], ['当前方案', count]]), '缺基准时基准栏写比较基准缺失，当前方案仍按角色列道数');
  const partial = fixture().data, fullReason = '部分工序未保存实际运行需求分解；已知小计与原标准分别列出。';
  for (const side of ['before', 'after']) for (const key of prepKeys) partial.summary[side][key] = { ...metric(14.5), value: null, state: 'partial', known_count: 28, unknown_count: 1, total_count: 29, reason: { code: 'runtime_requirement_missing', message: fullReason } };
  const summaryTable = expand(h(P.Summary, { data: partial, definitions: prepDefinitions, section: 'preparation' })), summaryVisible = visibleText(summaryTable).replace(/\s+/g, ' ');
  assert.equal(nodes(summaryTable).filter(node => node.type === 'tr' && node.props['data-preparation-summary']).length, 8, '完整八项准备汇总保留在原生资料展开中');
  const summaryHeaders = nodes(summaryTable).find(node => node.type === 'thead').children[0].children;
  assert.equal(text(summaryHeaders[1]), '比较基准'); assert.equal(text(summaryHeaders[2]), '当前方案', '双方角色由汇总表头清楚标明');
  assert(summaryVisible.includes('1 道工序待确认') && summaryVisible.includes('已知准备 14.5 小时') && text(summaryTable).includes('已知加工 14.5 小时'));
  assert(!summaryVisible.includes(fullReason) && text(summaryTable).includes(fullReason), '两侧完整理由由原生依据展开保留');
  const zeroTable = expand(h(P.Summary, { data: fixture().data, definitions: prepDefinitions, section: 'preparation' }));
  assert.equal(nodes(zeroTable).filter(node => node.props['data-preparation-highlight']).length, 0, '全部保留原安排时新排与待安排都是零，不进入默认摘要');
  assert.equal(nodes(zeroTable).filter(node => node.props['data-preparation-summary']).length, 8, '零工时的完整八项原值仍可展开');
  const missingDifference = fixture().data; missingDifference.items = [missingDifference.items[0]];
  for (const key of ['setup_standard_hours', 'processing_standard_hours', 'required_standard_hours']) missingDifference.items[0].deltas[key] = { value: null, reference_value: null, selected_value: null, state: 'unavailable', direction: 'neutral' };
  const savedDifference = clone(missingDifference), differenceCell = expand(h(P.Difference, { value: missingDifference.items[0].deltas }));
  assert.equal(visibleText(differenceCell).split('差值待确认').length - 1, 1, '三项需求差值缺项集中为一个默认状态');
  const differenceFacts = nodes(differenceCell).filter(node => node.type === 'dl').map(list => list.children.map(row => [text(row.children[0]), row.children[1]]));
  assert.equal(differenceFacts.length, 3);
  assert(differenceFacts.every(rows => rows.slice(0, 3).every(([, value]) => text(value).trim() === '—' && value.props.title === undefined)), '基准、所选与差值原null全部可查');
  // 差值待确认时，差值计算依据里的保存状态写差值词表的中文；没有差值，变化方向写“完整差值待确认”，不把 neutral 说成“变化”，也不显示原码。
  assert(differenceFacts.every(rows => JSON.stringify(rows.slice(3).map(([label, value]) => [label, text(value)])) === JSON.stringify([['保存状态', '资料待确认'], ['变化方向', '完整差值待确认']])), JSON.stringify(differenceFacts.map(rows => rows.map(([label, value]) => [label, text(value)]))));
  // 有数（含 0）照方向词表写：两侧计入的工序不同、合计相同是 0/neutral，写“变化”；同一批工序差为 0 是 equal，写“持平”。
  assert.deepEqual([{ ...delta(2, 2), state: 'different_coverage', direction: 'neutral' }, delta(2, 2)].map(value => M.deltaDirectionText(value)), ['变化', '持平']);
  assert.deepEqual(clone(missingDifference), savedDifference);
  const controls = compile({ sources: [{ path: 'RunCandidateControls.jsx', code: fs.readFileSync(path.join(app, 'RunCandidateControls.jsx'), 'utf8') }] }).outputs[0];
  window.__wbRuntime.setStub('RunCandidateControls.jsx', undefined);
  window.__wbRuntime.setStub('GanttRouteList.jsx', 'routes');
  vm.runInContext(controls.code, initialRuntime.context, { filename: controls.path });
  const RunCandidateControls = getMod(window, 'RunCandidateControls.jsx');
  const task = { operation_ref: ref(100), row_ref: ref(700), batch_ref: batch, batch_label: 'B-01', process_label: '车削', part_label: '分件轴', sequence: 1, piece_id: 'A', quantity: 20, batch_quantity: 50,
    start, end, machine: { ref: machine, label: '车床01' }, operator: null, supplier: null, source: 'internal', retention_reason: 'hold_window', due_date: '2026-12-10', due_state: 'specified', due_issue: null, data_gaps: [], operation_effort: original };
  const inspectorPrepared = { graph: {} };
  const inspector = initialRuntime.state.render(() => expand(h(RunCandidateControls.Detail, { data: { tasks: [task] }, prepared: inspectorPrepared, task, onClose: () => {}, onRelated: () => {} })));
  assert.strictEqual(nodes(inspector).find(node => node.type === 'routes').props.index, inspectorPrepared.graph, '候选详情把原准备图直接传给路线');
  const inspectorText = text(inspector).replace(/\s+/g, ' ');
  assert(inspectorText.includes('准备与加工需求') && fieldText(inspector, labels.target_quantity).startsWith('10') && fieldText(inspector, labels.execution_target_quantity).startsWith('20') && fieldText(inspector, labels.remaining_quantity) === '20', '甘特详情直接读取同一份保存需求');
  assert.equal(fieldText(inspector, '保留原因'), '不重排时段保留', '工序详情按词表写保存的保留原因，不显示内部码');
  // 未安排的工序（row_ref 为 null）只带工序自己的资料与来源，没有安排就没有保留原因这一项。
  const unplanned = Object.fromEntries(Object.entries({ ...task, source: 'external', row_ref: null, status: 'unscheduled',
    reason: { code: 'candidate_operation_unscheduled', message: '这个候选方案没有给这道工序排时间。' }, occupied_segments: [] })
    .filter(([key]) => !['retention_reason', 'start', 'end', 'machine', 'operator', 'supplier'].includes(key)));
  const unplannedTree = initialRuntime.state.render(() => expand(h(RunCandidateControls.Detail, { data: { tasks: [task] }, prepared: inspectorPrepared, task: unplanned, onClose: () => {}, onRelated: () => {} })));
  assert(!nodes(unplannedTree).some(node => node.type === 'dt' && text(node) === '保留原因'), '未安排工序的详情不列保留原因');
  assert.equal(fieldText(unplannedTree, '来源'), '外协', '未安排工序按它保存的来源写来源');
  assert.equal(fieldText(unplannedTree, '安排状态'), '这个候选方案没有给这道工序排时间。');
  for (const [patch, expectedDue] of [
    [{ due_date: '2026-10-16', due_state: 'specified', due_issue: null, data_gaps: [] }, '2026-10-16'],
    [{ due_date: null, due_state: 'invalid', due_issue: 'due_date_missing', data_gaps: [{ field: 'due_date', code: 'not_recorded', message: '排产时没有记下这一项。' }] }, '交期缺失'],
    [{ due_date: null, due_state: 'invalid', due_issue: 'due_date_invalid', data_gaps: [{ field: 'due_date', code: 'invalid_stored_value', message: '排产时记下的这一项格式不对。' }] }, '交期无效'],
    [{ due_date: null, due_state: 'invalid', due_issue: 'due_date_invalid', data_gaps: [{ field: 'due_date', code: 'blob_metadata', message: '排产时这一项的记录格式无法显示，请联系维护人员核对。' }] }, '交期无效'],
    [{ due_date: '9999-12-31', due_state: 'unspecified', due_issue: null, data_gaps: [] }, '未指定交期']
  ]) {
    const dueTask = { ...task, ...patch };
    const dueTree = initialRuntime.state.render(() => expand(h(RunCandidateControls.Detail, { data: { tasks: [dueTask] }, prepared: inspectorPrepared, task: dueTask, onClose: () => {}, onRelated: () => {} })));
    assert.equal(fieldText(dueTree, '交期'), expectedDue, '工序详情按真实解析状态渲染交期：' + expectedDue);
  }
  const full = fixture({ comparison_mode: 'admission_official' });
  // Candidates come only from the unified search by business objective, carrying its generation metadata (RunGenerationContract.metadataKeys).
  const generation = { representative_objectives: ['min_overdue'],
    evaluations: { min_overdue: { field_order: ['failed_ops', 'overdue_count', 'weighted_tardiness_hours', 'total_tardiness_hours', 'makespan_hours', 'changeover_count'],
      score: [0, 2, 2, 2, 2, 2], scoring_scope: { scheduled_operation_count: 0, complete_batch_count: 1, objective_scope: 'all_batches', components_known: true, is_complete: true } } },
    origin: { search_objective: 'min_overdue', phase: 'construct', origin: 'seed', dispatch_mode: null, dispatch_rule: null, strategy: 'greedy', repair_decision: null },
    first_found_elapsed_ms: 12, search_evidence_ref: { run_ref: run, source_event_id: null } };
  const candidate = { candidate_ref: chosen, label: '所选候选', status: 'completed', completeness: 'complete', task_count: 23, ...generation,
    selection_role: [], metrics: {}, deltas: {},
    coverage: { schedulable: { state: 'complete', expected_count: 23, scheduled_count: 23, missing_count: 0, deferred_count: 0 },
      delivery: { complete_batch_count: 1, batch_count: 1, deferred_batch_count: 0 } } };
  // 推荐只按业务方向选择：选择依据带统一搜索的目标、胜者与评分。
  const targets = ['min_overdue', 'min_tardiness', 'min_changeover'], fieldOrders = {
    min_overdue: ['failed_ops', 'overdue_count', 'weighted_tardiness_hours', 'total_tardiness_hours', 'makespan_hours', 'changeover_count'],
    min_tardiness: ['failed_ops', 'total_tardiness_hours', 'overdue_count', 'weighted_tardiness_hours', 'makespan_hours', 'changeover_count'],
    min_changeover: ['failed_ops', 'changeover_count', 'overdue_count', 'total_tardiness_hours', 'weighted_tardiness_hours', 'makespan_hours']
  };
  const scoring = generation.evaluations.min_overdue.scoring_scope;
  const basis = { primary_objective: 'min_overdue', target_objectives: targets,
    selected_candidate_ref: chosen, objective_winners: Object.fromEntries(targets.map(name => [name, chosen])), objective_winner_reasons: Object.fromEntries(targets.map(name => [name, null])),
    objective_field_order: Object.fromEntries(targets.map(name => [name, fieldOrders[name]])), selected_score: [0, 2, 2, 2, 2, 2], reason_code: 'primary_objective_best_found',
    scoring_scope: scoring, evidence_state: 'complete',
    explanation: { headline: '按交期优先选出所选候选。', entries: [], issues: [] } };
  const coreDefinitions = ['expected_operation_count', 'scheduled_operation_count', 'unplanned_operation_count', 'deferred_operation_count',
    'overdue_count', 'total_tardiness_hours', 'makespan_hours', 'weighted_tardiness_hours', 'elapsed_seconds', 'changeover_count',
    'machine_used_count', 'operator_used_count', 'machine_busy_hours_total', 'operator_busy_hours_total', 'machine_util_avg', 'operator_util_avg']
    .map(key => ({ key, label: key, unit: '', metric_version: 'decision-preparation-v4', precision: 2,
      scope: ['makespan_hours', 'changeover_count'].includes(key) ? 'full_candidate' : key === 'weighted_tardiness_hours' ? 'saved_algorithm_batches'
        : key === 'elapsed_seconds' ? 'candidate_search' : key.startsWith('machine_') || key.startsWith('operator_') ? 'saved_schedule_resources' : 'full_admission',
      source: ['overdue_count', 'total_tardiness_hours'].includes(key) ? 'archived_delivery' : ['expected_operation_count', 'deferred_operation_count'].includes(key) ? 'admission'
        : ['scheduled_operation_count', 'unplanned_operation_count'].includes(key) ? 'candidate_tasks' : 'saved_algorithm' }));
  const unitFor = key => ['overdue_count', 'total_tardiness_hours', 'weighted_tardiness_hours'].includes(key) ? 'batch'
    : ['expected_operation_count', 'scheduled_operation_count', 'unplanned_operation_count', 'deferred_operation_count'].includes(key) ? 'operation'
    : key.startsWith('machine_') ? 'machine' : key.startsWith('operator_') ? 'operator' : 'record';
  candidate.metrics = Object.fromEntries(coreDefinitions.map(definition => [definition.key, { ...metric(2, unitFor(definition.key)), scope: definition.scope, metric_version: definition.metric_version }]));
  candidate.deltas = Object.fromEntries(coreDefinitions.map(definition => [definition.key, sideDelta(metric(2), metric(2))]));
  const runOptions = { primary_objective: 'min_overdue', target_objectives: ['min_overdue', 'min_tardiness', 'min_changeover'],
    time_budget_seconds: 10, algo_mode: 'improve', graph_analysis_mode: 'off' };
  // 推荐方案是所选候选：完成范围与工序安排各自带回跳位置，指标对比逐项覆盖指标目录。
  const completionScope = { scope: 'full_admission', state: 'complete', source_available: true, complete_batch_count: 1, closed_out_batch_count: 0, incomplete_batch_count: 0, ordinary_incomplete_batch_count: 0,
    deferred_batch_count: 0, unknown_batch_count: 0, unplanned_operation_count: 0, deferred_operation_count: 0,
    remaining_work: { metrics: emptyPreparation(), operation_count: 0, unplanned_operation_count: 0, deferred_operation_count: 0 },
    drill: { run_ref: run, candidate_ref: chosen, selected_candidate_ref: chosen, comparison_mode: 'admission_official', resource_view: 'selected_batches',
      range_start: start, range_end: end, comparison_tab: 'preparation', detail_query: {} } };
  const differences = coreDefinitions.map(definition => ({ metric_key: definition.key, label: definition.label, unit: definition.unit, scope: definition.scope, source: definition.source,
    metric_version: definition.metric_version, precision: definition.precision, text: '持平', value: 0, reference_value: 2, selected_value: 2, state: 'comparable', direction: 'equal',
    reference_state: 'complete', selected_state: 'complete', reason: null, compared_batch_count: 0, sample_compared_batch_refs: [], supporting_refs: [] }));
  const recommendation = { recommendation_version: 'decision-recommendation-v1', state: 'available', candidate_ref: chosen, viewed_candidate_ref: chosen,
    recommendation_type: 'complete', headline: '推荐所选候选。', completion_scope: completionScope,
    axes: { algorithm: { state: 'selected', reason_code: basis.reason_code, evidence_state: basis.evidence_state },
      completion: { schedulable: candidate.coverage.schedulable, delivery: completionScope },
      preflight: { state: 'not_checked', source: 'existing_adoption_preview' } },
    current_comparison: { state: 'available', candidate_ref: chosen, viewed_candidate_ref: chosen, reference: clone(full.data.scope.reference),
      benefits: [], costs: [], all_differences: differences, common_completed_delivery: null } };
  const overview = { ...full, data: { run: { run_ref: run, accepted_at: start, finished_at: end }, scope: { ...full.data.scope, run_options: runOptions }, baseline: full.data.baseline,
    candidates: [candidate], metric_definitions: coreDefinitions, catalog_complete: true, selection_basis: basis,
    reference_attributions: { admission_official: 'plan_difference', [chosen]: null },
    recommendation } };
  runAnswer = overview;
  assert.deepEqual(clone((await A.decision(run, { comparison_mode: 'admission_official', selected_candidate_ref: chosen, range_start: start, range_end: end })).data), clone(overview.data),
    '准备需求回跳的总览夹具走真实RunDecisionAPI.decision读取与快照绑定');
  const recalled = [], navigation = [], detailQueries = { preparation: { page: 2, size: 20, machine_ref: machine, batch_ref: batch, allocation_state: 'unplanned', work_scope: 'remaining', snapshot_ref: token }, changeovers: { event_side: 'reference', sort: 'machine_label', order: 'desc' },
    resources: { page: 3, heatmap_page: 2, day_page: 4, day_resource_ref: machine, snapshot_ref: token, day_snapshot_ref: 'd'.repeat(32) } };
  const mainRuntime = runtime(), mainWindow = mainRuntime.window;
  const queryStub = { useQuery: (load, deps, { enabled = true } = {}) => { const result = enabled ? overview : null; return { result, shown: result, loading: false, error: null }; } };
  mainWindow.__wbRuntime.setStubs({
    'WorkbenchPageContext.jsx': { useSnapshot: value => recalled.push(value) },
    'WorkbenchCaption.jsx': { useCaption: () => {} },
    'shared/session/query.js': queryStub,
  });
  getMod(mainWindow, 'RunDecisionPreparation.jsx').Pane = 'preparation-pane';
  const comparison = mainRuntime.state.render(() => expand(h(getMod(mainWindow, 'RunDecisionComparison.jsx').Workspace, { initialContext: { run_ref: run, candidate_ref: chosen, comparison_mode: 'admission_official', comparison_tab: 'preparation', resource_kind: 'machine', resource_ref: machine, detail_queries: detailQueries }, onNavigate: (page, context) => navigation.push({ page, context }),
    renderAdoption: () => null, renderTrial: () => null, runHistoryReturn: { view: 'analysis', context: {} } })));
  const pane = nodes(comparison).find(node => node.type === 'preparation-pane'); assert.equal(pane.props.query.page, 2); assert.equal(pane.props.query.snapshot_ref, token); assert.equal(pane.props.query.work_scope, 'remaining');
  pane.props.onDrill(full.data.items[0].drill.reference); assert.equal(navigation[0].context.plan_ref, plan); assert.equal(navigation[0].context.resource_view, 'selected_batches');
  assert.equal(navigation[0].context.return_to.view, 'analysis'); const returned = navigation[0].context.return_to.context;
  // 页面记忆（返回链、历史条目与侧栏记忆）里的明细条件保留页码、筛选和排序，不存 15 分钟就过期的快照票；页内内存里的条件照旧带票同票翻页（上面 pane 收到 token）。
  const { snapshot_ref: _preparationTicket, ...preparationRemembered } = detailQueries.preparation;
  const { snapshot_ref: _resourceTicket, day_snapshot_ref: _dayTicket, ...resourcesRemembered } = detailQueries.resources;
  assert.deepEqual(clone(returned.detail_queries.preparation), preparationRemembered, '返回链里的准备明细条件保留第 2 页与筛选，不带快照票'); assert.deepEqual(clone(returned.detail_queries.changeovers), { machine_ref: machine, ...detailQueries.changeovers });
  assert.deepEqual(clone(returned.detail_queries.resources), { resource_kind: 'machine', resource_ref: machine, ...resourcesRemembered }, '返回链里的资源明细条件保留资源、热力图与逐日页码，不带快照票与逐日票');
  assert.equal(returned.comparison_tab, 'preparation');
  assert(recalled.length > 0 && recalled.every(value => !JSON.stringify(value.detail_queries).includes('snapshot_ref')), '方案对比页发布的快照里各明细分区都不带快照票');
  assert.deepEqual(clone(recalled.at(-1).detail_queries), clone(returned.detail_queries), '快照与返回链是同一份页面记忆');
}
const turns = () => new Promise(resolve => setImmediate(resolve));
async function session() {
  for (const section of ['preparation', 'changeovers']) {
    const state = hooks(), { window: local } = runtime(state), localAPI = getMod(local, 'RunDecisionAPI.js'), localPrep = getMod(local, 'RunDecisionPreparation.jsx'), calls = [], signals = [], overview = { data: { run: { run_ref: run }, scope: fixture().data.scope, metric_definitions: prepDefinitions }, meta: { snapshot_ref: token } };
    // Pane-ownership check: the section read's own validation is covered by transport() below; here only its answers are counted.
    localAPI[section] = async (run, q, signal) => { calls.push(clone(q)); signals.push(signal); if (calls.length === 1) throw new Error('首读失败'); return fixture(q, section); };
    // 用户改筛选、排序、翻页或每页条数时解开侧栏锁；首读、刷新、隐藏重开与上层换票不解锁。
    let unlocks = 0; local.__wbRuntime.setStubs({ 'WorkbenchPageContext.jsx': { usePageLocate: () => ({ unlockSidebar() { unlocks++; } }) } });
    const props = { result: overview, section, query: {}, onQuery: q => { props.query = q; }, enabled: true };
    let tree; async function render() { for (let i = 0; i < 3; i++) { tree = state.render(() => localPrep.Pane(props)); state.flush(); await turns(); } }
    await render(); assert.equal(calls.length, 1); assert(nodes(tree).some(node => node.type === 'error-box' && node.props.error));
    nodes(tree).find(node => node.props['aria-label'] === '刷新准备与切换明细').props.onClick(); await render(); assert.equal(calls.length, 2);
    props.enabled = false; await render(); props.enabled = true; await render();
    assert.equal(calls.length, 2, '准备与切换同上层快照隐藏重开保留成功结果');
    props.enabled = false; props.result = { ...overview, meta: { snapshot_ref: 't'.repeat(32) } }; await render();
    assert.equal(calls.length, 2, '隐藏准备与切换面板在上层刷新后不提前读取');
    props.enabled = true; await render(); assert.equal(calls.length, 3, '重开准备与切换面板只读当前上层快照一次');
    console.log(JSON.stringify({ r18_preparation: { section, same_snapshot_reopen: 0, hidden_refresh: 0, refreshed_reopen: 1 } }));
    assert.equal(unlocks, 0, '准备与切换首读、刷新、隐藏重开与上层换票不解锁侧栏');
    nodes(tree).find(node => node.type === 'pager').props.onPage(2); await render(); assert.equal(calls.at(-1).page, 2); assert.equal(calls.at(-1).snapshot_ref, token); assert.equal(unlocks, 1, '准备与切换翻页解锁侧栏');
    nodes(tree).find(node => node.props['aria-label'] === '准备与切换设备').props.onChange({ target: { value: machine } }); await render(); assert.equal(unlocks, 2, '准备与切换换设备解锁侧栏'); assert.equal(calls.at(-1).page, 1); assert.equal(calls.at(-1).snapshot_ref, undefined); assert.equal(calls.at(-1).machine_ref, machine);
    const filterValue = section === 'preparation' ? 'unplanned' : 'reference'; nodes(tree).find(node => node.type === 'select' && node.children.some(child => child && child.type === 'option' && child.props.value === filterValue)).props.onChange({ target: { value: filterValue } }); await render();
    assert.equal(calls.at(-1)[section === 'preparation' ? 'allocation_state' : 'event_side'], section === 'preparation' ? 'unplanned' : 'reference');
    if (section === 'preparation') {
      nodes(tree).find(node => node.type === 'pager').props.onPage(2); await render();
      assert.equal(calls.at(-1).snapshot_ref, token); assert.equal(calls.at(-1).work_scope, 'all');
      nodes(tree).find(node => node.props['aria-label'] === '准备需求范围').props.onChange({ target: { value: 'remaining' } }); await render();
      assert.equal(calls.at(-1).work_scope, 'remaining'); assert.equal(calls.at(-1).page, 1); assert.equal(calls.at(-1).snapshot_ref, undefined);
      assert.equal(calls.at(-1).machine_ref, machine); assert.equal(calls.at(-1).allocation_state, 'unplanned', '剩余需求范围保留当前设备与归属筛选');
      assert.equal(props.query.work_scope, 'remaining', '剩余需求筛选回写独立查询快照');
    } else {
      const hiddenMachineRef = ref(77), hiddenLabel = '车床02';
      const defaultHandler = localAPI.changeovers;
      localAPI.changeovers = async (run, q, signal) => {
        calls.push(clone(q)); signals.push(signal);
        const value = fixture(q, 'changeovers');
        if (q.machine_ref === hiddenMachineRef) {
          value.data.selected_machine = { ref: hiddenMachineRef, label: hiddenLabel, kind: 'machine' };
          value.data.items = [];
          value.data.page = { number: 1, size: q.size, total: 0, pages: 1, has_more: false };
        }
        return value;
      };
      props.query = { ...props.query, machine_ref: hiddenMachineRef };
      await render();
      const machineSelect = nodes(tree).find(node => node.props['aria-label'] === '准备与切换设备');
      assert.equal(machineSelect.props.value, hiddenMachineRef, '带入非切换主设备时受控下拉框保持真实设备筛选值');
      const hiddenOption = nodes(machineSelect).find(node => node.type === 'option' && node.props.value === hiddenMachineRef);
      assert(hiddenOption && text(hiddenOption) === hiddenLabel + '（无切换安排）', '无切换安排的归档设备如实展示选项而非假显示全部设备');
      const emptyBox = nodes(tree).find(node => node.type === 'div' && node.props.className === 'rc-empty');
      assert(emptyBox && text(emptyBox).replace(/\s+/g, '').includes('当前筛选下没有工种切换事件。'), '空态包裹在 rc-empty 中');
      const clearBtn = nodes(emptyBox).find(node => node.type === 'button' && text(node) === '查看全部设备');
      assert(clearBtn && clearBtn.props.disabled === false, '换型设备筛选空态提供查看全部设备清除出口');
      clearBtn.props.onClick(); await render();
      assert.equal(props.query.machine_ref, undefined, '点击查看全部设备清除隐藏设备筛选');
      assert.equal(calls.at(-1).machine_ref, undefined);
      assert(nodes(tree).some(node => node.type === localPrep.ChangeoverTable), '清除设备筛选后恢复换型事件列表');
      props.query = { ...props.query, machine_ref: hiddenMachineRef };
      await render();
      nodes(tree).find(node => node.props['aria-label'] === '准备与切换设备').props.onChange({ target: { value: '' } });
      await render();
      assert.equal(props.query.machine_ref, undefined, '从隐藏设备切回全部设备正常触发清除');
      localAPI.changeovers = defaultHandler;
    }
    // 同键刷新期间明细按保留值继续显示，导出只认当前结果：按钮保留但不可点，读回后恢复可点。
    const localExport = getMod(local, 'RunDecisionExport.jsx').Export, exportOf = () => nodes(tree).find(node => node.type === localExport);
    const exportState = hooks(), ExportView = getMod(runtime(exportState).window, 'RunDecisionExport.jsx').Export;
    const exportButton = result => nodes(exportState.render(() => ExportView({ result, initialSection: section, filterQuery: {} }))).find(node => node.type === 'button');
    const settled = exportOf().props.result; assert(settled && exportButton(settled).props.disabled === false);
    let answer; localAPI[section] = (run, q) => { calls.push(clone(q)); return new Promise(resolve => { answer = () => resolve(fixture(q, section)); }); };
    nodes(tree).find(node => node.props['aria-label'] === '刷新准备与切换明细').props.onClick(); await render();
    assert(exportOf(), '同键刷新期间旧明细仍显示，导出按钮保留');
    assert.equal(exportOf().props.result, null); assert.equal(exportButton(null).props.disabled, true, '刷新期间导出不可点');
    answer(); await render(); assert(exportOf().props.result && exportOf().props.result !== settled); assert.equal(exportButton(exportOf().props.result).props.disabled, false, '读回后导出恢复可点');
    // 定位甘特、分页与续票同导出，只认当前结果：上层过渡展示、上层新结果已到而本面板读取在途时，旧明细照常显示，但都不可点，翻页不续旧票。
    const drills = [], current = 'n'.repeat(32); props.onDrill = value => drills.push(value);
    // 明细表拿到的 onDrill 为空时各定位按钮不可点（见上方 PreparationTable / ChangeoverTable 的直接渲染）。
    const table = () => nodes(tree).find(node => [localPrep.PreparationTable, localPrep.ChangeoverTable].includes(node.type)), pager = () => nodes(tree).find(node => node.type === 'pager'), size = () => nodes(tree).find(node => node.props['aria-label'] === '准备与切换每页条数'), selects = () => nodes(tree).filter(node => node.type === 'select');
    const refresh = () => nodes(tree).find(node => node.props['aria-label'] === '刷新准备与切换明细');
    const blocked = message => { assert(table(), message + '：旧明细照常显示'); assert.equal(table().props.onDrill, null, message + '：定位甘特不可点'); assert.equal(pager().props.disabled, true, message + '：分页不可点'); assert.equal(size().props.disabled, true, message + '：每页条数不可改'); assert(selects().length >= 5 && selects().every(node => node.props.disabled === true), message + '：筛选排序下拉框不可改'); assert.equal(refresh().props.disabled, true, message + '：刷新不可点，不按旧范围重读或清空'); };
    await render(); assert.equal(typeof table().props.onDrill, 'function'); assert.equal(pager().props.disabled, false); assert.equal(size().props.disabled, false); assert(selects().length >= 5 && selects().every(node => node.props.disabled === false)); assert(!refresh().props.disabled, '落定后刷新可点');
    let release; localAPI[section] = (run, q) => { calls.push(clone(q)); return new Promise(resolve => { release = () => { const value = fixture(q, section); value.meta.snapshot_ref = q.snapshot_ref || current; resolve(value); }; }); };
    props.stale = true; await render(); blocked('上层过渡展示期间');
    const parentReads = calls.length; props.stale = false; props.result = { ...overview, meta: { snapshot_ref: 'u'.repeat(32) } }; await render();
    assert.equal(calls.length, parentReads + 1, '上层新结果到达后本面板按新快照读取一次'); blocked('上层新结果已到、本面板读取在途时');
    release(); await render();
    assert.equal(typeof table().props.onDrill, 'function', '读回后定位甘特恢复可点'); assert.equal(pager().props.disabled, false, '读回后分页恢复可点'); assert(selects().every(node => node.props.disabled === false), '读回后筛选排序下拉框恢复可改');
    table().props.onDrill(table().props.data.items[0].drill); assert.equal(drills.length, 1, '读回后定位甘特照常跳转');
    localAPI[section] = async (run, q) => { calls.push(clone(q)); const value = fixture(q, section); value.meta.snapshot_ref = q.snapshot_ref || current; return value; };
    pager().props.onPage(2); await render(); assert.equal(calls.at(-1).snapshot_ref, current, '翻页只续用当前结果的票');
    props.onDrill = undefined;
    localAPI[section] = (run, q, signal) => { calls.push(clone(q)); signals.push(signal); return new Promise(() => {}); };
    nodes(tree).find(node => node.props['aria-label'] === '刷新准备与切换明细').props.onClick(); await render(); nodes(tree).find(node => node.type === 'button' && text(node) === '取消读取').props.onClick(); await render(); assert(signals.at(-1).aborted);
  }
}
async function transport() {
  const responses = [], exportName = '排产方案对比.xlsx';
  routes['GET /api/workbench/v1/scheduling/runs/**'] = () => responses.shift();
  // Backend export (core/services/workbench/run/decision_export.py): attachment with its own filename, XLSX magic bytes and three business headers.
  const download = () => file(Uint8Array.from([0x50, 0x4b, 0x03, 0x04, 0x00]), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    { 'Content-Disposition': "attachment; filename*=UTF-8''" + encodeURIComponent(exportName), 'X-Workbench-Run-Ref': run, 'X-Workbench-Snapshot-Ref': token, 'X-Workbench-Row-Count': '23' });
  for (const section of ['preparation', 'changeovers']) {
    const q = { ...common, machine_ref: machine, page: 2, size: 20, snapshot_ref: token, ...(section === 'preparation' ? { allocation_state: 'unplanned', batch_ref: batch, work_scope: 'remaining' } : { event_side: 'reference' }) };
    responses.push(fixture(q, section)); await A[section](run, A.preparationScope(run, q, section)); assert(network.calls.at(-1).url.pathname.endsWith('/' + section));
    responses.push(download()); const exported = await A.decisionExport(run, { ...q, filter_section: section }, token, 'xlsx', undefined, 'all'); const params = network.calls.at(-1).url.searchParams;
    assert.equal(exported.filename, exportName); assert.equal(exported.row_count, 23);
    assert.equal(params.get('machine_ref'), machine); assert.equal(params.get('filter_section'), section); assert.equal(params.get('snapshot_ref'), token); assert.equal(params.has('page'), false); assert.equal(params.has('size'), false);
    assert.equal(params.get(section === 'preparation' ? 'allocation_state' : 'event_side'), section === 'preparation' ? 'unplanned' : 'reference');
    assert.equal(params.get('work_scope'), section === 'preparation' ? 'remaining' : null); assert.equal(params.get('batch_ref'), section === 'preparation' ? batch : null);
  }
}
async function sameNameMachineContracts() {
  const m2 = ref(201), hiddenRef = ref(202);
  const codes = { [machine]: 'M1', [m2]: 'M2', [hiddenRef]: 'M3' };
  // 1. RunOperationEffort.Effort 渲染设备 / 实际设备 / 计划段设备时用 编码 · 名称
  const split = effort();
  split.machine = { ref: machine, label: '立式加工中心' };
  split.machine_basis = 'saved_arrangement';
  split.arrangement = {
    row_ref: ref(210),
    start,
    end: '2026-12-01T11:00:00',
    machine: split.machine,
    operator: { ref: ref(211), label: '张工' },
    source: 'internal',
    occupied_segments: [
      { role: 'actual', start, end: '2026-12-01T09:00:00', machine: split.machine, operator: { ref: ref(211), label: '张工' } },
      { role: 'planned', start: '2026-12-01T09:00:00', end: '2026-12-01T11:00:00', machine: { ref: m2, label: '立式加工中心' }, operator: { ref: ref(211), label: '张工' } },
    ],
  };
  const effText = text(expand(h(E.Effort, { value: split, showMachines: true, resourceCodes: codes }))).replace(/\s+/g, ' ');
  assert(effText.includes('安排设备 M1 · 立式加工中心'), 'Wave 2: RunOperationEffort 安排设备带业务编码');
  assert(effText.includes('实际设备 M1 · 立式加工中心'), 'Wave 2: RunOperationEffort 实际设备带业务编码');
  assert(effText.includes('计划段设备 M2 · 立式加工中心'), 'Wave 2: RunOperationEffort 计划段设备带业务编码');

  // 2. ChangeoverTable + Overlaps 渲染同名设备带业务编码
  const coData = fixture(common, 'changeovers').data;
  coData.resource_business_codes = codes;
  coData.items[0].machine_ref = machine;
  coData.items[0].machine_label = '立式加工中心';
  coData.summary.after.issues = [{
    code: 'arrangement_conflict',
    machine_ref: m2,
    machine_label: '立式加工中心',
    previous_batch_label: 'B1',
    previous_process_label: '车削',
    previous_start: '2026-12-01T08:00:00',
    previous_end: '2026-12-01T09:00:00',
    next_batch_label: 'B2',
    next_process_label: '精车',
    next_start: '2026-12-01T08:30:00',
    next_end: '2026-12-01T10:00:00',
  }];
  const coText = text(expand(h(P.ChangeoverTable, { data: coData, onDrill() {} })));
  assert(coText.includes('M1 · 立式加工中心'), 'Wave 2: ChangeoverTable 同名设备带业务编码');
  const coDefs = [
    { key: 'type_changeover_count', label: '工种切换', unit: '次', precision: 0 },
    { key: 'changed_machine_count', label: '换型设备', unit: '台', precision: 0 },
  ];
  const overlapText = text(expand(h(P.Summary, { data: coData, section: 'changeovers', definitions: coDefs })));
  assert(overlapText.includes('M2 · 立式加工中心'), 'Wave 2: Overlaps 同名设备带业务编码');

  // 3. 设备下拉选项（含无切换安排隐藏设备）带业务编码
  const local = runtime(), localPrep = getMod(local.window, 'RunDecisionPreparation.jsx'), localAPI = getMod(local.window, 'RunDecisionAPI.js');
  localAPI.changeovers = async (_run, q) => {
    const val = fixture(q, 'changeovers');
    val.data.resource_business_codes = codes;
    val.data.filter_options.machines = [{ ref: machine, label: '立式加工中心' }, { ref: m2, label: '立式加工中心' }];
    val.data.selected_machine = { ref: hiddenRef, label: '立式加工中心', kind: 'machine' };
    return val;
  };
  const paneOverview = { meta: { snapshot_ref: token }, data: { run: { run_ref: run }, scope: coData.scope, metric_definitions: coDefs } };
  const props = { result: paneOverview, stale: false, section: 'changeovers', query: { machine_ref: hiddenRef }, onQuery() {}, onDrill() {}, enabled: true };
  let tree;
  for (let i = 0; i < 3; i++) { tree = local.state.render(() => localPrep.Pane(props)); local.state.flush(); await turns(); }
  const select = nodes(tree).find(n => n.props['aria-label'] === '准备与切换设备');
  const optionTexts = nodes(select).filter(n => n.type === 'option').map(n => text(n));
  assert(optionTexts.includes('M1 · 立式加工中心') && optionTexts.includes('M2 · 立式加工中心'), 'Wave 2: 设备筛选下拉同名设备带业务编码');
  assert(optionTexts.includes('M3 · 立式加工中心（无切换安排）'), 'Wave 2: 隐藏设备下拉选项带业务编码');
}
async function main() { await identities(); await session(); await transport(); await sameNameMachineContracts(); console.log('decision preparation contract: saved target/effort vs AJ execution facts, neutral coverage, exact remaining row/drill, work scope paging/filters/export, retry/cancellation passed'); }
main().catch(error => { console.error(error); process.exitCode = 1; });
