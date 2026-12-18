'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const { routeFetch, file, json, failure, browser, loadTransport, envelope } = require('./route_fetch.cjs');
const { createTreeHost, walk } = require('../_support/hook_host.cjs');
const root = path.resolve(__dirname, '../..'), app = path.join(root, 'frontend/workbench/app');
const names = ['resource-contract.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'FieldContract.js', 'PlanGanttModel.js', 'ResourceControls.jsx', 'RunGenerationContract.js', 'RunHistoryAPI.js', 'RunDecisionMetrics.jsx', 'DecisionHistoryAPI.js', 'TrialContract.js', 'DecisionHistoryChart.jsx', 'DecisionHistoryDetails.jsx', 'DecisionHistoryWorkspace.jsx', 'RunHistoryWorkspace.jsx', 'SchedulingWorkspace.jsx', 'RunHistoryControls.jsx'];
const built = compile({ sources: names.map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })), check_combined: true }).outputs;
const clone = value => JSON.parse(JSON.stringify(value)), ref = n => n.toString(16).padStart(48, '0'), token = 'h'.repeat(32);
const h = (type, props, ...children) => ({ type, props: props || {}, children: children.flat(Infinity).filter(value => value !== null && value !== undefined && value !== false) });
const nodes = tree => !tree || typeof tree !== 'object' ? [] : [tree, ...tree.children.flatMap(nodes)];
const text = tree => tree == null ? '' : typeof tree !== 'object' ? String(tree) : tree.children.map(text).join(' ');
function expand(tree) { if (!tree || typeof tree !== 'object') return tree; if (typeof tree.type === 'function') return expand(tree.type({ ...tree.props, children: tree.children })); return { ...tree, children: tree.children.map(expand) }; }
function hooks() {
  let cursor = 0; const slots = [], effects = [], same = (a, b) => a && b && a.length === b.length && a.every((value, i) => value === b[i]);
  const useEffect = (effect, deps) => { const i = cursor++, old = slots[i]; if (!old || !same(old.deps, deps)) { slots[i] = { deps }; effects.push(effect); } };
  return { React: { createElement: h, Fragment: 'fragment', useId: () => 'history-chart', createContext: value => ({ Provider: 'provider', _currentValue: value }), useContext: context => context._currentValue, Children: { map: (value, apply) => value == null ? value : [value].flat().map(apply) }, cloneElement: (value, props) => ({ ...value, props: { ...value.props, ...props } }), useEffect, useLayoutEffect: useEffect,
    useRef(initial) { const i = cursor++; if (!slots[i]) slots[i] = { current: initial }; return slots[i]; },
    useState(initial) { const i = cursor++; if (!slots[i]) slots[i] = { value: typeof initial === 'function' ? initial() : initial }; return [slots[i].value, value => { slots[i].value = typeof value === 'function' ? value(slots[i].value) : value; }]; },
    useMemo(make, deps) { const i = cursor++; if (!slots[i] || !same(slots[i].deps, deps)) slots[i] = { deps, value: make() }; return slots[i].value; },
    useReducer(reducer, initial) { const [value, setValue] = this.useState(initial); return [value, action => setValue(old => reducer(old, action))]; } },
    render(make) { cursor = 0; return make(); }, flush() { while (effects.length) effects.shift()(); } };
}
const getMod = (win, rel) => win.__wbRuntime.getModule(rel);
function runtime(state = hooks(), extraStubs = {}) {
  const snapshots = [], written = [], document = { hidden: false, activeElement: null };
  const resourceControlsStub = { Button: 'button', Modal: 'modal', Icon: 'icon', Pager: 'pager' };
  const stubHistoryControls = { Button: 'button', ErrorBox: 'error', Filters: 'catalog-filters', Table: 'catalog-table', Pager: 'catalog-pager' };
  const window = {
    document,
    fetch: () => { throw new Error('Unexpected live fetch'); },
    __wbStubs: {
      'ResourceControls.jsx': resourceControlsStub,
      'RunHistoryControls.jsx': stubHistoryControls,
      'WorkbenchReferences.jsx': { WorkbenchReference: 'reference', default: { WorkbenchReference: 'reference' } },
      // written 记每次发布快照时是否真的写出（enabled：主读已落定才写历史条目与侧栏记忆）。
      'WorkbenchPageContext.jsx': { useSnapshot: (value, enabled = true) => { snapshots.push(clone(value)); written.push(enabled); } },
      'RunJobAPI.js': {},
      'RunJobControls.jsx': { Button: 'button' },
      'RunCandidateWorkspace.jsx': 'candidate-workspace',
      'PlanWorkspace.jsx': 'plan-workspace',
      'WorkbenchDatePickerModel.js': { factoryTime: value => value.replace(' ', 'T') },
      ...extraStubs,
    },
  };
  const context = vm.createContext({ React: state.React, window, AbortController, DOMException, URLSearchParams, setTimeout, clearTimeout, document });
  let historyControls;
  for (const output of built) {
    if (output.path === 'ResourceControls.jsx' || output.path === 'RunHistoryControls.jsx') window.__wbRuntime.setStub(output.path, undefined);
    const mod = vm.runInContext(output.code, context, { filename: output.path });
    if (output.path === 'ResourceControls.jsx') {
      resourceControlsStub.EmptyState = mod.EmptyState;
      window.__wbRuntime.setStub('ResourceControls.jsx', resourceControlsStub);
    } else if (output.path === 'RunHistoryControls.jsx') {
      historyControls = { ...mod };
      window.__wbRuntime.setStub('RunHistoryControls.jsx', stubHistoryControls);
    }
  }
  return { context, window, state, snapshots, written, historyControls, resourceControls: resourceControlsStub };
}
const routes = {}, fetch = routeFetch(routes);
const { context: mainContext, window, historyControls } = runtime(), A = getMod(window, 'DecisionHistoryAPI.js'), DecisionHistoryChart = getMod(window, 'DecisionHistoryChart.jsx'), DecisionHistoryDetails = getMod(window, 'DecisionHistoryDetails.jsx'), TrialContract = getMod(window, 'TrialContract.js');
{ browser(mainContext, fetch); loadTransport(mainContext); }
const keys = ['overdue_count', 'machine_utilization_ratio'];
const definitions = [{ key: keys[0], label: '超期批次', group: 'delivery', unit: '批次', precision: 0, improvement: 'lower', scope: 'full_admission', source: 'archived_delivery', common: true, metric_version: 'decision-delivery-v1' },
  { key: keys[1], label: '设备占用比例', group: 'resources', unit: '%', precision: 1, improvement: 'neutral', scope: 'fixed_resource_window', source: 'archived_resource_calendar', common: false, metric_version: 'decision-resource-v5' }];
function metric(value, unit, extra = {}) { return { value, state: value === null ? 'unavailable' : 'complete', known_subtotal: value, known_count: value === null ? 0 : 1, unknown_count: value === null ? 1 : 0, total_count: 1,
  scope: unit === '%' ? 'fixed_resource_window' : 'full_admission', metric_version: unit === '%' ? 'decision-resource-v5' : 'decision-delivery-v1', reason: value === null ? { code: 'not_recorded', message: '原来源未保存。' } : null,
  source: { kind: 'run_archive', ref: ref(1), path: 'saved.metrics' }, unit, member_unit: unit === '%' ? 'machine' : 'batch',
  numerator_hours: unit === '%' && value !== null ? 1 : null, denominator_hours: unit === '%' && value !== null ? 8 : null, unknown_workload_count: 0, ...extra }; }
const windowScope = { mode: 'fixed_days', start: '2026-10-01T08:30:12.250123', end: '2026-10-08T08:30:12.250123', days: 7, anchor: 'source_start', time_basis: 'factory_local', boundary: 'half_open', state: 'available', reason: null,
  cohort: { machine_count: 1, operator_count: 1 } };
function entry(n, value, ratio, occurred = '2026-10-0' + n + 'T10:00:00') {
  return { entry_ref: 'run:' + ref(n), timeline: 'run', source_kind: 'run', label: '保存运行 ' + n, occurred_at: occurred, time_basis: 'accepted_at_factory_local', state: n === 3 ? 'failed' : 'complete',
    identity: { run_ref: ref(n), candidate_ref: ref(n + 10), scenario_ref: null, draft_ref: null, plan_ref: null, plan_version: null, receipt_ref: null, request_key: null },
    times: { accepted_at: occurred, started_at: occurred, finished_at: occurred, adopted_at: null, committed_at_utc: null, schedule_time: null }, baseline: { plan_ref: null, version: 0 },
    source: { kind: 'run', ref: ref(n), state: n === 3 ? 'unavailable' : 'available', reason: n === 3 ? { code: 'failed', message: '保存的计算失败。' } : null },
    scope: { state: 'complete', batch_count: 1, operation_count: 1, demand_hours: 8, reason: null,
      batch_quantity: metric(12, '件', { source: { kind: 'run_archive', ref: ref(n), path: 'Batches.quantity' } }) },
    reading_context: { resource_window: clone(windowScope), metric_basis: 'common_projection' }, metrics: { [keys[0]]: metric(value, '批次'), [keys[1]]: metric(ratio, '%') },
    navigation: [{ label: '查看保存候选', view: 'analysis', context: { run_ref: ref(n), candidate_ref: ref(n + 10) }, enabled: true, reason: null }], issues: [] };
}
const conditionCategoryLabels = {
  scope: '排产范围', batch: '批次交期与数量', requirements: '工序标准需求',
  materials_outsource: '物料与外协', calendar_downtime: '有效日历与停机',
  resource_qualifications: '资源与人员资格', execution_baseline: '报工与正式原安排',
  freeze: '不重排窗口与成员', algorithm: '算法实验设置',
};
function conditionGroup(rows = [], size = 20) {
  const summary = { equal: 0, different: 0, unknown: 0 };
  const byCategory = new Map();
  for (const row of rows) {
    summary[row.state] += 1;
    if (!byCategory.has(row.category)) byCategory.set(row.category, { equal: 0, different: 0, unknown: 0 });
    byCategory.get(row.category)[row.state] += 1;
  }
  const groupState = counts => counts.different ? 'different' : counts.unknown ? 'unknown' : 'equal';
  const categories = [...byCategory.entries()].map(([key, counts]) => ({
    key, label: conditionCategoryLabels[key], state: groupState(counts), summary: counts,
  }));
  return { state: rows.length ? groupState(summary) : 'unknown', summary, categories, rows, page: { number: 1, size, total: rows.length, pages: Math.max(1, Math.ceil(rows.length / size)), has_more: false } };
}
// 排产时间线的保存运行：前五条带着失败、缺项与缺发生时间这些真实形态，其后按天顺排，给翻页用。
const runEntries = (count = 5) => [entry(1, 0, 0), entry(2, 3, 0.125), entry(3, null, null), entry(4, 2, 0.5), entry(5, 0, null, null),
  ...Array.from({ length: count - 5 }, (_, index) => entry(index + 6, 1, 0.25, '2026-10-' + String(index + 6).padStart(2, '0') + 'T10:00:00'))];
function payload(input = {}, all = runEntries()) {
  const q = A.scope({ metric_keys: keys, order: 'asc', ...input });
  const entries = all.slice((q.page - 1) * q.size, q.page * q.size), selected = all.find(row => row.entry_ref === q.selected_entry_ref) || null, reference = all.find(row => row.identity.run_ref === q.reference_run_ref) || null;
  if (q.range_start) all.forEach(row => Object.assign(row.reading_context.resource_window, { mode: 'absolute', start: q.range_start, end: q.range_end, days: null, anchor: 'common_absolute_window' }));
  const filters = clone(q); delete filters.snapshot_ref;
  return { ok: true, schema_version: 1, meta: { request_ref: 'a'.repeat(32), source: 'production', time_basis: 'factory_local', snapshot_ref: q.snapshot_ref || token, as_of: '2026-10-14T12:00:00' }, warnings: [], data: {
    history_version: 'decision-history-v1', filters, entries, page: { number: q.page, size: q.size, total: all.length, pages: Math.max(1, Math.ceil(all.length / q.size)), has_more: q.page * q.size < all.length }, totals: { run: all.length, official: 0, filtered: all.length }, metric_definitions: clone(definitions),
    selection: { entry: selected, reference }, comparison: { mode: q.comparison, conditions: conditionGroup([], q.condition_size), configurations: conditionGroup([], 1), objective: null, metric_deltas: {},
      conclusion: { state: q.comparison === 'observed' ? 'observed' : 'unavailable', message: '保存来源的实际观测。', reason: null, improved_metric_keys: [], worsened_metric_keys: [] } },
    trend: { point_scope: 'current_page', order: 'asc', points: entries.map((row, index) => ({ entry_ref: row.entry_ref, occurred_at: row.occurred_at, time_basis: row.time_basis, label: row.label, state: row.state,
      metrics: row.metrics, scope: row.scope, resource_window: row.reading_context.resource_window, range_changed: index === 3, condition_state: 'not_compared', connections: Object.fromEntries(keys.map(key => [key, index === 1])) })) },
    resource_window: Object.fromEntries(Object.entries(all[0].reading_context.resource_window).filter(([key]) => !['state', 'reason', 'cohort'].includes(key))) } };
}
// 已采用方案时间线：一条试调采用（没有排产编号）和一条候选采用（来源排产是保存运行 2）；对照基准仍是排产时间线上的运行。
function officialAnswer(query) {
  const trial = entry(1, 0, 0), adopted = entry(2, null, 0.125), adoption = { timeline: 'official', state: 'committed', time_basis: 'adopted_at_factory_local' };
  Object.assign(trial, adoption, { source_kind: 'trial_adoption', entry_ref: 'adoption:' + 'b'.repeat(32), label: '试调采用 1', navigation: [], source: { kind: 'trial', ref: ref(70), state: 'available', reason: null } });
  Object.assign(trial.identity, { run_ref: null, candidate_ref: null, scenario_ref: ref(70), draft_ref: ref(71), receipt_ref: 'b'.repeat(32) });
  Object.assign(adopted, adoption, { source_kind: 'candidate_adoption', entry_ref: 'adoption:' + 'c'.repeat(32), label: '候选采用 2' });
  Object.assign(adopted.identity, { plan_ref: ref(80), plan_version: 1, receipt_ref: 'c'.repeat(32) });
  const value = payload(query, [trial, adopted]);
  value.data.selection.reference = runEntries().find(row => row.identity.run_ref === query.reference_run_ref) || null;
  value.data.totals = { run: 5, official: 2, filtered: 2 };
  return value;
}
// 公开的历史走势页：DecisionHistoryWorkspace 挂在共享树宿主上（tests/_support/hook_host.cjs），各组件实例按位置与 key 各自持有状态；
// useQuery、DecisionHistoryAPI 与 transport 都走生产代码，只替换网络应答。answer(query) 按请求给出历史响应；hold() 之后的读取挂起，
// release(failed) 放行，给了失败应答就按它回答。宿主节点的 dom 是页面元素的替身，契约在上面摆出焦点与滚动目标。
const pageReact = (() => { const context = vm.createContext({}); context.self = context; vm.runInContext(fs.readFileSync(path.join(root, 'static/workbench/vendor/react-18.3.1.production.min.js'), 'utf8'), context); return context.React; })();
const pageText = node => node == null || typeof node === 'boolean' ? '' : Array.isArray(node) ? node.map(pageText).join('') : typeof node !== 'object' ? String(node) : pageText(node.children);
const numberParams = ['page', 'size', 'condition_page', 'condition_size', 'resource_window_days'];
function mountHistory(answer, initialContext, { pageContext = {}, onNavigate = () => {} } = {}) {
  const host = createTreeHost(pageReact, { refNode: () => ({ querySelector: () => ({ focus() {} }), querySelectorAll: () => [], getBoundingClientRect: () => ({ height: 0 }) }) });
  const page = runtime({ React: { ...pageReact, ...host.hooks } }), routes = {}, network = routeFetch(routes), saved = browser(page.context, network);
  loadTransport(page.context);
  // 弹窗桩把页脚画进树里，和真实弹窗一样能点到页脚按钮。
  page.resourceControls.Modal = ({ title, children, footer }) => pageReact.createElement('modal', { title }, children, footer);
  const reads = [], held = []; let holding = false;
  routes['GET /api/workbench/v1/scheduling/decision-history'] = call => {
    const query = A.scope(Object.fromEntries(Object.entries(call.query).map(([key, value]) => [key, numberParams.includes(key) ? Number(value) : value])));
    reads.push(query); const value = answer(query);
    return holding ? new Promise(resolve => held.push(failed => resolve(failed || value))) : value;
  };
  const mounted = host.mount(getMod(page.window, 'DecisionHistoryWorkspace.jsx').DecisionHistoryWorkspace, { initialContext, pageContext, onNavigate, renderTopics: () => null });
  const all = () => walk(mounted.tree);
  return { ...page, routes, network, saved, reads, mounted, all,
    button: label => all().find(node => node.type === 'button' && (node.props['aria-label'] === label || pageText(node) === label)),
    labelled: label => all().find(node => node.props['aria-label'] === label),
    pager: label => all().find(node => node.type === 'pager' && node.props.label === label),
    hold() { holding = true; },
    release(failed) { holding = false; held.splice(0).forEach(resolve => resolve(failed)); },
    async settle() {
      for (let round = 0; round < 10; round++) { await mounted.settle(); if (holding || !mounted.tree.props['aria-busy']) return mounted.tree; }
      throw new Error('历史走势页的读取没有结束');
    } };
}
// 键盘事件落在宿主节点自己身上（图表组与记录行都按 event.target 判断来源）。
function press(node, key) { const event = { key, target: node, currentTarget: node, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } }; node.props.onKeyDown(event); return event; }
async function queryAndResponse() {
  let historyAnswer = payload();
  routes['GET /api/workbench/v1/scheduling/decision-history'] = () => historyAnswer;
  const value = historyAnswer, q = value.data.filters; assert.deepEqual((await A.read(q)).data, value.data);
  assert.deepEqual(clone(A.scope({})).metric_keys, ['overdue_count', 'total_tardiness_hours', 'makespan_hours', 'elapsed_seconds']);
  const absolute = A.scope({ range_start: windowScope.start, range_end: windowScope.end }); assert.equal(absolute.range_start, windowScope.start, '共同窗口保留工厂本地微秒');
  for (const wrong of [{ extra: 'ignored' }, { size: 10 }, { condition_size: 7 }, { metric_keys: ['a', 'a'] }, { date_from: '2026-10-01' }, { range_start: windowScope.start }, { selected_entry_ref: ref(1) }]) assert.throws(() => A.scope(wrong));
  for (const key of ['page', 'size', 'condition_page', 'condition_size', 'resource_window_days', 'metric_keys', 'timeline', 'comparison', 'state', 'sort', 'order']) {
    assert.throws(() => A.scope({ [key]: null }), error => error.code === 'invalid_response', '历史查询字段显式传 null 须拒绝：' + key);
  }
  for (const key of ['date_from', 'date_to', 'range_start', 'range_end', 'reference_run_ref', 'selected_entry_ref', 'snapshot_ref']) {
    assert.equal(A.scope({ [key]: null })[key], null, '历史可空过滤与引用字段显式传 null 保持接受：' + key);
  }
  assert.equal(A.context({ query: q }).metric_key, keys[0], '省略 metric_key 取首个指标');
  assert.equal(A.context({ query: q, metric_key: null }).metric_key, keys[0], 'metric_key 显式 null 与后端一致取首个指标');
  assert.throws(() => A.context({ query: q, metric_key: '' }), error => error.code === 'invalid_response', 'metric_key 显式空串与后端一致拒绝');
  assert.throws(() => A.scope({ metric_keys: keys, state: 'success' }), error => error.code === 'invalid_response', '已删除的历史状态值不再被接受');
  assert.equal(A.metricText(metric(0, '小时'), { precision: 2 }), '0 小时'); assert.equal(A.metricText(metric(null, '小时'), { precision: 2 }), '未知'); assert.equal(A.metricText(metric(0.125, '%'), { precision: 1 }), '12.5%');
  const savedOptions = { primary_objective: 'min_weighted_tardiness',
    target_objectives: ['min_weighted_tardiness', 'min_overdue', 'min_changeover'], search_depth_tier: 'standard', algo_mode: 'improve', graph_analysis_mode: 'report' };
  const scope = { start_date: '2026-10-01', end_date: '2026-10-02', ready_check: true, missing_resource_policy: 'auto_assign',
    completed_policy: 'preserve_actuals', batch_count: 1, selection: 'explicit_batches', basis: 'captured_at_run_admission' };
  const run = { run_ref: ref(1), state: 'complete', error: null, accepted_at: '2026-10-01T08:00:00',
    started_at: '2026-10-01T08:00:01', finished_at: '2026-10-01T08:00:11', candidate_count: 2, task_count: 1, counts_final: true, scope_summary: scope };
  for (const [tier, tierLabel] of [['standard', '常规'], ['deep', '深入']]) {
    const options = { ...savedOptions, search_depth_tier: tier }, current = { ...run, scope_summary: { ...scope, run_options: options } }, saved = JSON.stringify(current);
    const shown = text(expand(h(historyControls.Table, { runs: [current], busy: false, onOpen() {} }))).replace(/\s+/g, ' ');
    assert(shown.includes('主目标： 加权拖期更轻') && shown.includes('同时探索： 加权拖期更轻 · 交期优先 · 切换更少'));
    // 算法模式与工序图分析的取值经 WorkbenchTerms 的条件取值词表显示（算法模式取值域同后端 core/models/workbench_terms.py 的
    // ALGO_MODE_LABELS）：report 与关闭等效，界面只写中文。
    assert(shown.includes('搜索深度： ' + tierLabel + ' · 精细计算') && shown.includes('工序图分析： 关闭图搜索（不生成报告）') && !shown.includes('report'));
    assert.equal(JSON.stringify(current), saved, '范围展示使用实际保存选项，不改变原记录');
  }
  const quick = { ...run, scope_summary: { ...scope, run_options: { ...savedOptions, algo_mode: 'greedy' } } };
  assert(text(expand(h(historyControls.Table, { runs: [quick], busy: false, onOpen() {} }))).includes('快速计算'));
  // 列表重读期间：表框标 aria-busy、「查看」锁住；当前读取落定后放开。
  for (const busy of [true, false]) {
    const frame = expand(h(historyControls.Table, { runs: [quick], busy, onOpen() {} }));
    assert.equal(frame.props['aria-busy'], busy || undefined, '排产记录表框按重读状态标 aria-busy');
    assert.equal(nodes(frame).find(node => node.type === 'button' && node.props['aria-label'].startsWith('查看 ')).props.disabled, busy, '重读期间「查看」锁住');
  }
}
async function chartAndDetails() {
  const value = payload(), before = JSON.stringify(value), selected = [], reveals = [], chart = DecisionHistoryChart.Chart({ data: value.data, metricKey: keys[1], selectedEntryRef: value.data.entries[0].entry_ref, onSelect: (row, reveal) => { selected.push(row); reveals.push(reveal); } });
  const records = nodes(chart).filter(node => node.type === 'button' && node.props['data-metric-value'] !== undefined), group = nodes(chart).find(node => node.props.className === 'dh-chart-keyboard');
  assert.deepEqual(records.map(node => node.props['data-metric-value']), [0, 0.125, 0.5]); assert(text(records[1]).includes('12.5%'), '百分比保留原倍率'); assert.equal(nodes(nodes(chart).find(node => node.props.className === 'dh-chart-y-axis')).find(node => node.type === 'span' && text(node) === '25%').props.title, '25%', '轴提示与可见百分数保持同单位');
  assert.deepEqual(nodes(chart).filter(node => node.type === 'line').map(node => node.props['data-gap-count']), [0, 1], '相邻实线、真实缺项虚线');
  assert(text(chart).replace(/\s+/g, ' ').includes('1 条待确认／不适用')); assert.equal(nodes(chart).filter(node => node.props.className === 'dh-chart-missing-entry').length, 2);
  assert.equal(nodes(chart).filter(node => node.type === 'svg').length, 1); assert(!nodes(chart).some(node => ['circle', 'path'].includes(node.type)), 'SVG只承载线段');
  assert(!nodes(chart).find(node => node.props['aria-live'] === 'polite').props.className.includes('visually-hidden'), '当前记录说明可见');
  const event = (key, target) => ({ key, target, currentTarget: group, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } });
  for (const key of ['ArrowRight', 'ArrowDown']) { group.props.onKeyDown(event(key)); assert.strictEqual(selected.at(-1), value.data.entries[1]); } for (const key of ['ArrowLeft', 'ArrowUp']) { group.props.onKeyDown(event(key)); assert.strictEqual(selected.at(-1), value.data.entries[0]); }
  group.props.onKeyDown(event('End')); assert.strictEqual(selected.at(-1), value.data.entries[4]); group.props.onKeyDown(event('Home')); assert.strictEqual(selected.at(-1), value.data.entries[0]); assert.equal(reveals.at(-1), false, '完整points键盘选择包含缺项并保持图位置');
  group.props.onKeyDown(event('Enter')); assert.strictEqual(selected.at(-1), value.data.entries[0]); assert.equal(reveals.at(-1), true);
  const focusedButton = { closest: () => focusedButton, getAttribute: () => records[1].props['data-dh-chart-choice'] }, enter = event('Enter', focusedButton), count = selected.length;
  group.props.onKeyDown(enter); group.props.onKeyDown(enter); assert.equal(selected.length, count + 1); assert.strictEqual(selected.at(-1), value.data.entries[1]); assert.equal(enter.defaultPrevented, true, '原生Enter选择聚焦按钮自身一次并取消native重复click');
  const space = event(' ', focusedButton); group.props.onKeyDown(space); assert.equal(space.defaultPrevented, false); records[1].props.onClick(); assert.equal(selected.length, count + 2); assert.equal(reveals.at(-1), true, 'Space和鼠标沿原生click');
  const summaryEvent = event('Enter', { closest: () => null }); group.props.onKeyDown(summaryEvent); assert.equal(summaryEvent.defaultPrevented, false, '缺项summary保留原生开合');
  const busyChart = DecisionHistoryChart.Chart({ data: value.data, metricKey: keys[1], selectedEntryRef: null, busy: true, onSelect: () => assert.fail('Busy chart selected') }); nodes(busyChart).find(node => node.props.className === 'dh-chart-keyboard').props.onKeyDown(event('End'));
  const countChart = DecisionHistoryChart.Chart({ data: value.data, metricKey: keys[0], selectedEntryRef: value.data.entries[4].entry_ref });
  const untimed = nodes(countChart).find(node => node.props.className === 'dh-chart-untimed'); assert(text(untimed).includes('0 批次'), '缺时间真实值独立保留'); assert.equal(nodes(untimed).filter(node => node.type === 'button').length, 1);
  const lineValue = payload(), actualValues = new Map([[1, 2], [2, 2], [3, 2], [7, 0], [15, 12]]);
  lineValue.data.entries = Array.from({ length: 15 }, (_, index) => { const n = index + 1, row = entry(n, actualValues.has(n) ? actualValues.get(n) : null, 0, n === 2 || n === 3 ? '2026-10-13T02:03:44' : '2026-10-14T02:38:50.246069'); row.label = '保存的第' + n + '次运行'; row.scope.batch_count = n <= 3 ? 6 : n === 7 ? 11 : 12; return row; });
  lineValue.data.trend.points = lineValue.data.entries.map((row, index, list) => ({
    ...value.data.trend.points[0],
    entry_ref: row.entry_ref,
    label: row.label,
    occurred_at: row.occurred_at,
    metrics: row.metrics,
    scope: row.scope,
    connections: {
      [keys[0]]: index > 0 && list[index - 1].metrics[keys[0]].value !== null && row.metrics[keys[0]].value !== null,
      [keys[1]]: index > 0,
    },
  }));
  Object.assign(lineValue.data.entries[5].metrics[keys[0]], { state: 'partial', known_count: 18, known_subtotal: 3, unknown_count: 2 }); lineValue.data.entries[5].scope.batch_count = 21;
  const lineChart = DecisionHistoryChart.Chart({ data: lineValue.data, metricKey: keys[0], selectedEntryRef: lineValue.data.entries[2].entry_ref, onSelect: row => selected.push(row) });
  const lineRecords = nodes(lineChart).filter(node => node.props.className === 'dh-chart-entry'), lines = nodes(lineChart).filter(node => node.type === 'line');
  assert.deepEqual(lineRecords.map(node => node.props['data-metric-value']), [2, 2, 2, 0, 12]); assert.deepEqual(lines.map(node => node.props['data-gap-count']), [0, 0, 3, 7]);
  assert.equal(lines[0].props.x2, lines[1].props.x1); assert.equal(lines[0].props.y2, lines[1].props.y1); assert.equal(lines[0].props.x2 - lines[0].props.x1, lines[1].props.x2 - lines[1].props.x1, '同时间两条分别占等距位置');
  lineRecords[1].props.onClick(); assert.strictEqual(selected.at(-1), lineValue.data.entries[1]); lineRecords[2].props.onClick(); assert.strictEqual(selected.at(-1), lineValue.data.entries[2]);
  assert(text(lineRecords[1]).includes('保存的第2次运行') && text(lineRecords[1]).includes('共 6 批')); assert(text(lineChart).replace(/\s+/g, ' ').includes('3 条待确认／不适用') && text(lineChart).replace(/\s+/g, ' ').includes('7 条待确认／不适用'));
  assert(text(nodes(lineChart).find(node => node.props.className === 'dh-chart-missing-entry' && node.props['data-entry-ref'] === 'run:' + ref(6))).includes('已知 3 批次，另有 2 批待确认'));
  const partialChart = DecisionHistoryChart.Chart({ data: lineValue.data, metricKey: keys[0], selectedEntryRef: lineValue.data.entries[5].entry_ref }); assert(text(nodes(partialChart).find(node => node.props['aria-live'] === 'polite')).includes('已知 3 批次，另有 2 批待确认'), '缺项行与当前摘要沿同一实际粒度');
  const compared = clone(lineValue); compared.data.comparison.mode = 'same_conditions'; compared.data.selection.reference = compared.data.entries[2]; compared.data.trend.points.forEach(point => { point.connections[keys[0]] = true; point.range_changed = true; });
  const comparedChart = DecisionHistoryChart.Chart({ data: compared.data, metricKey: keys[0], selectedEntryRef: compared.data.entries[1].entry_ref });
  assert.deepEqual(nodes(comparedChart).filter(node => node.type === 'line').map(node => clone(node.props)), lines.map(node => clone(node.props)), '对照不改变原值连线');
  assert.deepEqual(nodes(comparedChart).filter(node => node.props.className === 'dh-chart-point-space').map(node => clone(node.props.style)), nodes(lineChart).filter(node => node.props.className === 'dh-chart-point-space').map(node => clone(node.props.style)), '对照不改变原值点位置');
  const changedBasis = clone(lineValue); changedBasis.data.trend.points[1].metrics[keys[0]].metric_version = 'other-version'; changedBasis.data.trend.points[4].metrics[keys[0]].unit = '小时'; changedBasis.data.trend.points[8].metrics[keys[0]].scope = 'other-scope';
  const changedChart = DecisionHistoryChart.Chart({ data: changedBasis.data, metricKey: keys[0], selectedEntryRef: null }); assert.equal(nodes(changedChart).filter(node => node.type === 'line').length, 0, '端点版本变化、中途单位和scope变化均断线');

  // D1: 稳定性指标 comparison_baseline 非空一致判定与图/详情基准说明。
  {
    const stabKey = 'changed_operation_count';
    const stabDef = { key: stabKey, label: '安排变化工序数', group: 'stability', unit: '道工序', precision: 0, improvement: 'lower', scope: 'full_admission', source: 'raw_tasks', common: false, metric_version: 'decision-stability-v1' };
    const candA = 'candidate:' + ref(61), candB = 'candidate:' + ref(62), planC = 'plan:' + ref(63);
    assert.equal(A.sameMetricDefinition(metric(0, '道工序', { comparison_baseline: candA }), metric(2, '道工序', { comparison_baseline: candA })), true);
    assert.equal(A.sameMetricDefinition(metric(0, '道工序', { comparison_baseline: candA }), metric(0, '道工序', { comparison_baseline: candB })), false);
    assert.equal(A.sameMetricDefinition(metric(0, '道工序', { comparison_baseline: candA }), metric(0, '道工序')), false);

    const stabData = payload({ metric_keys: [stabKey] }).data;
    stabData.metric_definitions = [stabDef];
    const mkStabEntry = (n, sourceKind, val, baseline, occurred = '2026-10-0' + n + 'T10:00:00') => {
      const row = entry(n, 0, 0, occurred);
      row.source_kind = sourceKind;
      row.label = '稳定性条目 ' + n;
      const extra = { scope: 'full_admission', metric_version: stabDef.metric_version, ...(baseline !== undefined ? { comparison_baseline: baseline } : {}) };
      row.metrics = { [stabKey]: metric(val, '道工序', extra) };
      return row;
    };
    const e1 = mkStabEntry(1, 'run', 0, candA);
    const e2 = mkStabEntry(2, 'trial_adoption', 2, candA); // 与 e1 同基准 -> 实线
    const e3 = mkStabEntry(3, 'run', 0, candB);            // 异推荐候选 -> 断线
    const e4 = mkStabEntry(4, 'run', null, undefined);     // 缺失点（未记录结果不含 comparison_baseline）
    const e5 = mkStabEntry(5, 'trial_adoption', 0, planC); // 跨缺项且异基准 -> 断线
    stabData.entries = [e1, e2, e3, e4, e5];
    stabData.trend.points = stabData.entries.map((row, idx, list) => ({
      entry_ref: row.entry_ref, occurred_at: row.occurred_at, time_basis: row.time_basis, label: row.label, state: row.state,
      metrics: row.metrics, scope: row.scope, resource_window: row.reading_context.resource_window, range_changed: false,
      condition_state: 'not_compared',
      connections: { [stabKey]: idx > 0 && A.sameMetricDefinition(list[idx - 1].metrics[stabKey], row.metrics[stabKey]) },
    }));
    const stabChart = DecisionHistoryChart.Chart({ data: stabData, metricKey: stabKey, selectedEntryRef: e2.entry_ref });
    const stabLines = nodes(stabChart).filter(node => node.type === 'line');
    assert.equal(stabLines.length, 1, '仅同非空 comparison_baseline 相邻点连线，异基准相邻 0->0 与跨缺项均断线');
    assert.equal(stabLines[0].props['data-from-entry'], e1.entry_ref);
    assert.equal(stabLines[0].props['data-to-entry'], e2.entry_ref);
    const stabButtons = nodes(stabChart).filter(node => node.props.className === 'dh-chart-entry');
    assert(stabButtons[0].props.title.includes('对照基准：本运行推荐候选（' + ref(61).slice(0, 8) + '）'));
    assert(stabButtons[1].props.title.includes('对照基准：试调来源候选（' + ref(61).slice(0, 8) + '）'));
    assert(stabButtons[3].props.title.includes('对照基准：试调来源正式计划（' + ref(63).slice(0, 8) + '）'));
    assert(text(nodes(stabChart).find(node => node.props['aria-live'] === 'polite')).includes('对照基准：试调来源候选（' + ref(61).slice(0, 8) + '）'));

    stabData.selection = { entry: e5, reference: e1 };
    stabData.comparison.metric_deltas = { [stabKey]: { value: null, state: 'different_coverage', direction: 'neutral', reference_value: 0, selected_value: 0, reason: { code: 'history_stability_baseline_changed', message: '两侧安排变化指标的对照基准不同。' } } };
    const stabDetail = expand(h(DecisionHistoryDetails.Details, { data: stabData, query: stabData.filters, onOpen() {}, onQuery() {} }));
    const stabDetailText = text(stabDetail).replace(/\s+/g, ' ');
    assert(stabDetailText.includes('对照基准：试调来源正式计划（' + ref(63).slice(0, 8) + '）'));
    assert(stabDetailText.includes('对照基准：本运行推荐候选（' + ref(61).slice(0, 8) + '）'));
  }
  const zeroPair = payload(); for (const index of [0, 1]) Object.assign(zeroPair.data.entries[index].metrics[keys[1]], { value: 0, known_subtotal: 0, state: 'not_applicable' });
  routes['GET /api/workbench/v1/scheduling/decision-history'] = () => zeroPair;
  assert.deepEqual((await A.read(zeroPair.data.filters)).data, zeroPair.data, '数值0的not_applicable仍沿原service合同读取');
  let zeroChart = DecisionHistoryChart.Chart({ data: zeroPair.data, metricKey: keys[1], selectedEntryRef: zeroPair.data.entries[0].entry_ref }); assert.equal(nodes(zeroChart).filter(node => node.type === 'button' && node.props['data-metric-value'] === 0).length, 2);
  zeroPair.data.trend.points.forEach(point => Object.assign(point.metrics[keys[1]], { value: 0, known_subtotal: 0, state: 'complete' })); zeroChart = DecisionHistoryChart.Chart({ data: zeroPair.data, metricKey: keys[1], selectedEntryRef: null });
  assert.equal(nodes(zeroChart).filter(node => node.type === 'button' && node.props['data-metric-value'] === 0).length, 4); assert.equal(nodes(zeroChart).filter(node => node.type === 'line').length, 3); assert(nodes(zeroChart).filter(node => node.type === 'line').every(node => node.props.y1 === 210 && node.props.y2 === 210), '全0保持0点和水平线');
  const smallCounts = clone(value); smallCounts.data.trend.points[1].metrics[keys[0]].value = 1;
  const smallChart = DecisionHistoryChart.Chart({ data: smallCounts.data, metricKey: keys[0], selectedEntryRef: null }), tickLabels = nodes(nodes(smallChart).find(node => node.props.className === 'dh-chart-y-axis')).filter(node => node.type === 'span').map(text);
  assert.deepEqual(tickLabels, ['0', '1', '2'], '小计数刻度是互异整数');
  const unavailable = clone(value); unavailable.data.trend.points.forEach(point => Object.assign(point.metrics[keys[0]], { value: null, state: 'unavailable', known_count: 0, known_subtotal: 0 }));
  Object.assign(unavailable.data.trend.points[1].metrics[keys[0]], { state: 'partial', known_count: 1, known_subtotal: 0, unknown_count: 1 });
  let missingChart = DecisionHistoryChart.Chart({ data: unavailable.data, metricKey: keys[0], selectedEntryRef: unavailable.data.entries[0].entry_ref });
  assert(text(missingChart).includes('本页没有可绘制的数值')); assert.equal(nodes(missingChart).filter(node => node.props.className === 'dh-chart-entry').length, 0);
  const missingRows = nodes(missingChart).filter(node => node.props.className === 'dh-chart-missing-entry'); assert(!text(missingRows[0]).includes('已知')); assert(text(missingRows[1]).includes('已知 0 批次'), 'known_count为0不报0小计，有真实已知0则保留');
  assert(!nodes(missingChart).find(node => node.props['aria-live'] === 'polite').props.className.includes('visually-hidden')); assert(text(nodes(missingChart).find(node => node.props['aria-live'] === 'polite')).includes('待确认'));
  const placeholder = clone(value), placeholderRef = placeholder.data.entries[0].entry_ref;
  Object.assign(placeholder.data.trend.points[0].metrics[keys[0]], { value: null, state: 'unavailable', known_count: 0, known_subtotal: null, unknown_count: 1, total_count: 1, member_unit: 'record',
    reason: { code: 'history_metric_not_recorded', message: '保存来源未记录此指标。' } });
  const placeholderChart = DecisionHistoryChart.Chart({ data: placeholder.data, metricKey: keys[0], selectedEntryRef: placeholderRef });
  for (const shown of [nodes(placeholderChart).find(node => node.props.className === 'dh-chart-missing-entry' && node.props['data-entry-ref'] === placeholderRef), nodes(placeholderChart).find(node => node.props['aria-live'] === 'polite')]) {
    assert(text(shown).includes('1 项待确认') && !text(shown).includes('record'), '历史占位的计数对象 record 显示为中文“项”');
  }
  assert.equal(JSON.stringify(value), before, '绘图与百分比格式不改业务DTO');
  let timeReads = 0, definitionReads = 0;
  const instant = getMod(window, 'PointGanttModel.js').instant, sameDefinition = A.sameMetricDefinition;
  const memoRuntime = runtime(hooks(), {
    'PointGanttModel.js': { instant: (...args) => { timeReads++; return instant(...args); } },
    'DecisionHistoryAPI.js': { sameMetricDefinition: (...args) => { definitionReads++; return sameDefinition(...args); } },
  });
  const memoChartMod = getMod(memoRuntime.window, 'DecisionHistoryChart.jsx'), memoSelected = [];
  const memoChart = selectedEntryRef => memoRuntime.state.render(() => memoChartMod.Chart({
    data: value.data, metricKey: keys[1], selectedEntryRef, onSelect: row => memoSelected.push(row) }));
  const initialChart = memoChart(value.data.entries[0].entry_ref), selectedChart = memoChart(value.data.entries[3].entry_ref);
  assert.equal(timeReads, value.data.trend.points.length); assert.equal(definitionReads, value.data.trend.points.length - 1);
  assert.deepEqual(nodes(initialChart).filter(node => node.type === 'line').map(node => clone(node.props)),
    nodes(selectedChart).filter(node => node.type === 'line').map(node => clone(node.props)));
  assert(nodes(initialChart).find(node => node.props['data-entry-ref'] === value.data.entries[0].entry_ref).props['aria-pressed']);
  assert(nodes(selectedChart).find(node => node.props['data-entry-ref'] === value.data.entries[3].entry_ref).props['aria-pressed']);
  assert(text(nodes(selectedChart).find(node => node.props['aria-live'] === 'polite')).includes(value.data.entries[3].label));
  nodes(selectedChart).find(node => node.props['data-entry-ref'] === value.data.entries[1].entry_ref).props.onClick();
  assert.strictEqual(memoSelected[0], value.data.entries[1]);
  assert.equal(JSON.stringify(value), before);
  const selectedData = payload({ selected_entry_ref: 'run:' + ref(2) }).data, opened = [], changes = [];
  let detail = expand(h(DecisionHistoryDetails.Details, { data: selectedData, query: selectedData.filters, onOpen: target => opened.push(target), onQuery: (...args) => changes.push(args) }));
  const source = expand(h(DecisionHistoryDetails.Sources, { data: selectedData, result: payload() })); assert(text(source).includes('当时无正式计划')); assert(!text(source).includes('第 0 版')); assert(text(detail).replace(/\s+/g, ' ').includes('批次原数量合计 12 件'));
  assert(!nodes(detail).some(node => node.props['aria-label'] === '八类生产条件判断'), '无基准业务走势不铺未知对照');
  // 指标范围与方案对比同一张表：设备占用比例统计“当前时间范围和设备、人员”。
  assert.deepEqual(nodes(detail).filter(node => node.props.className === 'dh-metric-scope').map(node => text(node).trim()), ['当前时间范围和设备、人员']);
  assert.equal(nodes(detail).filter(node => node.type === 'p' && text(node).startsWith('已知小计')).length, 0, '完整已知值默认只呈现一次');
  nodes(detail).find(node => node.type === 'button' && text(node) === '查看保存候选').props.onClick(); assert.strictEqual(opened[0], selectedData.selection.entry.navigation[0]);
  const capacity = clone(selectedData), availableKey = 'machine_available_hours', cvKey = 'machine_balance_cv';
  capacity.metric_definitions.push({ ...definitions[1], key: availableKey, label: '设备可排总时长', unit: '小时' }, { ...definitions[1], key: cvKey, label: '设备占用分布差异', unit: '比值' });
  capacity.selection.entry.metrics[availableKey] = metric(8, '小时'); capacity.selection.entry.metrics[cvKey] = metric(0.2, '比值', { numerator_hours: 1, denominator_hours: 8 });
  let capacityDetail = expand(h(DecisionHistoryDetails.Details, { data: capacity, query: capacity.filters, onQuery() {}, onOpen() {} }));
  const capacityTable = nodes(capacityDetail).find(node => node.type === 'table' && node.props['aria-label'] === '所选资源容量与分母');
  assert.equal(nodes(capacityTable).filter(node => node.type === 'tr').length, 2, '同类比值依据只呈现一份共享窗口容量'); assert(text(capacityTable).includes('窗口班内已占') && text(capacityTable).includes('窗口可排总时长'));
  // 详情里的指标、资源容量与生产条件表都是标准表框，表头按 data-sticky-head 吸顶（行头 tbody th 不吸顶）。
  const stickyFrames = tree => Object.fromEntries(nodes(tree).filter(node => String(node.props.className).split(' ').includes('wb-table-frame'))
    .map(node => [node.props.className.replace('wb-table-frame ', ''), node.props['data-sticky-head'] === true]));
  assert.deepEqual(stickyFrames(capacityDetail), { 'dh-metric-table': true, 'dh-gate-table': true }, '指标表与资源容量表的表头吸顶走标准表框');
  capacity.metric_definitions = capacity.metric_definitions.filter(row => row.key === availableKey); capacity.selection.entry.metrics = { [availableKey]: capacity.selection.entry.metrics[availableKey] };
  capacityDetail = expand(h(DecisionHistoryDetails.Details, { data: capacity, query: capacity.filters, onQuery() {}, onOpen() {} }));
  assert(!nodes(capacityDetail).some(node => node.type === 'table' && node.props['aria-label'] === '所选资源容量与分母'), '已知绝对工时不冒充未知比值容量依据');
  const side = value => ({ present: true, state: 'known', value, source: { kind: 'run_archive', ref: ref(2), path: 'saved.production' }, reason: null });
  selectedData.comparison.mode = 'same_conditions'; selectedData.selection.reference = selectedData.entries[0];
  selectedData.comparison.metric_deltas[keys[1]] = { value: -0.00001, state: 'comparable', direction: 'neutral', reference_value: 0.12501, selected_value: 0.125, reason: null };
  // R8-A9: 真实契约行覆盖合法 0、pinned=false、已知空值（reviewed_quantity=null -> 空值，hold_window=null -> 不设）、
  // 排队态未知冻结成员行（entity=frozen_members, field=availability, present=true, state=unknown, value=null -> 待确认+原因，不误判“空值”）以及 present=false（未保存）。
  const rows = [
    { category: 'execution_baseline', entity: { key: ref(101), label: 'B1 · 10 车削' }, field: 'known_completed_quantity', state: 'different', before: side(0), after: side(5) },
    { category: 'batch', entity: { key: ref(101), label: 'B1' }, field: 'pinned', state: 'different', before: side(false), after: side(true) },
    { category: 'materials_outsource', entity: { key: ref(101) + ':material:' + ref(102) + ':stage:before_start', label: 'M-1' }, field: 'reviewed_quantity', state: 'different', before: side(null), after: side(10) },
    { category: 'freeze', entity: { key: 'planning', label: '本次不重排时段' }, field: 'hold_window', state: 'different', before: side(null), after: side({ start: '2026-09-09T08:00:00', end: '2026-09-10T08:00:00' }) },
    {
      category: 'freeze', entity: { key: 'frozen_members', label: '保存资料' }, field: 'availability', state: 'unknown',
      before: { present: false, state: 'known', value: null, source: { kind: 'run', ref: ref(1), path: 'raw_tasks' }, reason: null },
      after: { present: true, state: 'unknown', value: null, source: { kind: 'run', ref: ref(2), path: 'raw_tasks' }, reason: { code: 'not_recorded', message: '原保存资料缺少这一项，条件未知。' } },
    },
  ];
  selectedData.comparison.conditions = conditionGroup(rows);
  detail = expand(h(DecisionHistoryDetails.Details, { data: selectedData, query: selectedData.filters, onOpen: target => opened.push(target), onQuery: (...args) => changes.push(args) }));
  const visible = text(detail).replace(/\s+/g, ' '), savedSides = nodes(detail).filter(node => node.props['data-history-saved-state']);
  for (const preview of ['0', '否', '空值', '不设']) assert(savedSides.some(node => node.props['data-history-saved-state'] === 'known' && node.props['data-history-value-present'] === true && text(node) === preview), '真实0/false/已知null/不设保持已知原含义：' + preview);
  const condTableRows = nodes(nodes(detail).find(node => node.type === 'table' && node.props['aria-label'] === '生产条件')).filter(node => node.props['data-history-condition-state']);
  assert.equal(stickyFrames(detail)['dh-condition-table'], true, '生产条件表的表头吸顶走标准表框');
  const frozenAvailRow = condTableRows[4];
  assert.equal(text(frozenAvailRow.children[1]).trim(), '资料可用性');
  assert.equal(text(frozenAvailRow.children[2]).trim(), '未保存', 'present=false 时显示“未保存”');
  assert(text(frozenAvailRow.children[3]).includes('待确认') && text(frozenAvailRow.children[3]).includes('原保存资料缺少这一项，条件未知。') && !text(frozenAvailRow.children[3]).includes('空值'), 'present=true 且 state=unknown、value=null 时显示“待确认”及原因，不得被 value===null 抢先判成“空值”');
  assert(visible.includes('减少不到 0.1 个百分点'), '微小非0百分比差值保留原倍率和百分点含义');
  const conditionDetails = nodes(detail).find(node => node.type === 'details' && text(node).startsWith('生产条件详情')); assert(conditionDetails && conditionDetails.props.open !== true, '完整条件和分页默认收起');
  const pager = nodes(conditionDetails).find(node => node.type === 'pager'); pager.props.onPage(2); pager.props.onSize(50); assert.deepEqual(clone(changes), [[{ condition_page: 2 }, true], [{ condition_page: 1, condition_size: 50 }, true]]);
  const equalData = clone(selectedData); equalData.comparison.conditions.summary = { equal: 533, different: 0, unknown: 0 }; equalData.comparison.conditions.categories = [];
  detail = expand(h(DecisionHistoryDetails.Details, { data: equalData, query: equalData.filters, onOpen() {}, onQuery() {} })); assert(text(detail).replace(/\s+/g, ' ').includes('生产条件相同，共 533 项'), '相同条件总数使用全量summary');
  // 生产条件的文本取值按字段查词表：受控枚举显示中文，资料行的 status 取启停状态；图号、分件编号这类自由文本照原值。
  const valueRows = [['batch', 'priority', 'normal', 'urgent'], ['batch', 'ready_status', 'yes', 'partial'],
    ['requirements', 'source', 'internal', 'external'], ['scope', 'missing_resource_policy', 'auto_assign', 'exclude'],
    ['scope', 'completed_policy', 'preserve_actuals', 'preserve_actuals'], ['resource_qualifications', 'status', 'active', 'maintain'], ['materials_outsource', 'status', 'active', 'inactive'],
    ['materials_outsource', 'part_no', 'yes', 'no'], ['requirements', 'piece_id', 'internal', 'partial'], ['batch', 'priority', 'normal', 'later'],
    ['batch', 'due_date', '9999-12-31', '2026-10-20'],
    ['materials_outsource', 'reviewed_quantity', 10, 12], ['materials_outsource', 'quantity_review_required', false, true]]
    .map(([category, field, before, after], index) => ({ category, entity: { key: ref(120 + index), label: '保存条件' }, field, state: 'different', before: side(before), after: side(after) }));
  const valueData = clone(selectedData); valueData.comparison.conditions = conditionGroup(valueRows);
  const valueTable = nodes(expand(h(DecisionHistoryDetails.Details, { data: valueData, query: valueData.filters, onOpen() {}, onQuery() {} })))
    .find(node => node.type === 'table' && node.props['aria-label'] === '生产条件');
  const renderedValueRows = nodes(valueTable).filter(node => node.props['data-history-condition-state']);
  assert.deepEqual(renderedValueRows.map(row => [text(row.children[2]), text(row.children[3])]), [
    ['普通', '急件'], ['齐套', '部分齐套'], ['自制', '外协'], ['自动分配', '暂不排'], ['保留开工和完工记录', '保留开工和完工记录'],
    ['启用', '停机'], ['启用', '停用'], ['yes', 'no'], ['internal', 'partial'], ['普通', '其他取值'],
    ['未指定交期', '2026-10-20'],
    ['10', '12'], ['否', '是']]);
  assert.deepEqual(renderedValueRows.slice(-2).map(row => text(row.children[1])), ['已核对批次数量', '待重新核对用料']);
  const strategyFields = [
    ['primary_objective', 'min_overdue', 'min_weighted_tardiness', '主目标'],
    ['target_objectives', ['min_overdue', 'min_tardiness', 'min_changeover'], ['min_weighted_tardiness', 'min_overdue', 'min_changeover'], '同时探索方向'],
    ['search_depth_tier', 'standard', 'deep', '搜索深度']
  ];
  const oldFields = [['objective', 'min_overdue', '优化目标'], ['search_depth_tier', 'standard', '搜索深度']];
  const optionRows = strategyFields.map(([field, before, after]) => ({ category: 'algorithm', entity: { key: 'run_options', label: '本次保存的优化策略和搜索深度' }, field, state: 'different',
    before: side(before), after: side(after) }));
  const historicalRows = oldFields.map(([field, value]) => ({ category: 'algorithm', entity: { key: 'archived_settings', label: '原保存算法设置' }, field, state: 'equal', before: side(value), after: side(value) }));
  const optionsData = clone(selectedData), summary = { equal: historicalRows.length, different: optionRows.length, unknown: 0 };
  optionsData.comparison.configurations = { ...conditionGroup([...optionRows, ...historicalRows], optionRows.length + historicalRows.length), summary,
    categories: [{ key: 'algorithm', label: '算法实验设置', state: 'different', summary }] };
  const optionDetail = expand(h(DecisionHistoryDetails.Details, { data: optionsData, onOpen() {}, onQuery() {} }));
  const changedTable = nodes(optionDetail).find(node => node.type === 'table' && node.props['aria-label'] === '算法设置变化');
  const changedRows = nodes(changedTable).filter(node => node.props['data-history-condition-state']);
  assert.deepEqual(changedRows.map(row => text(row.children[1])), strategyFields.map(row => row[3]), '主目标、目标集合和搜索深度各自保留独立条件项');
  assert(text(changedRows[0]).includes('交期优先') && text(changedRows[0]).includes('加权拖期更轻'));
  assert(text(changedRows[1]).includes('交期优先 · 拖期更轻 · 切换更少') && text(changedRows[1]).includes('加权拖期更轻 · 交期优先 · 切换更少'));
  assert.equal(text(changedRows[2].children[2]), '常规'); assert.equal(text(changedRows[2].children[3]), '深入'); assert.equal(text(changedRows[2].children[4]), '有变化');
  const sameTable = nodes(optionDetail).find(node => node.type === 'table' && node.props['aria-label'] === '相同设置');
  const sameRows = nodes(sameTable).filter(node => node.props['data-history-condition-state']);
  assert.deepEqual(sameRows.map(row => text(row.children[1])), oldFields.map(row => row[2]), '目标和搜索深度保留原标签');
  assert.equal(text(sameRows[0].children[3]), '交期优先', '保存的目标名经目标词表显示中文，不显示内部码');

  // R6-A7 / R7-A9 / R8-A9 / #37：Python 包装（test_ui_refinement_node_contracts.py）跑一段真实排产与试调采用，把真实历史详情里
  // 生产条件与算法设置两组出现的全部字段、两个目标的生产评分顺序（best_score_schema_for_spec）经环境变量传进来；经条件明细的真实渲染核对：
  // 后端会写出的每个条件字段都显示中文条件名，目标评分顺序逐项显示后端登记的分量中文名。
  const backendMeta = JSON.parse(process.env.WORKBENCH_HISTORY_CONDITION_FIELDS);
  const unsaved = { present: false, state: 'unknown', value: null, source: { kind: 'empty', ref: null, path: null }, reason: null };
  const labelRows = backendMeta.fields.map((field, index) => ({ category: 'batch', entity: { key: ref(300 + index), label: '保存条件' }, field, state: 'unknown', before: unsaved, after: unsaved }));
  const labelData = clone(selectedData); labelData.comparison.conditions = conditionGroup(labelRows, labelRows.length);
  const labelTable = nodes(expand(h(DecisionHistoryDetails.Details, { data: labelData, query: labelData.filters, onOpen() {}, onQuery() {} })))
    .find(node => node.type === 'table' && node.props['aria-label'] === '生产条件');
  const renderedFieldLabels = nodes(labelTable).filter(node => node.props['data-history-condition-state']).map(row => text(row.children[1]).trim());
  assert.equal(renderedFieldLabels.length, backendMeta.fields.length);
  const unlabeledFields = backendMeta.fields.filter((_field, index) => !/[\u4e00-\u9fff]/.test(renderedFieldLabels[index]));
  assert.deepEqual(unlabeledFields, [], '真实历史响应里有未登记中文标签的字段');
  // 两个目标的真实评分顺序与分量中文名都取自 core/models/objective.py 的 best_score_schema_for_spec：首项同为未安排工序，其后顺序不同。
  const scoreSchemas = backendMeta.score_schemas;
  const scoreSide = name => side({ name, field_order: scoreSchemas[name].map(([key]) => key) });
  const scoreText = (label, name) => label + '（评分顺序：' + scoreSchemas[name].map(([, part]) => part).join(' → ') + '）';
  assert.equal(scoreSchemas.min_overdue[0][0], 'failed_ops'); assert.equal(scoreSchemas.min_changeover[0][0], 'failed_ops');
  assert.notDeepEqual(scoreSchemas.min_overdue, scoreSchemas.min_changeover);

  // 真实字段 present=false & state=unknown（如正式版试调未记录的 completed_policy）显示“未保存”与原因。
  const unrecordedPolicyRow = {
    category: 'scope', entity: { key: 'planning', label: '本次排产' }, field: 'completed_policy', state: 'unknown',
    before: side('preserve_actuals'),
    after: { present: false, state: 'unknown', value: null, source: { kind: 'trial', ref: ref(2), path: null }, reason: { code: 'not_recorded', message: '原保存资料缺少这一项，条件未知。' } },
  };
  // R7-A9: objective 结构化保存值与 hold_window 窗口/不设可读展示，不出现“字段记录”。
  // 试调不重排时段总是已知（归档只记 hold_window，恒为已知），不再手造“不重排策略未确认”的未知行（#10）。
  const holdWindowRows = [
    {
      category: 'freeze', entity: { key: 'planning', label: '本次不重排时段' }, field: 'hold_window', state: 'different',
      before: side({ start: '2026-09-09T08:00:00', end: '2026-09-10T08:00:00' }),
      after: side(null),
    },
    unrecordedPolicyRow,
  ];
  const r7Data = clone(selectedData);
  r7Data.comparison.conditions = {
    ...conditionGroup(holdWindowRows, holdWindowRows.length),
    categories: [
      { key: 'freeze', label: '不重排窗口与成员', state: 'different', summary: { equal: 0, different: 1, unknown: 0 } },
      { key: 'scope', label: '排产范围', state: 'unknown', summary: { equal: 0, different: 0, unknown: 1 } },
    ],
  };
  r7Data.comparison.configurations = {
    ...conditionGroup([], 1),
    categories: [{ key: 'algorithm', label: '算法实验设置', state: 'equal', summary: { equal: 0, different: 0, unknown: 0 } }],
  };
  r7Data.comparison.objective = {
    category: 'algorithm', entity: { key: 'objective', label: '优化目标' }, field: 'objective', state: 'different',
    before: scoreSide('min_overdue'), after: scoreSide('min_changeover'),
  };
  const r7Detail = expand(h(DecisionHistoryDetails.Details, { data: r7Data, query: r7Data.filters, onOpen() {}, onQuery() {} }));
  const r7CondRows = nodes(nodes(r7Detail).find(node => node.type === 'table' && node.props['aria-label'] === '生产条件')).filter(node => node.props['data-history-condition-state']);
  assert.equal(text(r7CondRows[0].children[2]).trim(), '2026-09-09 08:00:00 至 2026-09-10 08:00:00', 'hold_window 对象按 WorkbenchTerms.hold_window 展示起止时段');
  assert.equal(text(r7CondRows[0].children[3]).trim(), '不设', 'hold_window 已知 null 显示“不设”而非“空值”');
  assert(text(r7CondRows[1].children[3]).includes('未保存') && text(r7CondRows[1].children[3]).includes('原保存资料缺少这一项，条件未知。'), 'present=false 且 unknown 时显示“未保存”及原因');
  const r7ObjTable = nodes(r7Detail).find(node => node.type === 'table' && node.props['aria-label'] === '优化目标');
  const r7ObjRow = nodes(r7ObjTable).find(node => node.props['data-history-condition-state']);
  assert.equal(text(r7ObjRow.children[2]).trim(), scoreText('交期优先', 'min_overdue'), '评分分量中文名与 core/models/objective.py 逐项一致');
  assert.equal(text(r7ObjRow.children[3]).trim(), scoreText('切换更少', 'min_changeover'), '评分顺序按保存的分量顺序写出');
  assert(!text(r7Detail).includes('字段记录'), '结构化 objective 与 hold_window 不再退回“字段记录”');

  const r7UnrecordedObj = clone(r7Data);
  r7UnrecordedObj.comparison.objective = {
    category: 'algorithm', entity: { key: 'objective', label: '优化目标' }, field: 'objective', state: 'unknown',
    before: r7Data.comparison.objective.before,
    after: { present: false, state: 'unknown', value: null, source: { kind: 'trial', ref: ref(2), path: null }, reason: { code: 'objective_basis_not_recorded', message: '原记录缺少适用于该候选的目标名称或实际评分字段顺序。' } },
  };
  const r7UnrecordedObjRow = nodes(nodes(expand(h(DecisionHistoryDetails.Details, { data: r7UnrecordedObj, query: r7UnrecordedObj.filters, onOpen() {}, onQuery() {} })))
    .find(node => node.type === 'table' && node.props['aria-label'] === '优化目标')).find(node => node.props['data-history-condition-state']);
  assert(text(r7UnrecordedObjRow.children[3]).includes('未保存') && text(r7UnrecordedObjRow.children[3]).includes('原记录缺少适用于该候选的目标名称或实际评分字段顺序。'));
}
async function navigationAndSession() {
  const start = A.context({ query: A.scope({ metric_keys: keys, selected_entry_ref: 'run:' + ref(2), reference_run_ref: ref(1), comparison: 'same_conditions', page: 2, range_start: windowScope.start, range_end: windowScope.end, snapshot_ref: token }), metric_key: keys[1] });
  // 返回上下文只有 return_to：「返回历史走势」沿返回链（含多层）取原样的历史页状态，链上没有就不显示。
  const historyPage = { source: 'run_history', history_topic: 'decision_history', decision_history_context: start };
  const origin = { run_ref: ref(2), return_to: { view: 'analysis', context: historyPage } };
  assert.strictEqual(A.historyOrigin(origin), historyPage); assert.strictEqual(A.historyOrigin({ return_to: { view: 'gantt', context: origin } }), historyPage);
  assert.strictEqual(A.historyOrigin(historyPage), historyPage); assert.equal(A.historyOrigin({ return_to: { view: 'run' } }), null); assert.equal(A.historyOrigin({}), null);
  const trial = { scenario_ref: ref(9), return_to: { view: 'analysis', context: historyPage } }; assert.deepEqual(clone(TrialContract.target(trial)), clone(trial));
  const deriveTarget = { base: { scenario_ref: ref(9) } }; assert.deepEqual(clone(TrialContract.target(deriveTarget)), clone(deriveTarget));
  // A8：试调显示范围的搜索词与正式、候选甘特同用 200 字上限。
  const queryTarget = query => ({ base: { plan_ref: ref(9) }, scope: { query } });
  assert.deepEqual(clone(TrialContract.target(queryTarget('工'.repeat(200)))), clone(queryTarget('工'.repeat(200))));
  assert.throws(() => TrialContract.target(queryTarget('工'.repeat(201))), error => error.message === '试调数据不完整或不一致，请刷新后重试。', 'A8: 201 字搜索词不能进入试调范围');
  assert.equal(A.comparisonBaselineLabel({ comparison_baseline: 'plan:' + ref(9) }, 'trial_adoption'), '试调来源正式计划（' + ref(9).slice(0, 8) + '）');
  assert.equal(A.comparisonBaselineLabel({ comparison_baseline: 'plan:' + ref(9) }, 'run'), '受理时正式计划（' + ref(9).slice(0, 8) + '）');
  assert.equal(A.comparisonBaselineLabel({ comparison_baseline: 'candidate:' + ref(9) }, 'trial_adoption'), '试调来源候选（' + ref(9).slice(0, 8) + '）');
  assert.equal(A.comparisonBaselineLabel({ comparison_baseline: 'candidate:' + ref(9) }, 'run'), '本运行推荐候选（' + ref(9).slice(0, 8) + '）');
  assert.equal(A.comparisonBaselineLabel({ comparison_baseline: 'empty' }, 'trial_adoption'), 'empty');
  assert.equal(A.comparisonBaselineLabel({}, 'trial_adoption'), null);
  // 历史页会话：从页面点表格行、图点、对照、分页和刷新，或在记录行与图上按方向键，核对发出的请求、返回位置、焦点、展开状态和读取期间的高度。
  // 排产时间线给足两页记录，对照时的生产条件也给足两页，翻页都是页面上点得出来的。
  const links = [], conditionSide = value => ({ present: true, state: 'known', value, source: { kind: 'run_archive', ref: ref(1), path: 'saved.production' }, reason: null });
  const conditionRows = Array.from({ length: 25 }, (_, index) => ({ category: 'batch', entity: { key: ref(200 + index), label: '保存批次 ' + (index + 1) }, field: 'quantity', state: 'different', before: conditionSide(10), after: conditionSide(12) }));
  function sessionAnswer(query) {
    const value = query.timeline === 'official' ? officialAnswer(query) : payload(query, runEntries(25)), size = query.condition_size, number = query.condition_page;
    if (query.reference_run_ref) value.data.comparison.conditions = { ...conditionGroup(conditionRows.slice((number - 1) * size, number * size), size), summary: { equal: 0, different: conditionRows.length, unknown: 0 },
      page: { number, size, total: conditionRows.length, pages: Math.ceil(conditionRows.length / size), has_more: number * size < conditionRows.length } };
    return value;
  }
  const sessionContext = { query: A.scope({ metric_keys: keys, selected_entry_ref: 'run:' + ref(2), reference_run_ref: ref(1), comparison: 'same_conditions', snapshot_ref: token }), metric_key: keys[1] };
  const session = mountHistory(sessionAnswer, sessionContext, { pageContext: { history_query: { page: 3 } }, onNavigate: (...args) => links.push(args) }), reads = session.reads, all = session.all;
  let tree = await session.settle();
  const focusLog = [], detailTitle = { focus: options => focusLog.push(['detail', clone(options)]), scrollIntoView: options => focusLog.push(['scroll', clone(options)]) }, graphFocus = { focus: options => focusLog.push(['chart', clone(options)]) }, rowFocus = { focus: options => focusLog.push(['row', clone(options)]) };
  const surface = tree.dom, plainSurface = { querySelectorAll: () => [], querySelector: selector => selector === '[data-history-detail-title]' ? detailTitle : selector === '.dh-chart-keyboard' ? graphFocus : selector.startsWith('[data-dh-row-choice=') ? rowFocus : null };
  Object.assign(surface, plainSurface);
  const chartGroup = () => all().find(node => node.props.className === 'dh-chart-keyboard');
  // 同一时间线内的读取进行中，图、表、详情继续显示上一次结果（read.shown），数值表框标 aria-busy；页面根不再手工钉高。
  const historyFrame = () => all().find(node => node.props.className === 'dh-history-table wb-table-frame');
  const keptWhileReading = () => tree.props.style === undefined && Boolean(chartGroup()) && historyFrame().props['aria-busy'] === true;
  const chartPoint = entryRef => all().find(node => node.type === 'button' && node.props.className === 'dh-chart-entry' && node.props['data-entry-ref'] === entryRef);
  const missingEntry = entryRef => all().find(node => node.type === 'button' && node.props.className === 'dh-chart-missing-entry' && node.props['data-dh-chart-choice'] === entryRef);
  const rowChoices = () => all().filter(node => node.type === 'button' && node.props['data-dh-row-choice']), focusedRow = () => rowChoices().find(node => node.props.tabIndex === 0);
  assert(rowChoices().length > 0 && rowChoices().every(node => node.props['data-wb-print-value'] === true), '数值表的记录选择按钮承载发生时间与条目名，打印时保留');
  const historyRow = entryRef => all().find(node => node.type === 'tr' && node.props['data-history-entry'] === entryRef);
  const conditionBox = () => all().find(node => node.type === 'details' && node.props.className === 'dh-condition-details' && pageText(node).startsWith('生产条件详情'));
  const missingBox = () => all().find(node => node.type === 'details' && node.props.className === 'dh-chart-missing'), toggle = (box, open) => box.props.onToggle({ currentTarget: { open } });
  session.button('查看保存候选').props.onClick();
  assert.equal(links[0][0], 'analysis'); assert.equal(links[0][1].return_to.view, 'analysis');
  const opened = links[0][1].return_to.context; assert.equal(opened.history_topic, 'decision_history'); assert.deepEqual(clone(opened.history_query), { page: 3 }, '打开目标时返回链接是整份历史页状态，记录列表条件一并保留');
  assert.deepEqual(clone(opened.decision_history_context.query), { ...clone(reads.at(-1)), snapshot_ref: null }, '返回链里的历史条件不带快照票'); assert.equal(opened.decision_history_context.metric_key, keys[1]);
  assert.equal(session.pager('历史条目').props.page.pages, 2, '历史记录翻页在页面上点得出来');
  session.pager('历史条目').props.onPage(2); await session.settle(); assert.equal(reads.at(-1).snapshot_ref, token); assert.equal(reads.at(-1).page, 2); assert.equal(reads.at(-1).selected_entry_ref, 'run:' + ref(2));
  session.button('刷新历史走势').props.onClick(); await session.settle(); assert.equal(reads.at(-1).snapshot_ref, null); assert.equal(reads.at(-1).page, 2); assert.equal(reads.at(-1).reference_run_ref, ref(1));
  assert.equal(session.snapshots.at(-1).decision_history_context.query.snapshot_ref, null, '页内同票翻页带的票只在内存里，快照不存');
  session.button('结束对照').props.onClick(); await session.settle();
  assert.equal(reads.at(-1).reference_run_ref, null); assert.equal(reads.at(-1).comparison, 'observed'); assert.equal(reads.at(-1).selected_entry_ref, 'run:' + ref(2)); assert.equal(reads.at(-1).page, 2); assert.equal(reads.at(-1).range_start, sessionContext.query.range_start);
  session.pager('历史条目').props.onPage(1); await session.settle();
  session.button('将 保存运行 1 用作对照').props.onClick(); await session.settle();
  assert.equal(reads.at(-1).reference_run_ref, ref(1)); assert.equal(reads.at(-1).comparison, 'same_conditions'); assert.equal(reads.at(-1).selected_entry_ref, 'run:' + ref(2), '固定对照保留不同的已选记录');
  focusLog.length = 0; session.button('将 保存运行 2 用作对照').props.onClick(); await session.settle();
  assert.equal(reads.at(-1).reference_run_ref, ref(2)); assert.equal(reads.at(-1).selected_entry_ref, null, '固定自己为对照时等待另一条记录');
  assert(pageText(session.labelled('记录详情')).includes('请选择另一条记录'));
  assert.deepEqual(focusLog, [['detail', { preventScroll: true }], ['scroll', { block: 'start' }]], '用作对照聚焦摘要，并把关键内容定位到页头下方');
  focusLog.length = 0; rowChoices().find(node => node.props['data-dh-row-choice'] === 'run:' + ref(3)).props.onClick(); await session.settle();
  assert.deepEqual(focusLog, [['detail', { preventScroll: true }], ['scroll', { block: 'start' }]], '表格点击或Enter把焦点移入结果并展示主要内容');
  focusLog.length = 0; session.hold(); press(chartGroup(), 'Home'); tree = await session.settle(); assert.equal(reads.at(-1).selected_entry_ref, 'run:' + ref(1));
  assert(keptWhileReading(), '方向键读取进行中保留上一次的图与表并标忙，不钉高'); assert.deepEqual(focusLog, []);
  session.release(); tree = await session.settle(); assert.equal(historyFrame().props['aria-busy'], false, '读取完成撤下忙标记');
  assert.deepEqual(focusLog, [['chart', { preventScroll: true }]], '图表方向键保留图焦点，不滚到详情');
  const horizontalLog = []; let horizontalLeft = 360;
  const chartScroll = { get scrollLeft() { return horizontalLeft; }, set scrollLeft(value) { horizontalLeft = value; horizontalLog.push(value); }, getBoundingClientRect: () => ({ left: 100, right: 500 }) };
  const chartSeries = { getAttribute: () => '%', querySelector: () => chartScroll }, rightPoint = { closest: () => chartScroll, getBoundingClientRect: () => ({ left: 860 - horizontalLeft, right: 940 - horizontalLeft }) };
  Object.assign(surface, { querySelectorAll: () => [chartSeries], querySelector: selector => selector === '.dh-chart-keyboard' ? graphFocus : selector.startsWith('.dh-chart-entry[') ? rightPoint : null });
  focusLog.length = 0; session.hold(); press(chartGroup(), 'ArrowRight'); await session.settle();
  chartScroll.scrollLeft = 0; horizontalLog.length = 0; session.release(); await session.settle();
  assert.deepEqual(horizontalLog, [360, 440], '读取后先恢复原水平位置，再只移动所属容器让右侧实际按钮完整可见'); assert(rightPoint.getBoundingClientRect().left >= 100 && rightPoint.getBoundingClientRect().right <= 500); assert.deepEqual(focusLog, [['chart', { preventScroll: true }]]);
  Object.assign(surface, plainSurface);
  focusLog.length = 0; press(focusedRow(), 'ArrowDown'); await session.settle(); assert.equal(reads.at(-1).selected_entry_ref, 'run:' + ref(3));
  assert.deepEqual(focusLog, [['row', { preventScroll: true }]], '记录行方向键保留行焦点，不滚到详情');
  focusLog.length = 0; session.button('结束对照').props.onClick(); await session.settle();
  assert.deepEqual(focusLog, [['detail', { preventScroll: true }]], '结束对照保留详情焦点，不执行主动定位');
  focusLog.length = 0; chartPoint('run:' + ref(2)).props.onClick(); await session.settle();
  assert.deepEqual(focusLog, [['detail', { preventScroll: true }], ['scroll', { block: 'start' }]], '图点点击或Enter直接展示所选结果');
  session.button('将 保存运行 1 用作对照').props.onClick(); await session.settle();
  toggle(conditionBox(), true); await session.settle(); assert.equal(conditionBox().props.open, true);
  const nextControl = { getAttribute: name => name === 'aria-label' ? '生产条件下一页' : null, focus: options => focusLog.push(['condition-next', clone(options)]) }, sizeControl = { getAttribute: name => name === 'aria-label' ? '生产条件每页数量' : null, focus: options => focusLog.push(['condition-size', clone(options)]) };
  const conditionRegion = { querySelector: selector => selector.includes('生产条件下一页') ? nextControl : selector.includes('生产条件每页数量') ? sizeControl : null, focus: options => focusLog.push(['condition-pager', clone(options)]) };
  Object.assign(surface, { querySelector: selector => selector === '[data-history-condition-pager]' ? conditionRegion : plainSurface.querySelector(selector) });
  assert.equal(session.pager('生产条件').props.page.pages, 2, '生产条件翻页在页面上点得出来');
  session.window.document.activeElement = nextControl; focusLog.length = 0;
  session.hold(); session.pager('生产条件').props.onPage(2); tree = await session.settle();
  assert(session.labelled('记录详情') && keptWhileReading(), '条件分页读取进行中继续显示上一次详情'); assert.deepEqual(focusLog, []);
  session.release(); tree = await session.settle();
  assert.equal(conditionBox().props.open, true); assert.equal(session.pager('生产条件').props.page.number, 2);
  assert.equal(tree.props.style, undefined); assert.deepEqual(focusLog, [['condition-next', { preventScroll: true }]], '新页恢复实际分页按钮焦点，不跳回记录摘要'); assert.equal(reads.at(-1).snapshot_ref, token);
  // 读取以失败告终撤下保留的旧画面：条件翻页沿原快照读取，其间后台排产完成，快照已过期。
  session.hold(); session.pager('生产条件').props.onPage(1); tree = await session.settle(); assert(keptWhileReading());
  session.release(json(failure('snapshot_stale', '历史资料已更新，请刷新后重试。'), 409)); tree = await session.settle();
  assert(!session.labelled('记录详情') && !chartGroup(), '读取失败撤下上一次的图与详情');
  session.button('刷新当前条件').props.onClick(); await session.settle();
  session.window.document.activeElement = sizeControl; focusLog.length = 0;
  session.hold(); session.pager('生产条件').props.onSize(50); tree = await session.settle(); assert(session.labelled('记录详情') && keptWhileReading(), '改每页数量读取进行中继续显示上一次详情');
  session.release(); await session.settle();
  assert.equal(conditionBox().props.open, true); assert.equal(reads.at(-1).condition_page, 1); assert.equal(reads.at(-1).condition_size, 50);
  assert.deepEqual(focusLog, [['condition-size', { preventScroll: true }]], '改每页数量保持展开并恢复数量控件');
  session.button('刷新历史走势').props.onClick(); await session.settle(); assert.equal(conditionBox().props.open, true, '同一记录和对照刷新保持展开');
  const sent = session.network.calls.at(-1).query; assert(!('open' in sent) && !('conditionsOpen' in sent));
  assert.deepEqual(clone(session.snapshots.at(-1).decision_history_context.detail_queries.conditions), { page: 1, size: 50 }, '展开状态仅在当前Session持有');
  press(focusedRow(), 'ArrowDown'); await session.settle(); assert.equal(conditionBox().props.open, false, '更换当前记录收起条件');
  toggle(conditionBox(), true); await session.settle();
  session.button('将 保存运行 4 用作对照').props.onClick(); await session.settle(); assert.equal(conditionBox().props.open, false, '更换对照记录收起条件');
  toggle(conditionBox(), true); await session.settle();
  session.button('结束对照').props.onClick(); await session.settle(); assert(!conditionBox(), '结束对照后生产条件随对照收起');
  session.hold(); chartPoint('run:' + ref(4)).props.onClick(); tree = await session.settle(); assert(keptWhileReading(), '主动查看读取进行中保留上一次画面');
  session.release(); await session.settle();
  session.hold(); press(focusedRow(), 'ArrowUp'); tree = await session.settle(); assert(keptWhileReading(), '记录行方向键读取进行中保留上一次画面');
  session.release(); await session.settle();
  session.hold(); press(chartGroup(), 'ArrowRight'); tree = await session.settle(); assert(keptWhileReading());
  session.button('取消读取').props.onClick(); tree = await session.settle(); assert(!chartGroup(), '取消读取撤下保留的旧画面');
  session.release(); session.button('刷新历史走势').props.onClick(); await session.settle();
  session.labelled('历史时间顺序').props.onChange({ target: { value: 'asc' } }); await session.settle();
  session.hold(); session.labelled('历史走势筛选').props.onSubmit({ preventDefault() {} }); tree = await session.settle(); assert.equal(reads.at(-1).order, 'asc'); assert(keptWhileReading(), '同一时间线改筛选读取进行中保留上一次画面');
  session.release(); await session.settle();
  toggle(missingBox(), true); await session.settle(); assert.equal(missingBox().props.open, true);
  session.hold(); missingEntry('run:' + ref(3)).props.onClick(); tree = await session.settle(); assert(keptWhileReading());
  session.release(); await session.settle(); assert.equal(missingBox().props.open, true, '同页同指标缺项选择读取后保持展开');
  missingEntry('run:' + ref(5)).props.onClick(); await session.settle();
  session.button('刷新历史走势').props.onClick(); await session.settle(); assert.equal(missingBox().props.open, true, '更换缺项记录及刷新保持展开');
  assert(!('missingOpen' in session.network.calls.at(-1).query) && !('missingOpen' in session.snapshots.at(-1).decision_history_context), '缺项展开仅由Session持有');
  session.labelled('历史趋势指标').props.onChange({ target: { value: keys[0] } }); await session.settle(); assert.equal(missingBox().props.open, false, '更换指标收起缺项');
  toggle(missingBox(), true); await session.settle();
  session.pager('历史条目').props.onPage(2); await session.settle(); session.pager('历史条目').props.onPage(1); await session.settle(); assert.equal(missingBox().props.open, false, '更换历史页收起缺项');
  toggle(missingBox(), true); await session.settle();
  session.labelled('历史时间线').props.onChange({ target: { value: 'official' } }); await session.settle(); assert.equal(missingBox().props.open, false, '更换来源收起缺项');
  // 已采用方案时间线：试调采用没有排产编号，只写“试调来源”、不给对照入口；候选采用按它的来源排产对照。
  assert(pageText(historyRow('adoption:' + 'b'.repeat(32))).includes('试调来源')); assert(!session.button('将 试调采用 1 用作对照'), '试调采用不给对照入口');
  const adoptedReference = session.button('将 候选采用 2 用作对照'); assert.equal(adoptedReference.props.title, '对照其来源排产：候选采用 2');
  adoptedReference.props.onClick(); await session.settle(); assert.equal(reads.at(-1).reference_run_ref, ref(2)); assert.equal(reads.at(-1).comparison, 'same_conditions');
  assert.equal(pageText(session.button('将 候选采用 2 用作对照')), '当前对照'); assert(pageText(historyRow('adoption:' + 'c'.repeat(32))).includes('对照其来源排产：保存运行 2'), '候选采用按来源排产对照');
  // 记录行只有一个进入点；End 选本页末条，方向键沿记录行前后移动一条。
  session.labelled('历史时间线').props.onChange({ target: { value: 'run' } }); await session.settle();
  assert.equal(rowChoices().filter(node => node.props.tabIndex === 0).length, 1);
  press(focusedRow(), 'End'); await session.settle(); assert.equal(reads.at(-1).selected_entry_ref, 'run:' + ref(20));
  for (const [key, n] of [['ArrowUp', 19], ['ArrowLeft', 18], ['ArrowDown', 19], ['ArrowRight', 20]]) { press(focusedRow(), key); await session.settle(); assert.equal(reads.at(-1).selected_entry_ref, 'run:' + ref(n), key); }
  session.mounted.unmount();
  const { window: local } = runtime(), { PlanCenterWorkspace } = getMod(local, 'SchedulingWorkspace.jsx');
  const candidate = PlanCenterWorkspace({ view: 'gantt', variant: 'candidate', initialContext: origin, onNavigate: (...args) => links.push(args) }); const navigation = expand(nodes(candidate).find(node => node.type === 'candidate-workspace').props.navigation);
  nodes(navigation).find(node => node.type === 'button' && text(node) === '返回历史走势').props.onClick(); assert.deepEqual(links.at(-1), ['analysis', historyPage]);
  const trialBack = { view: 'gantt', context: origin };
  nodes(candidate).find(node => node.type === 'candidate-workspace').props.renderTrial({ candidateRef: ref(12), scope: { range_start: windowScope.start, range_end: windowScope.end }, query: '', back: trialBack }).props.onClick();
  assert.equal(links.at(-1)[0], 'trial'); assert.strictEqual(links.at(-1)[1].return_to, trialBack, '试调的返回链接是打开它的页面'); assert.strictEqual(A.historyOrigin(links.at(-1)[1]), historyPage);
  assert.deepEqual(clone(links.at(-1)[1].base), { candidate_ref: ref(12) });
  // 筛选无结果：页面上的“清除日期与状态筛选”让下一读清掉日期、状态、页号和旧快照，保留来源、对照、指标与资源窗口。
  const filteredQuery = A.scope({ metric_keys: keys, timeline: 'official', date_from: '2026-10-12', date_to: '2026-10-12', state: 'committed', comparison: 'same_conditions', reference_run_ref: ref(1), range_start: windowScope.start, range_end: windowScope.end, snapshot_ref: token });
  const emptyPage = mountHistory(query => {
    const value = officialAnswer(query);
    if (query.date_from) { Object.assign(value.data, { entries: [], trend: { ...value.data.trend, points: [] }, page: { number: 1, size: query.size, total: 0, pages: 1, has_more: false } }); value.data.totals.filtered = 0; }
    return value;
  }, { query: filteredQuery, metric_key: keys[1] });
  await emptyPage.settle();
  const empty = emptyPage.all().find(node => node.props.className === 'wb-empty wb-empty-filtered'), restore = empty && walk(empty).find(node => node.type === 'button' && pageText(node) === '清除日期与状态筛选');
  assert(restore, '真实公共filtered必须提供恢复入口'); restore.props.onClick(); await emptyPage.settle();
  const restored = emptyPage.reads.at(-1); assert.equal(restored.date_from, null); assert.equal(restored.date_to, null); assert.equal(restored.state, 'all'); assert.equal(restored.page, 1); assert.equal(restored.snapshot_ref, null);
  for (const key of ['timeline', 'metric_keys', 'range_start', 'range_end', 'reference_run_ref', 'comparison']) assert.deepEqual(clone(restored[key]), clone(filteredQuery[key]), '恢复事件筛选保留 ' + key);
  emptyPage.mounted.unmount();
  // 日期与时间线：日期用系统原生控件；切时间线清选择、留对照、回第 1 页；读取进行中来源选择器保留焦点、标成不可用，也不重复发读。
  const filterQuery = A.scope({ metric_keys: keys, selected_entry_ref: 'run:' + ref(2), reference_run_ref: ref(1), comparison: 'same_conditions', page: 2, snapshot_ref: token });
  const filterPage = mountHistory(query => query.timeline === 'official' ? officialAnswer(query) : payload(query, runEntries(25)), { query: filterQuery });
  await filterPage.settle();
  for (const label of ['历史发生起日', '历史发生止日']) assert.equal(filterPage.labelled(label).props.type, 'date', '日期沿系统原生控件');
  filterPage.hold(); filterPage.labelled('历史时间线').props.onChange({ target: { value: 'official' } }); await filterPage.settle();
  const switched = filterPage.reads.at(-1); assert.equal(switched.timeline, 'official'); assert.equal(switched.selected_entry_ref, null); assert.equal(switched.reference_run_ref, ref(1)); assert.equal(switched.page, 1); assert.equal(switched.snapshot_ref, null);
  const busySource = filterPage.labelled('历史时间线'), readCount = filterPage.reads.length;
  assert.equal(Boolean(busySource.props.disabled), false, '读取中来源入口保留焦点'); assert.equal(busySource.props['aria-disabled'], true);
  busySource.props.onChange({ target: { value: 'run' } }); await filterPage.settle(); assert.equal(filterPage.reads.length, readCount, '读取中不重复发起来源查询');
  filterPage.release(); await filterPage.settle(); filterPage.mounted.unmount();
  // 指标范围：只选交付指标时不铺“历史资源时间范围”，勾上含资源窗口的指标后出现。
  const metricPage = mountHistory(query => payload(query), { query: A.scope({ metric_keys: [keys[0]] }) });
  await metricPage.settle();
  assert(!metricPage.labelled('历史资源时间范围'), '交付指标不铺资源时间表单');
  const resourceOption = metricPage.all().find(node => node.type === 'label' && pageText(node) === definitions[1].label);
  walk(resourceOption).find(node => node.type === 'input').props.onChange({ target: { checked: true } }); await metricPage.settle();
  assert.deepEqual(clone(metricPage.reads.at(-1).metric_keys), keys);
  assert(metricPage.labelled('历史资源时间范围'), '资源窗口指标提供统计时间入口');
  metricPage.mounted.unmount();
  // A06: TrialAdoptionHistory 的 Evidence 对派生方案同时展示“原来源：基于试调方案《...》+父方案编号”与“根来源：根来源名+根编号”且不张冠李戴；直接来源维持单行原来源。
  const tahBuilt = compile({
    sources: ['WorkbenchFormat.js', 'WorkbenchTerms.js', 'shared/contract/kit.js', 'shared/session/query.js', 'TrialAdoptionHistory.jsx']
      .map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })),
    check_combined: false,
  }).outputs;
  const tahItem = {
    receipt_ref: 'd'.repeat(32), request_key: 'e'.repeat(32), committed_at_utc: '2026-10-12T00:00:00Z',
    committed_plan: { plan_ref: ref(40), version: 5, row_count: 10 }, current_state: 'current',
    adoption: { application_operator: '班长甲', declared_operator: '计划员乙', reason: '核对采用', adopted_at: '2026-10-12T08:00:00' },
  };
  async function renderAdoptionEvidence(source) {
    const tahHost = createTreeHost(pageReact);
    const tahWindow = {
      document: { hidden: false, activeElement: null },
      __wbStubs: {
        'TrialControls.jsx': { Button: 'button', ErrorBox: 'error', Pager: 'pager', timeLabel: String },
        'TrialAdoptionHistoryAPI.js': {
          read: async () => ({
            meta: { snapshot_ref: 't'.repeat(32), as_of: '2026-10-12T08:00:00' },
            data: { total_adoptions: 1, source, items: [tahItem], page: { number: 1, size: 20, total: 1, pages: 1 } },
          }),
        },
        'TrialAdoptionHistoryState.js': {
          restore: () => ({ page: 1, size: 20, status: 'all', snapshot_ref: null, tab: 'adoptions' }),
          remember() {},
        },
        'WorkbenchReferences.jsx': { WorkbenchReference: 'reference' },
      },
    };
    const tahCtx = vm.createContext({ React: { ...pageReact, ...tahHost.hooks }, window: tahWindow, history: { state: null }, AbortController, DOMException, URLSearchParams });
    tahBuilt.forEach(out => vm.runInContext(out.code, tahCtx, { filename: out.path }));
    const { TrialAdoptionHistory } = getMod(tahWindow, 'TrialAdoptionHistory.jsx');
    const mount = tahHost.mount(TrialAdoptionHistory, { data: { scenario_ref: source.scenario_ref }, adoptions: 0 });
    await mount.settle();
    const dl = walk(mount.tree).find(node => node.type === 'dl' && node.props.className === 'tah-refs');
    assert(dl, 'TrialAdoptionHistory Evidence 必须渲染 tah-refs 详情列表');
    const terms = walk(dl).filter(node => node.type === 'dt' || node.type === 'dd');
    const pairs = [];
    for (let i = 0; i < terms.length; i += 2) pairs.push([pageText(terms[i]).trim(), pageText(terms[i + 1]).trim()]);
    mount.unmount();
    return Object.fromEntries(pairs);
  }
  const parentScenRef = ref(30), rootPlanRef = ref(29), rootCandRef = ref(28);
  const derivedPlanPairs = await renderAdoptionEvidence({
    scenario_ref: ref(31), draft_ref: ref(32),
    base: { scenario_ref: parentScenRef },
    direct_source_name: '父试调方案甲',
    base_identity: { kind: 'official', plan_ref: rootPlanRef, version: 3, is_current_official: false, display_name: '正式采用方案' },
    baseline: { plan_ref: rootPlanRef, version: 3 },
    saved_by: '班长甲', saved_at: '2026-10-12T07:50:00', save_request_key: 'k'.repeat(32),
  });
  assert(derivedPlanPairs['原来源'].includes('基于试调方案《父试调方案甲》') && derivedPlanPairs['原来源'].includes(parentScenRef), derivedPlanPairs['原来源']);
  assert(!derivedPlanPairs['原来源'].includes(rootPlanRef) && !derivedPlanPairs['原来源'].includes('正式采用方案 · v3'), '原来源不得将根来源名与父方案编号张冠李戴');
  assert(derivedPlanPairs['根来源'].includes('正式采用方案 · v3') && derivedPlanPairs['根来源'].includes(rootPlanRef), derivedPlanPairs['根来源']);
  assert(!derivedPlanPairs['根来源'].includes(parentScenRef), '根来源不得混入父试调方案编号');

  const derivedCandPairs = await renderAdoptionEvidence({
    scenario_ref: ref(35), draft_ref: ref(36),
    base: { scenario_ref: parentScenRef },
    direct_source_name: '候选派生方案乙',
    base_identity: { kind: 'candidate', candidate_ref: rootCandRef, display_name: '平衡候选' },
    baseline: { plan_ref: null, version: null },
    saved_by: '班长甲', saved_at: '2026-10-12T07:55:00', save_request_key: 'm'.repeat(32),
  });
  assert(derivedCandPairs['原来源'].includes('基于试调方案《候选派生方案乙》') && derivedCandPairs['原来源'].includes(parentScenRef), derivedCandPairs['原来源']);
  assert(derivedCandPairs['根来源'].includes('平衡候选') && derivedCandPairs['根来源'].includes(rootCandRef), derivedCandPairs['根来源']);
  assert(!derivedCandPairs['根来源'].includes(parentScenRef), '候选根来源不得混入父试调方案编号');

  const directPlanPairs = await renderAdoptionEvidence({
    scenario_ref: ref(33), draft_ref: ref(34),
    base: { plan_ref: rootPlanRef },
    direct_source_name: null,
    base_identity: { kind: 'official', plan_ref: rootPlanRef, version: 3, is_current_official: false, display_name: '正式采用方案' },
    baseline: { plan_ref: rootPlanRef, version: 3 },
    saved_by: '班长甲', saved_at: '2026-10-12T07:50:00', save_request_key: 'n'.repeat(32),
  });
  assert(directPlanPairs['原来源'].includes('正式采用方案 · v3') && directPlanPairs['原来源'].includes(rootPlanRef), directPlanPairs['原来源']);
  assert(!directPlanPairs['原来源'].includes('基于试调方案'), '直接基于正式计划时原来源不显示基于试调方案');
  assert.equal(directPlanPairs['根来源'], undefined, '直接基于正式计划时维持单行原来源，不额外渲染根来源');
}
async function transport() {
  const q = A.scope({ metric_keys: keys }), bytes = Uint8Array.from([0x50, 0x4b, 0x03, 0x04]), headers = { 'Content-Disposition': "attachment; filename*=UTF-8''%E6%8E%92%E4%BA%A7%E5%8E%86%E5%8F%B2%E8%B6%8B%E5%8A%BF.xlsx", 'X-Workbench-Snapshot-Ref': token, 'X-Workbench-Row-Count': '5' };
  // 文件名只认后端 Content-Disposition（core/services/workbench/history/export.py 的“排产历史趋势.<format>”），前端不再自拟。
  const routes = { 'GET /api/workbench/v1/scheduling/decision-history/export': () => file(bytes, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', headers) }, fetch = routeFetch(routes);
  browser(mainContext, fetch); loadTransport(mainContext);
  const downloaded = await A.historyExport(q, token, 'xlsx', new AbortController().signal, 'all'); assert.equal(downloaded.filename, '排产历史趋势.xlsx'); assert.deepEqual([...new Uint8Array(await downloaded.blob.arrayBuffer())], [...bytes]); assert.equal(downloaded.row_count, 5);
  const call = fetch.calls[0]; for (const key of ['page', 'size', 'condition_page', 'condition_size']) assert.equal(call.url.searchParams.has(key), false); assert.equal(call.url.searchParams.get('snapshot_ref'), token); assert.equal(call.url.searchParams.get('metric_keys'), keys.join(',')); assert.equal(call.method, 'GET');
  assert.equal(call.url.searchParams.get('format'), 'xlsx'); assert.equal(call.url.searchParams.get('section'), 'all');
  await assert.rejects(() => A.historyExport(q, token, 'csv', new AbortController().signal, 'all')); assert.equal(fetch.calls.length, 1, '无效导出组合在发送请求前拒绝');
  routes['GET /api/workbench/v1/scheduling/decision-history/export'] = () => file(bytes, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', { ...headers, 'X-Workbench-Snapshot-Ref': 'changed' });
  await assert.rejects(() => A.historyExport(q, token, 'xlsx', new AbortController().signal), /历史快照已变化/);
  routes['GET /api/workbench/v1/scheduling/decision-history/export'] = () => file(bytes, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', { ...headers, 'Content-Disposition': 'attachment; filename=h.csv' });
  await assert.rejects(() => A.historyExport(q, token, 'xlsx', new AbortController().signal), /后缀与文件类型不一致/, '后端文件名后缀与所选格式不符时不保存');
  routes['GET /api/workbench/v1/scheduling/decision-history/export'] = () => file(bytes, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', { ...headers, 'Content-Disposition': 'attachment' });
  await assert.rejects(() => A.historyExport(q, token, 'xlsx', new AbortController().signal), /缺少文件名/, '缺少后端文件名时不自拟文件名');
  assert.deepEqual(['run', 'candidate_adoption', 'trial_adoption'].map(A.sourceLabel), ['排产运行', '候选方案采用', '试调方案采用']);
  // 导出弹窗：页面读成功后打开“导出历史”并下载，用后端给的文件名交给浏览器保存，报告行数并关窗。
  const exportPage = mountHistory(query => payload(query), { query: q });
  exportPage.routes['GET /api/workbench/v1/scheduling/decision-history/export'] = () => file(bytes, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', headers);
  await exportPage.settle(); exportPage.button('导出历史').props.onClick(); await exportPage.settle();
  await walk(exportPage.all().find(node => node.type === 'modal')).find(node => node.type === 'button' && node.props.transfer === 'export').props.onClick(); await exportPage.settle();
  assert.deepEqual(exportPage.saved.downloads.map(item => item.filename), ['排产历史趋势.xlsx']); assert.equal(exportPage.network.calls.at(-1).query.section, 'entries');
  assert(!exportPage.all().some(node => node.type === 'modal'), '保存后关闭弹窗');
  assert.deepEqual(exportPage.all().filter(node => node.props.role === 'status').map(pageText), ['已交给浏览器下载：排产历史趋势.xlsx · 5 条记录']);
  exportPage.mounted.unmount();
}
// 两个记录专题都只在当前读取落定后写快照（历史条目、侧栏记忆与返回链）：首读、翻页和刷新进行中一律不写，还没读到的条件不顶掉已生效的记录；
// 写出的快照只存条件，不带 15 分钟就过期的快照票，页内同票翻页从内存里的读取结果取票。
async function firstReadSnapshot() {
  const history = mountHistory(query => payload(query), { query: A.scope({ metric_keys: [keys[0]], snapshot_ref: token }) });
  history.hold(); await history.settle();
  assert(history.written.length > 0 && history.written.every(value => value === false), '历史走势首读落定前不写快照');
  history.release(); await history.settle();
  assert.equal(history.written.at(-1), true, '历史走势首读落定后写快照');
  history.hold(); history.button('刷新历史走势').props.onClick(); await history.settle();
  assert.equal(history.written.at(-1), false, '历史走势刷新进行中不写快照');
  history.release(); await history.settle();
  assert.equal(history.written.at(-1), true, '历史走势刷新落定后写快照');
  const historySnapshots = history.snapshots.filter((_, index) => history.written[index]);
  assert(historySnapshots.length > 0 && historySnapshots.every(value => value.decision_history_context.query.snapshot_ref === null), '历史走势写出的快照不带快照票');
  history.mounted.unmount();
  const host = createTreeHost(pageReact, { refNode: () => ({ querySelector: () => null, querySelectorAll: () => [], getBoundingClientRect: () => ({ height: 0 }) }) });
  const page = runtime({ React: { ...pageReact, ...host.hooks } }), routes = {}, held = [], catalogReads = [], listTicket = 's'.repeat(32);
  browser(page.context, routeFetch(routes)); loadTransport(page.context);
  let failRead = null;
  routes['GET /api/workbench/v1/scheduling/runs'] = call => { catalogReads.push(clone(call.query)); const number = Number(call.query.page || 1);
    return new Promise(resolve => held.push(() => resolve(failRead || envelope({ run_count: 30, runs: [{ run_ref: ref(number) }], page: { number, size: 20, total: 30, pages: 2 } }, { snapshot_ref: listTicket })))); };
  const release = async () => { held.splice(0).forEach(resolve => resolve()); await mounted.settle(); };
  const mounted = host.mount(getMod(page.window, 'RunHistoryWorkspace.jsx').RunHistoryWorkspace, { initialContext: { snapshot_ref: 'o'.repeat(32) }, pageContext: { source: 'run_history', history_topic: 'run_catalog' }, onNavigate() {}, navigation: null });
  // 列表读取期间的画面：表、计数、分页与整块读取空态。重读期间照画上一次读回的列表（标忙），「查看」与翻页只在当前读取落定后可用。
  const listView = () => { const all = walk(mounted.tree), table = all.find(node => node.type === 'catalog-table'), pager = all.find(node => node.type === 'catalog-pager');
    return { runs: table ? table.props.runs.map(run => run.run_ref) : null, tableBusy: table ? table.props.busy : null, pagerBusy: pager.props.busy, pagerPage: pager.props.page.number,
      count: pageText(all.find(node => node.props.className === 'rh-source').children[0]), loadingState: pageText(mounted.tree).includes('当前筛选的结果还没读到') }; };
  // 断言失败时也卸载：中止挂起的列表读取，让失败当场报出，不等传输层超时。
  try {
    await mounted.settle();
    assert(page.written.length > 0 && page.written.every(value => value === false), '排产记录首读落定前不写快照');
    assert.deepEqual(listView(), { runs: null, tableBusy: null, pagerBusy: true, pagerPage: 1, count: '正在读取排产记录', loadingState: true }, '首读还没有展示值：画读取空态，计数说正在读取');
    await release();
    assert.equal(page.written.at(-1), true, '排产记录首读落定后写快照');
    assert.deepEqual(listView(), { runs: [ref(1)], tableBusy: false, pagerBusy: false, pagerPage: 1, count: '共 30 次排产', loadingState: false });
    walk(mounted.tree).find(node => node.type === 'catalog-pager').props.onChange({ page: 2 }, true); await mounted.settle();
    assert.equal(catalogReads.at(-1).snapshot_ref, listTicket, '排产记录翻页带内存里当前列表的票');
    assert.equal(page.written.at(-1), false, '排产记录翻页读取进行中不写快照');
    assert.deepEqual(listView(), { runs: [ref(1)], tableBusy: true, pagerBusy: true, pagerPage: 1, count: '共 30 次排产', loadingState: false }, '翻页读取期间照画上一页的列表、计数与分页，表与翻页锁住，不叠读取空态');
    await release();
    assert.equal(page.written.at(-1), true); assert.equal(page.snapshots.at(-1).history_query.page, 2, '翻页落定后快照记下第 2 页');
    assert.deepEqual(listView(), { runs: [ref(2)], tableBusy: false, pagerBusy: false, pagerPage: 2, count: '共 30 次排产', loadingState: false });
    walk(mounted.tree).find(node => node.type === 'button' && node.props['aria-label'] === '刷新排产记录').props.onClick(); await mounted.settle();
    assert.equal(catalogReads.at(-1).snapshot_ref, undefined, '刷新不带旧票'); assert.equal(page.written.at(-1), false, '排产记录刷新进行中不写快照');
    assert.deepEqual(listView(), { runs: [ref(2)], tableBusy: true, pagerBusy: true, pagerPage: 2, count: '共 30 次排产', loadingState: false }, '刷新读取期间照画上一次读回的列表并锁住');
    await release();
    assert.equal(page.written.at(-1), true, '排产记录刷新落定后写快照');
    const catalogSnapshots = page.snapshots.filter((_, index) => page.written[index]);
    assert(catalogSnapshots.length >= 3 && catalogSnapshots.every(value => !('snapshot_ref' in value.history_query)), '排产记录写出的快照只存列表条件，不带快照票');
    // 读取失败：上一次的列表从屏幕上撤下，计数位置明确写出读取失败，不冒充正在读取。
    failRead = json(failure('run_history_unavailable', '排产记录暂时读不到。'), 503);
    walk(mounted.tree).find(node => node.type === 'button' && node.props['aria-label'] === '刷新排产记录').props.onClick(); await mounted.settle();
    await release();
    assert.deepEqual(listView(), { runs: null, tableBusy: null, pagerBusy: true, pagerPage: 1, count: '排产记录读取失败，暂无法统计排产次数', loadingState: false }, '读取失败：撤下旧列表并明确说明失败');
  } finally { mounted.unmount(); }
}
(async () => { await queryAndResponse(); await chartAndDetails(); await navigationAndSession(); await transport(); await firstReadSnapshot(); console.log('Decision history query, chart, saved fields, navigation, snapshot and export contracts passed.'); })().catch(error => { console.error(error); process.exitCode = 1; });
