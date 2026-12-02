'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const { routeFetch, browser, loadTransport, json, file, failure } = require('./route_fetch.cjs');
const root = path.resolve(__dirname, '../..'), app = path.join(root, 'frontend/workbench/app');
const ref = n => n.toString(16).padStart(48, '0'), run = ref(1), chosen = ref(2), baseline = ref(3), official = ref(4), token = 's'.repeat(32);
const machines = Array.from({ length: 23 }, (_, i) => ref(i + 100)), operators = [ref(200), ref(201)], outside = ref(999);
const start = '2026-12-01T00:00:00', end = '2027-01-01T00:00:00';
const dates = Array.from({ length: 31 }, (_, i) => '2026-12-' + String(i + 1).padStart(2, '0'));
const clone = value => JSON.parse(JSON.stringify(value));
const h = (type, props, ...children) => ({ type, props: props || {}, children: children.flat(Infinity).filter(value => value !== null && value !== false && value !== undefined) });
const nodes = node => !node || typeof node !== 'object' ? [] : [node, ...node.children.flatMap(nodes)];
const text = node => node == null ? '' : typeof node !== 'object' ? String(node) : node.children.map(text).join(' ');
function expand(node) { if (!node || typeof node !== 'object') return node; if (typeof node.type === 'function') return expand(node.type({ ...node.props, children: node.children })); return { ...node, children: node.children.map(expand) }; }
function hooks() {
  let cursor = 0; const slots = [], effects = [], same = (a, b) => a && b && a.length === b.length && a.every((value, i) => value === b[i]);
  return { React: { createElement: h, Fragment: 'fragment', useRef(initial) { const i = cursor++; if (!slots[i]) slots[i] = { current: initial }; return slots[i]; },
    useState(initial) { const i = cursor++; if (!slots[i]) slots[i] = { value: typeof initial === 'function' ? initial() : initial }; return [slots[i].value, update => { slots[i].value = typeof update === 'function' ? update(slots[i].value) : update; }]; },
    useMemo(make, deps) { const i = cursor++; if (!slots[i] || !same(slots[i].deps, deps)) slots[i] = { deps, value: make() }; return slots[i].value; },
    useEffect(effect, deps) { const i = cursor++, prior = slots[i]; if (!prior || !same(prior.deps, deps)) { slots[i] = { deps, cleanup: prior && prior.cleanup }; effects.push(() => { if (slots[i].cleanup) slots[i].cleanup(); slots[i].cleanup = effect(); }); } },
    useReducer(reducer, initial) { const [value, set] = this.useState(initial); return [value, action => set(old => reducer(old, action))]; } },
    render(fn) { cursor = 0; return fn(); }, reset() { slots.length = 0; effects.length = 0; }, flush() { while (effects.length) effects.shift()(); } };
}
const sources = ['resource-contract.js', 'shared/session/query.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'FieldContract.js', 'RunGenerationContract.js', 'WorkbenchDatePickerModel.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunCandidateAPI.js', 'RunDecisionAPI.js', 'RunDecisionMetrics.jsx', 'RunDecisionExport.jsx', 'RunDecisionResourceMetrics.js', 'RunDecisionRecommendation.jsx', 'RunDecisionResources.jsx', 'RunDecisionResourceHeatmap.jsx'];
const built = compile({ sources: sources.map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })) }).outputs;
// Requests run through the real RunDecisionAPI, APSWorkbenchTransport and validators; only the network answer comes from these routes.
const routes = {}, network = routeFetch(routes), DECISION = 'GET /api/workbench/v1/scheduling/runs/*/decision/';
// The URL carries every filter as text; the fixture builder reads the same query the backend would parse.
const numericKeys = ['page', 'size', 'heatmap_page', 'heatmap_size', 'pressure_threshold'];
const sent = call => Object.fromEntries(Object.entries(call.query).map(([key, value]) => [key, numericKeys.includes(key) ? Number(value) : value]));
const getMod = (win, rel) => win.__wbRuntime.getModule(rel);
function runtime(state = hooks()) {
  const window = {
    __wbStubs: {
      'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error-box', Pager: 'pager' },
      'WorkbenchReferences.jsx': { WorkbenchReference: 'reference', default: { WorkbenchReference: 'reference' } },
      'PointContract.js': {},
      'RunCandidateControls.jsx': { ErrorBox: 'error-box' },
      'RunReasons.jsx': { Reasons: 'reasons' },
    },
  };
  const context = vm.createContext({ React: state.React, window, AbortController, DOMException, setTimeout, clearTimeout, URLSearchParams });
  browser(context, network);
  loadTransport(context);
  for (const output of built) vm.runInContext(output.code, context, { filename: output.path });
  return { context, window, state };
}
const { window } = runtime(), API = getMod(window, 'RunDecisionAPI.js'), R = getMod(window, 'RunDecisionResources.jsx'), RM = getMod(window, 'RunDecisionResourceMetrics.js');
const WorkbenchTerms = getMod(window, 'WorkbenchTerms.js'), WorkbenchFormat = getMod(window, 'WorkbenchFormat.js'), RunCandidateModel = getMod(window, 'RunCandidateModel.js');
const common = { selected_candidate_ref: chosen, reference_candidate_ref: baseline, resource_view: 'selected_batches', range_start: start, range_end: end };
function scope(q) { return { run_ref: run, selected_candidate_ref: chosen, comparison_mode: q.comparison_mode || 'candidates', resource_view: q.resource_view || 'selected_batches', range_start: start, range_end: end, batch_count: 1, operation_count: 2,
  resource_refs: { machine: q.resource_view === 'full_candidate' ? [...machines, outside] : machines, operator: operators }, reference_state: 'available',
  reference: q.comparison_mode === 'admission_official' ? { kind: 'admission_official', baseline_ref: official } : { kind: 'candidate', candidate_ref: baseline } }; }
function metricWindow(extra = {}) { return { state: 'complete', calendar_state: 'complete', actual_work_state: 'not_recorded', source: 'archived_resource_calendar', metric_version: 'decision-resource-v4', issues: [], reservation_overlaps: [], reservations: [], contribution_operation_count: 2, known_contribution_operation_count: 2,
  available_hours: 8, occupied_hours: 4, summed_load_hours: 6, outside_calendar_hours: 1, overlap_hours: 2,
  span_occupied_hours: 5, span_summed_hours: 7, span_overlap_hours: 2, overlap_span_hours: 2,
  utilization_ratio: 0.5, demand_ratio: 0.75, peak_utilization: 0.9, high_pressure: true, zero_capacity_task: false, zero_capacity_reason: null, conflict: true, demand_overload: false, daily_peak_utilization: 0.9, high_pressure_period_count: 1, high_pressure_periods: [],
  unknown_days: 0, zero_capacity_days: 0, task_count: 2, operation_count: 2, known_available_hours: 8, known_occupied_hours: 4, known_summed_load_hours: 6,
  known_utilization_ratio: 0.5, numerator_hours: 4, denominator_hours: 8, ...extra }; }
function summary() { return { ...metricWindow(), resource_count: 23, used_resource_count: 20, known_capacity_count: 23, unknown_capacity_count: 0,
  high_pressure_count: 3, known_high_pressure_count: 3, zero_capacity_task_count: 0, conflict_resource_count: 2, unknown_day_resource_count: 0,
  balance_cv: 0.5, balance_state: 'complete', balance_reason: null }; }
const deltas = { available_hours: 0, occupied_hours: 1, summed_load_hours: 2, outside_calendar_hours: 1, overlap_hours: 1, utilization_ratio: 0.125, peak_utilization: 0.25, demand_ratio: 0.25, balance_cv: 0.1 };
// 与 core/services/workbench/facts/decision_metrics.py 下发的资源统计定义同形：页面读取的五项资源计数按设备、人员各一条，计数单位随资源种类。
const resourceCounts = [['high_pressure_count', '高负荷资源', 'lower', true], ['zero_capacity_task_count', '零容量工作证据', 'neutral', false], ['conflict_resource_count', '班表内安排冲突', 'lower', false], ['unknown_day_resource_count', '班表未知资源', 'lower', false], ['used_resource_count', '范围内使用资源', 'neutral', false]];
const resourceDefinitions = [['machine', '设备', '台'], ['operator', '人员', '人']].flatMap(([kind, prefix, unit]) => resourceCounts.map(([key, label, improvement, common]) => ({
  key: kind + '_' + key, label: key === 'high_pressure_count' ? '高负荷' + prefix : prefix + label, group: 'resources', unit, precision: 0, improvement,
  scope: 'fixed_resource_window', source: 'archived_resource_calendar', common, metric_version: 'decision-resource-v4' })));
const coverage = { formal_state: 'available', formal_operation_count: 2, covered_formal_operation_count: 2, missing_formal_operation_count: 0, formal_coverage_complete: true, unplanned_operation_count: 0, deferred_operation_count: 0, missing_formal_arrangements: [] };
function drill(q, resource, side = 'selected') { const formal = side === 'reference' && q.comparison_mode === 'admission_official'; return { run_ref: run, candidate_ref: side === 'reference' && !formal ? baseline : chosen,
  comparison_mode: q.comparison_mode || 'candidates', resource_view: q.resource_view || 'selected_batches', resource_kind: q.resource_kind || 'machine', resource_ref: resource, range_start: start, range_end: end,
  ...(formal ? { reference_view: true, plan_ref: official } : {}) }; }
function day(q, resource, date) { const tasks = side => [{ row_ref: ref(500), operation_ref: ref(501), batch_ref: ref(502), batch_label: 'B-1', process_label: '车削', start: date + 'T08:00:00', end: date + 'T12:00:00', occupied_hours: 4, span_hours: 4, locked: false, drill: drill(q, resource, side) }];
  return { date, grain: q.grain, placeholder: null, key: date, bucket_key: date, group_key: date, start: date + 'T00:00:00', end: date === dates.at(-1) ? '2027-01-01T00:00:00' : '2026-12-' + String(Number(date.slice(-2)) + 1).padStart(2, '0') + 'T00:00:00', before: metricWindow({ tasks: tasks('reference'), conflicts: [] }), after: metricWindow({ tasks: tasks('selected'), conflicts: [] }), deltas: clone(deltas), drill: { selected: drill(q, resource), reference: drill(q, resource, 'reference') } }; }
function payload(q = {}, section = 'resources') {
  q = { ...common, ...q }; if (q.comparison_mode === 'admission_official') delete q.reference_candidate_ref; q = API.resourceScope(run, q, section); const s = scope(q), refs = s.resource_refs[q.resource_kind].filter(value => !q.resource_ref || value === q.resource_ref);
  const envelope = { ok: true, schema_version: 1, warnings: [], meta: { request_ref: '1'.repeat(32), source: 'production', time_basis: 'factory_local', snapshot_ref: token, as_of: end } };
  const base = { run_ref: run, scope: s, candidate: { candidate_ref: chosen, label: '所选候选' }, baseline: q.comparison_mode === 'admission_official' ? { kind: 'admission_official', baseline_ref: official, label: '受理时正式计划 v1', state: 'available' } : { kind: 'candidate', candidate_ref: baseline, label: '候选基准', state: 'available' },
    filters: { section, resource_kind: q.resource_kind, resource_ref: q.resource_ref || null, grain: q.grain, pressure_threshold: q.pressure_threshold, display_start: q.display_start || null, display_end: q.display_end || null, bucket_start: q.bucket_start || null, bucket_end: q.bucket_end || null }, coverage: { before: clone(coverage), after: clone(coverage) }, metric_version: 'decision-resource-v4' };
  if (section === 'resource-days') {
    const values = q.bucket_start ? [{ ...day(q, q.resource_ref, q.bucket_start.slice(0, 10)), start: q.bucket_start, end: q.bucket_end }] : dates.slice((q.page - 1) * q.size, q.page * q.size).map(date => day(q, q.resource_ref, date));
    const totalDays = q.bucket_start ? 1 : dates.length;
    return { ...envelope, data: { ...base, resource: { ref: q.resource_ref, label: '资源1', kind: q.resource_kind }, items: values, display_scope: { start: values[0].start, end: values.at(-1).end }, page: { number: q.page, size: q.size, total: totalDays, pages: Math.max(1, Math.ceil(totalDays / q.size)), has_more: q.bucket_start ? false : q.page * q.size < dates.length }, summary: { before: metricWindow(), after: metricWindow() } } };
  }
  const rows = refs.map(resource => ({ resource_ref: resource, resource_kind: q.resource_kind, label: '资源' + resource.slice(-3), before: metricWindow(), after: metricWindow(), filter_summary: { high_pressure_period_count: 1, demand_overload_period_count: 0, conflict_period_count: 0, period_peak_utilization: 0.9, daily_peak_utilization: 0.9, high_pressure_periods: [] }, deltas: clone(deltas), drill: { selected: drill(q, resource), reference: drill(q, resource, 'reference') } }));
  const items = rows.slice((q.page - 1) * q.size, q.page * q.size), visibleDates = dates.slice((q.heatmap_page - 1) * q.heatmap_size, q.heatmap_page * q.heatmap_size), buckets = visibleDates.map(date => { const cell = day(q, refs[0], date); return { key: date, date, label: date, start: cell.start, end: cell.end }; }), display = { start: buckets[0].start, end: buckets.at(-1).end };
  return { ...envelope, data: { ...base, filters: { ...base.filters, ...(q.grain === 'hour' ? { display_start: display.start, display_end: display.end } : {}), pressure_filter: q.pressure_filter, sort: q.sort, order: q.order }, items,
    filter_options: { resources: [...s.resource_refs.machine.map(ref => ({ ref, label: '设备', kind: 'machine' })), ...s.resource_refs.operator.map(ref => ({ ref, label: '人员', kind: 'operator' }))] }, page: { number: q.page, size: q.size, total: refs.length, pages: Math.max(1, Math.ceil(refs.length / q.size)), has_more: q.page * q.size < refs.length },
    summary: { before: summary(), after: summary(), deltas: clone(deltas) }, rankings: { top_pressure: rows.slice(0, 10), top_increase: rows.slice(0, 10), limit: 10, total: rows.length },
    pressure_scope: { basis: q.grain === 'hour' ? 'displayed_hours' : 'full_resource_window', grain: q.grain, threshold: q.pressure_threshold, ...(q.grain === 'hour' ? display : { start, end }) }, heatmap: { grain: q.grain, window_scope: { basis: 'full_resource_window', start, end }, focus_scope: { basis: q.grain === 'hour' ? 'hour_focus' : 'full_resource_window', start, end }, display_scope: { basis: 'displayed_periods', ...display }, buckets, page: { number: q.heatmap_page, size: q.heatmap_size, total: dates.length, pages: Math.max(1, Math.ceil(dates.length / q.heatmap_size)), has_more: q.heatmap_page * q.heatmap_size < dates.length }, items: items.map(row => ({ resource_ref: row.resource_ref, resource_kind: row.resource_kind, label: row.label, continuations: [], cells: visibleDates.map(date => day(q, row.resource_ref, date)) })) } } };
}
async function readResource(value, query = common, section = 'resources') {
  routes[DECISION + section] = () => value;
  return (await (section === 'resource-days' ? API.resourceDays(run, API.resourceScope(run, query, 'resource-days')) : API.resources(run, API.resourceScope(run, query, 'resources')))).data;
}
async function identityContracts() {
  const value = payload(); assert.deepEqual(await readResource(value, common), value.data);
  assert.equal(value.data.items[0].after.metric_version, 'decision-resource-v4', '时段资源明细采用同一v4资源投影');
  const officialQuery = { ...common, comparison_mode: 'admission_official' }; delete officialQuery.reference_candidate_ref;
  const formal = payload(officialQuery); assert.equal((await readResource(formal, officialQuery)).items[0].drill.reference.reference_view, true);
  for (const kind of ['machine', 'operator']) { const q = { ...common, resource_kind: kind, resource_ref: scope(common).resource_refs[kind][0] }, days = payload(q, 'resource-days');
    assert.equal((await readResource(days, q, 'resource-days')).resource.kind, kind); }
  for (const wrong of [{ selected_candidate_ref: undefined }, { resource_kind: 'batch' }, { size: 7 }, { heatmap_size: 20 }]) assert.throws(() => API.resourceScope(run, { ...common, ...wrong }));
  assert.throws(() => API.resourceScope(run, common, 'resource-days'), /请选择/);
  const saved = { resource_kind: 'machine', resource_ref: outside, page: 2, snapshot_ref: token, grain: 'hour',
    display_start: '2026-11-30T23:00:00', display_end: '2026-12-01T01:00:00', heatmap_page: 2, sort: 'label', pressure_threshold: 0.8 };
  assert.deepEqual(clone(API.savedResourceView(saved, scope(common).resource_refs, scope(common))),
    { resource_kind: 'machine', page: 1, grain: 'hour', heatmap_page: 1, sort: 'label', pressure_threshold: 0.8 },
    '越界资源和显示窗按同一规则清理，同时保留有效筛选');
  const boundary = { grain: 'hour', display_start: start, display_end: end, snapshot_ref: token, heatmap_page: 2 };
  assert.deepEqual(clone(API.savedResourceView(boundary, scope(common).resource_refs, scope(common))), boundary,
    '资源显示窗落在当前比较范围边界上，保留原快照与页码');
  const zeroFraction = { ...boundary, display_start: start + '.000000', display_end: end + '.000000' };
  assert.deepEqual(clone(API.savedResourceView(zeroFraction, scope(common).resource_refs, scope(common))), { grain: 'hour', heatmap_page: 1 },
    '时间只认后端 isoformat 的规范形状：全零小数不是规范写法，显示窗按无效清理');
}
async function presentationContracts() {
  const zero = metricWindow({ state: 'complete', available_hours: 0, utilization_ratio: null, demand_ratio: null, peak_utilization: null, zero_capacity_task: false, high_pressure: false, conflict: false }), unknown = metricWindow({ state: 'unavailable', available_hours: null, utilization_ratio: null, demand_ratio: null, peak_utilization: null });
  for (const field of ['utilization_ratio', 'demand_ratio', 'peak_utilization']) { assert(RM.metricText(zero, field).includes('不适用')); assert.equal(RM.metricText(unknown, field), '未知'); }
  assert.equal(RM.metricText({ ...summary(), balance_cv: null, balance_state: 'not_applicable', balance_reason: { message: '全部资源无安排。' } }, 'balance_cv'), '不适用');
  const absent = payload().data; absent.baseline.state = 'absent'; absent.summary.before.available_hours = 184;
  const missingBasis = expand(h(R.Summary, { data: absent, definitions: resourceDefinitions })), beforeCells = nodes(missingBasis).filter(node => node.type === 'tr')[1].children;
  assert(text(beforeCells[1]).includes('184'), '正式基准缺失仍显示归档班表的已知容量');
  assert(text(beforeCells[2]).includes('比较基准缺失'), '缺比较对象的占用继续表达基准缺失');
  const currentRow = text(nodes(missingBasis).filter(node => node.type === 'tr')[2]).replace(/\s+/g, ' ');
  assert(currentRow.includes('已安排 20 / 涉及 23 台') && currentRow.includes('高负荷设备 3 台') && currentRow.includes('设备班表内安排冲突 2 台'), '资源计数的名称和单位取后端下发的指标定义');
  const missing = payload().data; missing.coverage.after.missing_formal_operation_count = 1;
  missing.coverage.after.missing_formal_arrangements = [{ operation_ref: ref(501), row_ref: ref(500), batch_ref: ref(502), batch_label: 'B-旧计划', process_label: '车削', start, end }];
  const missingText = text(expand(h(R.Coverage, { data: missing }))).replace(/\s+/g, ' ');
  assert(missingText.includes('缺失的正式安排 · 1 道工序') && missingText.includes('B-旧计划 · 车削'), '缺失正式安排沿接口实际计数、批次和工序名称展示');
  assert(!missingText.includes('未知 车削'), '未提供的工序序号不制造未知值');
  for (const [state, mode, reason] of [['absent', 'admission_official', '排产时尚无正式计划。'], ['selection_required', 'candidates', '选定比较基准后显示差值。']]) {
    const noBaseline = clone(missing); noBaseline.baseline.state = state; noBaseline.scope.comparison_mode = mode;
    noBaseline.coverage.before.unplanned_operation_count = 2; noBaseline.coverage.before.deferred_operation_count = 1;
    noBaseline.coverage.after.unplanned_operation_count = 1; noBaseline.coverage.after.deferred_operation_count = 1;
    const coverageTree = expand(h(R.Coverage, { data: noBaseline }));
    const sideText = label => text(nodes(coverageTree).find(node => node.type === 'div' && node.children.some(child => child && child.type === 'strong' && text(child).replace(/\s/g, '') === label + '：'))).replace(/\s+/g, ' ');
    const before = sideText('基准'), after = sideText('当前方案');
    assert(before.includes(reason) && before.includes('待确认'), '缺基准说明缺对象和覆盖状态');
    assert(!before.includes(WorkbenchTerms.missing_arrangements(2, 1)) && !before.includes('B-旧计划'), '缺对象不冒充已知空计划或已知未安排数量');
    assert(after.includes(WorkbenchTerms.missing_arrangements(1, 1)) && after.includes('B-旧计划 · 车削'), '所选侧保持真实未安排、缺料和缺失正式记录');
  }
  const rankingLists = value => nodes(expand(h(R.Rankings, { data: value, onFocus() {}, onAll() {} }))).filter(node => node.type === 'details');
  const listed = node => nodes(node).filter(child => child.type === 'li').length;
  const [, referencedIncrease] = rankingLists(payload().data);
  assert(listed(referencedIncrease) === 10 && !text(referencedIncrease).includes('没有参照方案'), '有参照方案时增幅前 10 照常列出');
  for (const state of ['absent', 'selection_required']) {
    const unreferenced = payload().data; unreferenced.baseline.state = state; unreferenced.rankings.top_increase = [];
    const [pressure, increase] = rankingLists(unreferenced);
    assert.equal(listed(pressure), 10, '没有参照方案时单日占用比例最高照常列出');
    assert(text(increase).includes('没有参照方案，不能按增量排名'), '没有参照方案时增幅一栏说明不能按增量排名');
    assert(!nodes(increase).some(node => ['ol', 'li', 'button'].includes(node.type)), '没有参照方案时不列增幅行，也不提供展开按钮');
  }
  const segmented = payload({ resource_ref: machines[0] }, 'resource-days'); segmented.data.items[0].after.tasks.push({ ...segmented.data.items[0].after.tasks[0], row_ref: ref(506), operation_ref: ref(507) });
  const dailyTree = expand(h(R.Days, { result: segmented, query: common, definitions: resourceDefinitions, onQuery() {}, onClose() {}, onDrill() {} }));
  assert(nodes(dailyTree).some(node => node.type === 'summary' && text(node).replace(/\s/g, '').includes('当前方案：2段安排记录')), '同一资源同日的安排按实际安排记录条数展示');
  const data = payload().data; let presentationReads = 0; Object.defineProperty(data.heatmap.items[0].cells[0], 'after', { get() { presentationReads++; return zero; } });
  const selection = [], cursorEvents = [], focus = [], { state, window: local } = runtime(), localHeatmap = getMod(local, 'RunDecisionResourceHeatmap.jsx'), localResources = getMod(local, 'RunDecisionResources.jsx');
  let tree = state.render(() => localHeatmap.Heatmap({ data, focus: { resource_ref: machines[0], date: dates[0], bucket_key: dates[0] }, definitions: resourceDefinitions, mode: 'after', onCursor: value => cursorEvents.push(value), onFocus: (...args) => focus.push(args) }));
  const buttons = nodes(tree).filter(node => node.props['data-heatmap-row'] !== undefined);
  assert.equal(buttons.filter(node => node.props.tabIndex === 0).length, 1, '热图只有当前日格进入 Tab 顺序');
  assert.equal(buttons[0].props['data-value-state'], 'not_applicable'); assert.equal(text(buttons[0]), '休息'); assert.equal(buttons[0].props['data-conflict'], undefined, '跨夜休息不显示加工冲突'); assert.equal(buttons[0].props['data-zero-capacity'], undefined, '跨夜保留跨度不显示零容量工作警报');
  assert(buttons[0].props['aria-label'].includes('2026-12-01') && buttons[0].props['aria-label'].includes('当前方案：可排 0 小时'));
  const target = { focus: options => { selection.push(options); buttons[1].props.onFocus(); }, scrollIntoView: () => selection.push('scroll'), getBoundingClientRect: () => ({ top: 581, left: 500 }) }, frame = nodes(tree).find(node => node.props.ref);
  frame.props.ref.current = { scrollTop: 31, scrollLeft: 0, clientTop: 0, clientLeft: 0, getBoundingClientRect: () => ({ top: 581, left: 281 }), querySelector: selector => { if (selector === 'thead th.wb-col-key') return { getBoundingClientRect: () => ({ height: 28, width: 180 }) }; selection.push(selector); return target; } };
  buttons[0].props.onKeyDown({ key: 'ArrowRight', preventDefault() {} });
  assert.equal(cursorEvents.length, 1, 'OD 9：键盘移动焦点仅经目标按钮 onFocus 通知一次 onCursor，不重复触发');
  assert.equal(cursorEvents[0].date, dates[1]); assert.equal(focus.length, 0, '方向键移动焦点不触发单资源读请求');
  assert.equal(frame.props.ref.current.scrollTop, 3, '实际首格被28px固定表头遮挡时，热图滚动使其完整可见');
  assert.equal(selection.find(value => value && value.preventScroll === true).preventScroll, true, '先定位焦点再由热图职责处理滚动');
  buttons[0].props.onClick(); assert.equal(focus[0][0].resource_ref, machines[0]); assert.equal(focus[0][1].date, dates[0]);
  const preparedPresentationReads = presentationReads;
  state.render(() => localHeatmap.Heatmap({ data, focus: { resource_ref: machines[0], bucket_key: dates[1] }, definitions: resourceDefinitions, mode: 'after', onCursor() {}, onFocus() {} }));
  assert.equal(presentationReads, preparedPresentationReads, 'Moving the heatmap cursor reuses bucket presentation facts');
  state.render(() => localHeatmap.Heatmap({ data, mode: 'after', definitions: resourceDefinitions.map(row => row.key === 'machine_high_pressure_count' ? { ...row, label: '新的负荷定义' } : row), onCursor() {}, onFocus() {} }));
  assert(presentationReads > preparedPresentationReads, 'A changed metric definition rebuilds its affected presentation');
  const sideData = payload().data, compared = sideData.heatmap.items[0].cells[0];
  compared.after = metricWindow({ utilization_ratio: 1, occupied_hours: 8, high_pressure: true, zero_capacity_task: true, demand_overload: true, conflict: true });
  compared.before = metricWindow({ utilization_ratio: 0.852, occupied_hours: 6.816, high_pressure: false, zero_capacity_task: null, demand_overload: false, conflict: false }); compared.deltas.utilization_ratio = 0.148;
  for (const mode of ['after', 'before', 'delta']) {
    const modeTree = state.render(() => localHeatmap.Heatmap({ data: { ...sideData, heatmap: { ...sideData.heatmap } }, definitions: resourceDefinitions, mode, onCursor() {}, onFocus() {} })), cell = nodes(modeTree).find(node => node.props['data-heatmap-row'] === 0 && node.props['data-heatmap-column'] === 0);
    assert.equal(cell.props['aria-label'], cell.props.title, '提示与读屏共享当前侧的数值和告警');
    for (const flag of ['data-pressure', 'data-zero-capacity', 'data-conflict']) assert.equal(cell.props[flag], mode === 'after' ? true : undefined, '颜色标记沿显示侧使用明确为真的告警');
    if (mode === 'before') {
      assert(text(cell).includes('85.2%') && cell.props.title.includes('固定对照：可排 8 小时，班表内占用 6.816 小时'), '固定对照显示自己的占用与容量');
      assert.equal(text(cell), '85.2%', '已知正常日格只突出数值，未知零容量依据留在提示'); assert(cell.props.title.includes('无可排时段工作是否发生待确认'));
      for (const warning of ['高负荷设备', '无可排时段仍有工作', '需求超载', '班表内冲突']) assert(!cell.props.title.includes(warning), '固定对照不继承查看方案的告警:' + warning);
    } else if (mode === 'delta') {
      assert(cell.props.title.includes('当前方案：高负荷设备') && cell.props.title.includes('当前方案：需求超载') && cell.props.title.includes('当前方案：班表内冲突'), '差值格保留告警事实所属侧');
      assert(cell.props.title.includes('固定对照：可排 8 小时，班表内占用 6.816 小时'), '差值提示分别标注两侧事实');
      assert(cell.props.title.includes('固定对照：无可排时段工作是否发生待确认') && !text(cell).includes('待确认'), '差值保留所属侧的未知依据，主格只突出明确警报');
    }
  }
  compared.before = metricWindow({ state: 'partial', calendar_state: 'unavailable', available_hours: 0, utilization_ratio: null, high_pressure: null, zero_capacity_task: null, demand_overload: null, conflict: null });
  const pendingTree = state.render(() => localHeatmap.Heatmap({ data: sideData, definitions: resourceDefinitions, mode: 'before', onCursor() {}, onFocus() {} })), pendingCell = nodes(pendingTree).find(node => node.props['data-heatmap-row'] === 0 && node.props['data-heatmap-column'] === 0);
  assert.equal(pendingCell.props['data-pressure'], undefined); assert.equal(pendingCell.props['data-zero-capacity'], undefined); assert.equal(pendingCell.props['data-conflict'], undefined);
  assert.equal(text(pendingCell), '待确认'); assert.equal(pendingCell.props['data-value-state'], 'unknown'); assert.equal(compared.before.zero_capacity_task, null, '零容量的安排状态未知继续与已知休息分开');
  assert(pendingCell.props.title.includes('高负荷设备待确认') && pendingCell.props.title.includes('无可排时段工作是否发生待确认') && pendingCell.props.title.includes('需求超载待确认') && pendingCell.props.title.includes('班表内冲突待确认'), '零容量与未知标记保留待确认状态');
  const preservedRest = { ...zero, calendar_state: 'complete', actual_work_state: 'not_recorded', occupied_hours: 0, zero_capacity_task: null, outside_calendar_hours: 24, span_occupied_hours: 24, overlap_hours: 0 }, savedRest = clone(preservedRest);
  compared.before = clone(preservedRest); compared.after = clone(preservedRest);
  for (const mode of ['before', 'after']) {
    const restTree = state.render(() => localHeatmap.Heatmap({ data: { ...sideData, heatmap: { ...sideData.heatmap } }, definitions: resourceDefinitions, mode, onCursor() {}, onFocus() {} })), restCell = nodes(restTree).find(node => node.props['data-heatmap-row'] === 0 && node.props['data-heatmap-column'] === 0);
    assert.equal(text(restCell), '休息'); assert.equal(restCell.props['data-value-state'], 'not_applicable'); assert.equal(restCell.props['data-zero-capacity'], undefined); assert.equal(restCell.props['data-conflict'], undefined);
    assert(restCell.props['aria-label'].includes('无可排时段工作是否发生待确认'), '已确认休息的24小时保留跨度不升级成未知班表，实际工作缺项继续保留读屏提示');
    assert.equal(compared[mode].utilization_ratio, null, '无容量不补成0%'); assert.deepEqual(clone(compared[mode]), savedRest, '两侧原始未知工作信号及保留跨度全部保持');
  }
  compared.before = { ...zero, zero_capacity_task: true };
  const occupiedZero = localHeatmap.cellPresentation(sideData.heatmap.items[0], compared, 'before', '高负荷设备', 'available');
  assert.equal(occupiedZero.text, '无可排时段仍有工作'); assert.equal(occupiedZero.zeroCapacity, true);
  compared.before = metricWindow({ utilization_ratio: 0, occupied_hours: 0, high_pressure: false, conflict: false });
  assert.equal(localHeatmap.cellText(compared, 'before', 'available'), '0.0%', '真实空闲显示0，不归入休息或未知');
  for (const secondStart of [dates[0] + 'T18:30:00', dates[1] + 'T00:00:00', dates[1] + 'T00:30:00']) {
    const shiftEnvelope = payload({ grain: 'shift' }), shiftData = shiftEnvelope.data, firstCell = shiftData.heatmap.items[0].cells[0];
    firstCell.start = dates[0] + 'T06:30:00'; firstCell.end = dates[0] + 'T10:30:00';
    shiftData.heatmap.items[0].cells.splice(1, 0, { ...clone(firstCell), bucket_key: dates[0] + '-night', start: secondStart, end: dates[1] + 'T02:30:00' });
    shiftData.heatmap.items[0].continuations.push({ group_key: dates[1], bucket_key: dates[0] + '-night', date: dates[0], start: secondStart, end: dates[1] + 'T02:30:00', continuation_start: secondStart > dates[1] + 'T00:00:00' ? secondStart : dates[1] + 'T00:00:00', continuation_end: dates[1] + 'T02:30:00', basis: 'continuation_of_archived_work_period' });
    assert.deepEqual(await readResource(shiftEnvelope, { ...common, grain: 'shift' }), shiftData);
    const nightFocus = [], shiftTree = state.render(() => localHeatmap.Heatmap({ data: shiftData, definitions: resourceDefinitions, mode: 'after', onCursor() {}, onFocus: (...values) => nightFocus.push(values) }));
    const shiftButtons = nodes(shiftTree).filter(node => node.props['data-heatmap-row'] === 0 && node.props['data-resource-date'] === dates[0]);
    assert.equal(shiftButtons.length, 2, '同资源同日真实多班段保持独立格');
    assert(shiftButtons[0].props['aria-label'].includes('06:30') && shiftButtons[1].props['aria-label'].includes('02:30'), '班次按钮沿真实归档边界与跨夜结束展示');
    assert.equal(localHeatmap.cellPresentation(shiftData.heatmap.items[0], firstCell, 'after', '高负荷设备', 'available').compactText, WorkbenchFormat.compactRange(firstCell.start, firstCell.end), 'R5-OD-1b：cellPresentation 一次产出 compactText 供班次格复用');
    const continuation = nodes(shiftTree).find(node => node.props['data-resource-continuation']);
    assert(continuation && text(continuation).includes('班段延续'), '续日格使用说明链接，保留原完整夜班的一次计时');
    assert.equal(continuation.props['data-resource-ref'], machines[0], '班段延续按钮携带精确资源身份 data-resource-ref');
    continuation.props.onClick(); assert.equal(nightFocus[0][1].start, secondStart); assert.equal(nightFocus[0][1].end, dates[1] + 'T02:30:00', '延续链接读取原完整班段');
    assert.equal(nightFocus[0][2], 'continuation', '点击班段延续标记 trigger=continuation');
    shiftButtons[0].props.onClick();
    assert.equal(nightFocus[1][2], 'cell', '点击主班段格标记 trigger=cell');
    if (secondStart === dates[0] + 'T18:30:00') {
      const blockedCursors = []; let prevented = false;
      const disabledShiftTree = state.render(() => localHeatmap.Heatmap({ data: shiftData, definitions: resourceDefinitions, mode: 'after', disabled: true, onCursor: value => blockedCursors.push(value), onFocus() {} }));
      assert.equal(nodes(disabledShiftTree).find(node => node.props['aria-label'] === '资源热力图指标').props.disabled, true, 'disabled 时热力图指标下拉框禁用');
      assert(nodes(disabledShiftTree).filter(node => node.props['data-resource-entry']).every(node => node.props.disabled === true), 'disabled 时热力图资源入口禁用');
      const disabledContinuations = nodes(disabledShiftTree).filter(node => node.props['data-resource-continuation']);
      assert(disabledContinuations.length > 0 && disabledContinuations.every(node => node.props.disabled === true), 'disabled 时班段延续按钮存在且全部禁用');
      const disabledCells = nodes(disabledShiftTree).filter(node => node.props.className === 'rres-day-cell');
      assert(disabledCells.length > 0 && disabledCells.every(node => node.props.disabled === true), 'disabled 时热力图时段格全部禁用');
      disabledCells[0].props.onKeyDown({ key: 'ArrowRight', preventDefault() { prevented = true; } });
      assert.equal(prevented, false, 'disabled 时方向键不拦截也不移动热力图焦点');
      assert.equal(blockedCursors.length, 0, 'disabled 时键盘导航不回写焦点');
    }
  }
  const preciseQuery = { ...common, resource_ref: machines[0], grain: 'hour', bucket_start: dates[0] + 'T08:00:00', bucket_end: dates[0] + 'T09:00:00' }, preciseResult = payload(preciseQuery, 'resource-days');
  preciseResult.data.items[0].after.tasks[0].occupied_hours = 0.125;
  state.reset();
  const preciseTree = state.render(() => expand(h(localResources.SelectedWindow, { result: preciseResult, query: preciseQuery, definitions: resourceDefinitions, whole: false, revealToken: null, onRevealed() {}, onQuery() {}, onClose() {}, onWhole() {}, onDrill() {} })));
  assert(text(preciseTree).includes('0.125'), '时段贡献使用共同接口保存数值，页面不以安排跨度重算工时');
  // R2-MIN-5：亚分钟/亚秒桶与区间自动展开秒和微秒，消除同分钟折叠；SelectedWindow 标题、整窗提示、分段标题、班内冲突、保留安排与保留重叠均具备精确时间 title。
  assert.equal(WorkbenchFormat.compactRange('2026-09-09T08:00:00.200000', '2026-09-09T08:00:00.600000'), '09-09 08:00:00.200000 至 08:00:00.600000');
  assert.equal(WorkbenchFormat.compactRange('2026-09-09T08:00:00', '2026-09-09T08:00:30'), '09-09 08:00:00 至 08:00:30');
  assert.equal(WorkbenchFormat.compactRange('2026-09-09T08:00:00.200000', '2026-09-09T08:01:00.600000'), '09-09 08:00 至 08:01', '跨分钟常规区间保持既有分钟紧凑显示');
  assert.deepEqual(
    clone(WorkbenchFormat.rangeWithTitle('2026-09-09T08:00:00.200000', '2026-09-09T08:00:00.600000')),
    { text: '09-09 08:00:00.200000 至 08:00:00.600000', title: '2026-09-09 08:00:00.200000 至 2026-09-09 08:00:00.600000' }
  );
  {
    const subSecStart = dates[0] + 'T08:00:00.200000', subSecEnd = dates[0] + 'T08:00:00.600000';
    const subSecQuery = { ...common, resource_ref: machines[0], grain: 'shift', bucket_start: subSecStart, bucket_end: subSecEnd };
    const subSecResult = payload(subSecQuery, 'resource-days');
    const subSecItem = subSecResult.data.items[0];
    subSecItem.after.tasks[0].start = subSecStart;
    subSecItem.after.tasks[0].end = subSecEnd;
    subSecItem.after.conflicts = [{ start: dates[0] + 'T08:00:00.250000', end: dates[0] + 'T08:00:00.550000', drill: drill(subSecQuery, machines[0]) }];
    subSecItem.after.reservations = [{ row_ref: ref(510), operation_ref: ref(511), batch_ref: ref(512), batch_label: 'B-2', process_label: '精磨', start: dates[0] + 'T08:00:00.200000', end: dates[0] + 'T08:00:00.500000', span_hours: 0.0001, occupied_hours: 0.0001 }];
    subSecItem.after.reservation_overlaps = [{ start: dates[0] + 'T08:00:00.300000', end: dates[0] + 'T08:00:00.450000' }];
    const subSecState = hooks(), { window: subSecWin } = runtime(subSecState), subSecRes = getMod(subSecWin, 'RunDecisionResources.jsx');
    const subSecTree = subSecState.render(() => expand(h(subSecRes.SelectedWindow, { result: subSecResult, query: subSecQuery, definitions: resourceDefinitions, whole: false, revealToken: null, onRevealed() {}, onQuery() {}, onClose() {}, onWhole() {}, onDrill() {} })));
    const headingNode = nodes(subSecTree).find(node => node.type === 'h3');
    assert(text(headingNode).includes('12-01 08:00:00.200000 至 08:00:00.600000'), 'SelectedWindow 标题展开亚秒区间，不坍缩为同一分钟');
    assert.equal(headingNode.props.title, '2026-12-01 08:00:00.200000 至 2026-12-01 08:00:00.600000');
    const titledTexts = new Map(nodes(subSecTree).filter(node => node.props && node.props.title).map(node => [node.props.title, text(node)]));
    assert(titledTexts.get('2026-12-01 08:00:00.250000 至 2026-12-01 08:00:00.550000')?.includes('12-01 08:00:00.250000 至 08:00:00.550000'), '班内冲突具备精确时间 title 与亚秒展示');
    assert(titledTexts.get('2026-12-01 08:00:00.200000 至 2026-12-01 08:00:00.500000')?.includes('12-01 08:00:00.200000 至 08:00:00.500000'), '保留安排具备精确时间 title 与亚秒展示');
    assert(titledTexts.get('2026-12-01 08:00:00.300000 至 2026-12-01 08:00:00.450000')?.includes('保留安排重叠'), '保留安排重叠具备精确时间 title 与亚秒展示');
  }
  const revealState = hooks(), { window: revealWindow } = runtime(revealState), revealResources = getMod(revealWindow, 'RunDecisionResources.jsx'), revealed = [], consumed = [];
  const openerBtn = { tagName: 'BUTTON' }, otherInput = { tagName: 'INPUT' };
  revealWindow.document.activeElement = openerBtn;
  const revealProps = { result: preciseResult, query: preciseQuery, definitions: resourceDefinitions, whole: false, revealToken: { token: 1, opener: openerBtn }, onRevealed: id => consumed.push(id), onQuery() {}, onClose() {}, onWhole() {}, onDrill() {} };
  const revealTree = revealState.render(() => revealResources.SelectedWindow(revealProps));
  nodes(revealTree).find(node => node.type === 'h3').props.ref.current = { focus: options => revealed.push(['focus', options]), scrollIntoView: options => revealed.push(['scroll', options]) };
  revealState.flush(); assert.equal(revealed[0][0], 'focus'); assert.equal(revealed[0][1].preventScroll, true); assert.equal(revealed[1][1].block, 'start', '主动查看资源后从顶栏下方展示标题、关键数值及原因');
  assert.deepEqual(consumed, [1], '主动聚焦后立即消费单次令牌');
  revealState.render(() => revealResources.SelectedWindow({ ...revealProps, revealToken: null, query: { ...preciseQuery, focus_date: dates[1] } })); revealState.flush();
  assert.equal(revealed.length, 2, '无聚焦令牌的浏览或被动刷新不抢夺焦点');
  revealState.render(() => revealResources.SelectedWindow({ ...revealProps, revealToken: { token: 2, opener: openerBtn } })); revealState.flush();
  assert.equal(revealed.length, 4, '已命中缓存再次主动点击签发新令牌时仍当场聚焦');
  assert.deepEqual(consumed, [1, 2]);
  // MINOR-12：异步加载期间焦点移入其他输入控件时，消费令牌但不抢夺焦点也不滚动。
  revealWindow.document.activeElement = otherInput;
  revealState.render(() => revealResources.SelectedWindow({ ...revealProps, revealToken: { token: 3, opener: openerBtn } })); revealState.flush();
  assert.equal(revealed.length, 4, '焦点已移入其他输入框时绝不抢夺焦点或滚动');
  assert.deepEqual(consumed, [1, 2, 3], '跳过抢焦点时仍必须消费令牌');
  revealWindow.document.activeElement = revealWindow.document.body;
  revealState.render(() => revealResources.SelectedWindow({ ...revealProps, revealToken: { token: 4, opener: openerBtn } })); revealState.flush();
  assert.equal(revealed.length, 6, '原触发按钮卸载落回 body 时仍正常聚焦新标题');
  assert.deepEqual(consumed, [1, 2, 3, 4]);
  preciseResult.data.items[0].after.contribution_operation_count = null; preciseResult.data.items[0].after.known_contribution_operation_count = 1;
  const partialTree = state.render(() => expand(h(localResources.SelectedWindow, { result: preciseResult, query: preciseQuery, definitions: resourceDefinitions, whole: false, revealToken: null, onRevealed() {}, onQuery() {}, onClose() {}, onWhole() {}, onDrill() {} })));
  const partialText = text(partialTree).replace(/\s+/g, ' ');
  assert(partialText.includes('未知') && partialText.includes('已知小计 1'), '缺项贡献工序数保留未知与真实已知小计');
  const wholeResult = payload({ ...common, resource_ref: machines[0] }, 'resource-days'), wholeDrills = [];
  Object.assign(wholeResult.data.summary.after, { occupied_hours: 6.75, utilization_ratio: 0.84375 });
  // 多段实绩工序的贡献行是它的一段实占（decision_resource_engine 明细任务）：钻取带安排行与实占段序号。
  for (const item of wholeResult.data.items) for (const task of item.after.tasks) {
    task.segment_index = 1; Object.assign(task.drill, { operation_ref: task.operation_ref, selected_row_ref: task.row_ref, selected_segment_index: 1 });
  }
  const wholeTree = state.render(() => expand(h(localResources.SelectedWindow, { result: wholeResult, query: common, definitions: resourceDefinitions, whole: true, revealToken: null, onRevealed() {}, onQuery() {}, onClose() {}, onWhole() {}, onDrill: value => wholeDrills.push(value) })));
  assert(text(wholeTree).includes('整个统计范围') && nodes(wholeTree).some(node => node.props.className === 'rres-contribution-row'), '资源整窗在同一邻近详情直接显示贡献，逐日宽表按需展开');
  const wholeSummary = nodes(wholeTree).find(node => node.props.className === 'rres-contribution-summary');
  assert(text(wholeSummary).includes('6.75') && text(wholeSummary).includes('84.4%'), '整个范围摘要直接取summary，独立于本页首格和贡献列表');
  assert(text(wholeTree).includes('以下为本页日期范围') && text(wholeTree).includes(WorkbenchFormat.compactRange(wholeResult.data.display_scope.start, wholeResult.data.display_scope.end)), '本页日期标签沿响应display_scope');
  assert(nodes(wholeTree).some(node => node.type === 'p' && node.props.className === 'rres-window-note' && node.props.title === '2026-12-01 00:00:00 至 2027-01-01 00:00:00'), '整窗范围说明具备精确时间 title');
  assert(nodes(wholeTree).some(node => node.type === 'h4' && node.props.title === '2026-12-01 00:00:00 至 2026-12-02 00:00:00'), '整窗贡献分段标题具备精确时间 title');
  nodes(wholeTree).find(node => node.props['data-resource-batch']).props.onClick();
  assert.equal(wholeDrills[0].batch_ref, ref(502)); assert.equal(wholeDrills[0].operation_ref, undefined, '批次入口读取当前贡献批次，并清除单工序定位');
  assert.equal(wholeDrills[0].selected_row_ref, undefined); assert.equal(wholeDrills[0].selected_segment_index, undefined, '批次入口同时清除实占段定位');
  nodes(nodes(wholeTree).find(node => node.props.className === 'rres-contribution-row')).find(node => node.props.icon === 'chart-gantt').props.onClick();
  assert.deepEqual([wholeDrills[1].selected_row_ref, wholeDrills[1].selected_segment_index], [ref(500), 1], '看甘特定位到这道工序的这一段实占');
  const narrowed = R.storedQuery({ resource_ref: machines[0], day_resource_ref: machines[0], day_bucket_start: start, day_bucket_end: dates[0] + 'T23:59:59', day_snapshot_ref: token, heatmap_focus: { resource_ref: machines[0], bucket_key: dates[0] } }, scope(common).resource_refs, { range_start: dates[1] + 'T00:00:00', range_end: end });
  assert.equal(narrowed.day_bucket_start, undefined); assert.equal(narrowed.day_snapshot_ref, undefined); assert.equal(narrowed.resource_ref, machines[0], '收窄共同窗口清旧时段，保留有效永久资源选择');
  const retained = R.storedQuery({ resource_kind: 'machine', resource_ref: outside, day_resource_ref: outside, page: 2, day_page: 2, snapshot_ref: token, day_snapshot_ref: token, heatmap_focus: { resource_ref: outside, date: dates[0] } }, scope(common).resource_refs, scope(common));
  assert.equal(retained.resource_ref, undefined); assert.equal(retained.day_resource_ref, undefined); assert.equal(retained.snapshot_ref, undefined); assert.equal(retained.page, 1);
  assert.equal(R.storedQuery({ resource_ref: machines[0], day_resource_ref: machines[0] }, scope(common).resource_refs, scope(common)).day_resource_ref, machines[0], 'cohort 收缩仍保留有效资源选择');
  assert.equal(RunCandidateModel.resourceMatches({ machine: { ref: machines[0] }, operator: { ref: operators[1] }, occupied_machine_refs: [machines[0]], occupied_operator_refs: [operators[1]] }, { kind: 'operator', ref: operators[0] }), false, '甘特使用实际种类和永久身份过滤安排');
  assert.equal(RunCandidateModel.resourceMatches({ machine: { ref: machines[0] }, operator: { ref: operators[1] }, occupied_machine_refs: [machines[0], machines[1]], occupied_operator_refs: [operators[1], operators[0]] }, { kind: 'operator', ref: operators[0] }), true, '多段实绩按 occupied_*_refs 命中第二段人员');
  const rangeState = hooks(), { window: rangeWindow } = runtime(rangeState), rangeResources = getMod(rangeWindow, 'RunDecisionResources.jsx'), ranges = [], returns = [];
  let rejectUpstream = false;
  const rangeProps = { scope: { range_start: '2026-12-01T08:00:00.123456', range_end: '2026-12-02T18:00:00.654321' }, title: '统计时间', onRange: value => { if (rejectUpstream) throw new Error('上游拒绝范围'); ranges.push(value); } };
  let rangeTree = rangeState.render(() => rangeResources.RangeControls(rangeProps)); rangeState.flush();
  assert(!nodes(rangeTree).some(node => node.type === 'form'), '统计时间默认只保留紧凑入口');
  nodes(rangeTree).find(node => node.props.ref).props.ref.current = { querySelector: () => ({ focus: options => returns.push(options) }) };
  nodes(rangeTree).find(node => node.props['data-resource-range-entry']).props.onClick();
  rangeTree = rangeState.render(() => rangeResources.RangeControls(rangeProps));
  assert.equal(nodes(rangeTree).find(node => node.props['aria-label'] === '统计时间开始').props.value, '2026-12-01 08:00:00.123456', '编辑显示使用系统格式并保留秒和小数');
  // R4-MIN-8：清空单边时间或上游准入拒绝时，保持表单展开并直接显示错误提示，不先收起表单藏匿 ErrorBox。
  nodes(rangeTree).find(node => node.props['aria-label'] === '统计时间开始').props.onChange({ target: { value: '' } });
  rangeTree = rangeState.render(() => rangeResources.RangeControls(rangeProps));
  nodes(rangeTree).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  rangeTree = rangeState.render(() => rangeResources.RangeControls(rangeProps));
  assert(nodes(rangeTree).some(node => node.type === 'form'), '清空开始时间点应用范围保持表单展开');
  assert(nodes(rangeTree).some(node => node.type === 'error-box' && node.props.error && /时间范围/.test(node.props.error.message)), '清空开始时间直接显示可见错误提示');
  assert.equal(ranges.length, 0); assert.equal(returns.length, 0);
  nodes(rangeTree).find(node => node.props['aria-label'] === '统计时间开始').props.onChange({ target: { value: '2026-12-01T09:15:00.250000' } });
  rangeTree = rangeState.render(() => rangeResources.RangeControls(rangeProps));
  nodes(rangeTree).find(node => node.props['aria-label'] === '统计时间结束').props.onChange({ target: { value: '   ' } });
  rangeTree = rangeState.render(() => rangeResources.RangeControls(rangeProps));
  nodes(rangeTree).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  rangeTree = rangeState.render(() => rangeResources.RangeControls(rangeProps));
  assert(nodes(rangeTree).some(node => node.type === 'form'), '清空结束时间点应用范围保持表单展开');
  assert(nodes(rangeTree).some(node => node.type === 'error-box' && node.props.error && /时间范围/.test(node.props.error.message)), '清空结束时间直接显示可见错误提示');
  assert.equal(ranges.length, 0); assert.equal(returns.length, 0);
  nodes(rangeTree).find(node => node.props['aria-label'] === '统计时间结束').props.onChange({ target: { value: '2026-12-02 18:00:00.654321' } });
  rangeTree = rangeState.render(() => rangeResources.RangeControls(rangeProps));
  assert.equal(nodes(rangeTree).find(node => node.props['aria-label'] === '统计时间开始').props.value, '2026-12-01T09:15:00.250000', 'onChange 原样保留日期选择器回填的规范 T 分隔串');
  rejectUpstream = true;
  nodes(rangeTree).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  rangeTree = rangeState.render(() => rangeResources.RangeControls(rangeProps));
  assert(nodes(rangeTree).some(node => node.type === 'form'), '上游 onRange 拒绝时保持表单展开');
  assert(nodes(rangeTree).some(node => node.type === 'error-box' && node.props.error && node.props.error.message === '上游拒绝范围'), '上游拒绝错误保留在展开表单中展示');
  assert.equal(returns.length, 0);
  rejectUpstream = false;
  nodes(rangeTree).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  rangeTree = rangeState.render(() => rangeResources.RangeControls(rangeProps));
  assert.deepEqual(clone(ranges[0]), { range_start: '2026-12-01T09:15:00.250000', range_end: rangeProps.scope.range_end }); assert.equal(returns.length, 1); assert.equal(returns[0].preventScroll, true);
  assert(!nodes(rangeTree).some(node => node.type === 'form'), '应用统计时间后收起表单并将焦点还入口');
}
const turns = async () => { for (let i = 0; i < 8; i++) await Promise.resolve(); };
async function paneContracts() {
  const { state, window: local } = runtime(), localResources = getMod(local, 'RunDecisionResources.jsx'), localHeatmap = getMod(local, 'RunDecisionResourceHeatmap.jsx'), calls = [], daily = [], signals = [];
  const overview = { data: { run: { run_ref: run }, scope: scope(common), metric_definitions: resourceDefinitions }, meta: { snapshot_ref: token } }, props = { result: overview, query: {}, onQuery: next => { props.query = next; }, onView: () => {}, onRange() {}, onDrill() {}, enabled: true };
  // Pane reads RunDecisionAPI.resources/resourceDays itself; the routes answer the real requests and record the query the backend receives.
  let answerResources = call => { const q = sent(call); calls.push(q); signals.push(call.signal); return calls.length === 1 ? json(failure('storage_failure', '首读失败'), 500) : payload(q); };
  let answerDays = call => { const q = sent(call); daily.push(q); return payload(q, 'resource-days'); };
  routes[DECISION + 'resources'] = call => answerResources(call); routes[DECISION + 'resource-days'] = call => answerDays(call);
  let tree; async function render() { for (let i = 0; i < 3; i++) { tree = state.render(() => localResources.Pane(props)); state.flush(); await turns(); } }
  await render(); assert.equal(calls.length, 1); assert(nodes(tree).some(node => node.type === 'error-box' && node.props.error));
  assert.equal(calls[0].heatmap_size, 7, '默认使用后端已有合法7时段，保持用户显式页大小');
  nodes(tree).find(node => node.props['aria-label'] === '刷新资源影响').props.onClick(); await render(); assert.equal(calls.length, 2, '资源首读失败可刷新重试');
  nodes(tree).find(node => node.type === 'pager' && node.props.label === '资源影响').props.onPage(2); await render(); assert.equal(calls.at(-1).page, 2); assert.equal(calls.at(-1).snapshot_ref, token);
  const map = nodes(tree).find(node => node.type === localHeatmap.Heatmap);
  map.props.onPage(2); await render(); assert.equal(calls.at(-1).heatmap_page, 2); assert.equal(calls.at(-1).snapshot_ref, token);
  const nextMap = nodes(tree).find(node => node.type === localHeatmap.Heatmap), before = calls.length;
  nextMap.props.onCursor({ resource_ref: machines[20], date: dates[14] }); await render(); assert.equal(calls.length, before, '日格焦点变化不重读资源');
  nextMap.props.onFocus({ resource_ref: machines[20] }, { date: dates[24], bucket_key: dates[24], start: dates[24] + 'T00:00:00', end: dates[24] + 'T23:59:59' }, 10); await render(); assert.equal(daily.at(-1).bucket_start, dates[24] + 'T00:00:00', '点击时段读取精确起止范围，独立绑定明细快照'); assert.equal(daily.at(-1).bucket_end, dates[24] + 'T23:59:59');
  // MINOR-10：主动点击格子拿到单次聚焦令牌并消费；已命中缓存再次点同一格签发新令牌；被动切换候选/父快照续读令牌为 null 绝不抢焦点。
  const firstDayNode = nodes(tree).find(node => node.type === localResources.SelectedWindow);
  const firstReveal = firstDayNode.props.revealToken;
  assert.equal(typeof firstReveal.token, 'number', '主动点击热力图格子后 SelectedWindow 收到单次聚焦令牌');
  firstDayNode.props.onRevealed(firstReveal.token); await render();
  assert.equal(nodes(tree).find(node => node.type === localResources.SelectedWindow).props.revealToken, null, '聚焦消费后令牌立即清空');
  const readsBeforeSameCell = daily.length;
  const activeOpener = { tagName: 'BUTTON' };
  local.document.activeElement = activeOpener;
  nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }, { date: dates[24], bucket_key: dates[24], start: dates[24] + 'T00:00:00', end: dates[24] + 'T23:59:59' }); await render();
  assert.equal(daily.length, readsBeforeSameCell, '重复点击同一已缓存格子不重发逐日请求');
  const secondDayNode = nodes(tree).find(node => node.type === localResources.SelectedWindow);
  assert(typeof secondDayNode.props.revealToken.token === 'number' && secondDayNode.props.revealToken.token > firstReveal.token, '重复主动点同一缓存格仍签发新聚焦令牌当场聚焦');
  assert.equal(secondDayNode.props.revealToken.opener, activeOpener, '聚焦令牌携带发起时的 activeElement');
  secondDayNode.props.onRevealed(secondDayNode.props.revealToken.token); await render();
  local.document.activeElement = undefined;
  props.result = { ...overview, meta: { snapshot_ref: 'u'.repeat(32) } }; await render();
  assert.equal(nodes(tree).find(node => node.type === localResources.SelectedWindow).props.revealToken, null, '切换候选或父快照触发的被动续读无聚焦令牌，绝不抢夺焦点');
  props.result = overview; await render();
  assert.equal(nodes(tree).find(node => node.type === localResources.SelectedWindow).props.revealToken, null, '切回原候选被动续读同样不抢夺焦点');
  const refreshButton = () => nodes(tree).find(node => node.props['aria-label'] === '刷新资源影响'), openDays = daily.length;
  refreshButton().props.onClick(); await render(); assert.equal(daily.length, openDays + 1, '刷新资源影响同时重读已展开的逐日明细，只读一次');
  nodes(tree).find(node => node.type === localResources.SelectedWindow).props.onQuery({ page: 2 }, true); await render(); assert.equal(daily.at(-1).snapshot_ref, token);
  // 定位甘特、分页只认当前结果：资源读取在途时旧热力图与资源表照常显示但都不交出；上层过渡展示时逐日明细同样不交出。
  const leaf = () => ({ pager: nodes(tree).find(node => node.type === 'pager' && node.props.label === '资源影响'), map: nodes(tree).find(node => node.type === localHeatmap.Heatmap),
    table: nodes(tree).find(node => node.type === localResources.ResourceTable), rankings: nodes(tree).find(node => node.type === localResources.Rankings),
    size: nodes(tree).find(node => node.props['aria-label'] === '资源影响每页条数'), day: nodes(tree).find(node => node.type === localResources.SelectedWindow) });
  const topControls = () => ({
    segments: ['资源影响种类', '资源时间粒度', '资源压力筛选'].flatMap(label => nodes(nodes(tree).find(node => node.props['aria-label'] === label)).filter(node => node.type === 'button')),
    selects: ['资源高负荷关注线', '资源贡献范围', '资源影响筛选资源', '资源全部状态筛选', '资源影响排序', '资源影响顺序', '资源影响每页条数'].map(label => nodes(tree).find(node => node.props['aria-label'] === label)),
  });
  const inspect = runtime(), inspectHeatmap = getMod(inspect.window, 'RunDecisionResourceHeatmap.jsx'), inspectResources = getMod(inspect.window, 'RunDecisionResources.jsx');
  const expandLeaf = (Component, componentProps) => { inspect.state.reset(); return inspect.state.render(() => expand(h(Component, componentProps))); };
  function assertInteractiveDisabled(expected, label, checkWholeButton = false) {
    const mapTree = expandLeaf(inspectHeatmap.Heatmap, leaf().map.props);
    const metricSelect = nodes(mapTree).find(node => node.props['aria-label'] === '资源热力图指标');
    const sizeSelect = nodes(mapTree).find(node => node.props['aria-label'] === '资源热力图日期每页');
    const entries = nodes(mapTree).filter(node => node.props['data-resource-entry']);
    const cells = nodes(mapTree).filter(node => node.props.className === 'rres-day-cell');
    assert.equal(metricSelect.props.disabled, expected, label + '：热力图指标选择框 disabled=' + expected);
    assert.equal(sizeSelect.props.disabled, expected, label + '：热力图日期每页 disabled=' + expected);
    assert(entries.length > 0 && entries.every(node => node.props.disabled === expected), label + '：热力图资源入口 disabled=' + expected);
    assert(cells.length > 0 && cells.every(node => node.props.disabled === expected), label + '：热力图时段格 disabled=' + expected);
    const tableTree = expand(h(localResources.ResourceTable, leaf().table.props));
    const dayButtons = nodes(tableTree).filter(node => node.type === 'button' && text(node) === '查看逐日');
    assert(dayButtons.length > 0 && dayButtons.every(node => node.props.disabled === expected), label + '：资源表查看逐日按钮 disabled=' + expected);
    const rankingsTree = expand(h(localResources.Rankings, leaf().rankings.props));
    const rankingButtons = nodes(rankingsTree).filter(node => node.type === 'button');
    assert(rankingButtons.length > 0 && rankingButtons.every(node => node.props.disabled === expected), label + '：排行榜所有按钮 disabled=' + expected);
    if (checkWholeButton) {
      assert.equal(leaf().day.props.whole, false, label + '：单时段展开态显示查看整个范围按钮');
      const dayTree = expandLeaf(inspectResources.SelectedWindow, leaf().day.props);
      const wholeButton = nodes(dayTree).find(node => node.type === 'button' && text(node) === '查看整个范围');
      assert(wholeButton && wholeButton.props.disabled === expected, label + '：SelectedWindow 查看整个范围按钮 disabled=' + expected);
    }
  }
  const pressure = value => nodes(tree).find(node => node.props['aria-label'] === '资源全部状态筛选').props.onChange({ target: { value } });
  const liveResources = answerResources; let releaseResources;
  answerResources = call => { const q = sent(call); calls.push(q); return new Promise(resolve => { releaseResources = () => resolve(payload(q)); }); };
  pressure('high_pressure'); await render();
  assert(leaf().map && leaf().table, '资源读取在途时旧热力图与资源表照常显示');
  assert.equal(leaf().pager.props.disabled, true, '资源读取在途时分页不可点'); assert.equal(leaf().map.props.disabled, true, '资源读取在途时热力图日期分页不可点');
  assert.equal(leaf().size.props.disabled, true); assert.equal(leaf().table.props.onDrill, null, '资源读取在途时资源表定位甘特不可点');
  assert.equal(leaf().table.props.onFocus, null, '资源读取在途时资源表查看逐日不可点');
  assert.equal(leaf().rankings.props.onFocus, null, '资源读取在途时排行榜聚焦入口不可点');
  assertInteractiveDisabled(true, '资源筛选读取在途');
  assert.equal(typeof leaf().day.props.onDrill, 'function', '逐日明细按自己的读取身份准入，不受资源读取在途影响'); assert(leaf().day.props.live);
  releaseResources(); await render(); answerResources = liveResources;
  assert.equal(leaf().pager.props.disabled, false); assert.equal(leaf().map.props.disabled, false); assert.equal(typeof leaf().table.props.onDrill, 'function', '资源读回后定位甘特恢复');
  assertInteractiveDisabled(false, '资源筛选读回后', true);
  props.stale = true; await render();
  assert.equal(leaf().pager.props.disabled, true, '上层过渡展示时资源分页不可点'); assert.equal(leaf().map.props.disabled, true); assert.equal(leaf().table.props.onDrill, null);
  assert.equal(leaf().table.props.onFocus, null, '上层过渡展示时资源表查看逐日不可点');
  assert.equal(leaf().rankings.props.onFocus, null, '上层过渡展示时排行榜聚焦入口不可点');
  assert.equal(leaf().rankings.props.onAll, null, '上层过渡展示时排行榜展开全部不可点');
  assert(topControls().segments.length === 9 && topControls().segments.every(node => node.props.disabled === true), '上层过渡展示时顶部种类/粒度/压力分段按钮全部禁用');
  assert(topControls().selects.length === 7 && topControls().selects.every(node => node.props.disabled === true), '上层过渡展示时资源筛选与排序下拉框全部禁用');
  assertInteractiveDisabled(true, '上层过渡展示 stale=true 期间', true);
  assert.equal(leaf().day.props.live, null, '上层过渡展示时逐日明细不交出导出与分页'); assert.equal(leaf().day.props.onDrill, null, '上层过渡展示时逐日明细定位甘特不可点');
  props.stale = false; await render();
  assert(topControls().segments.every(node => node.props.disabled === false), '退出过渡展示后分段按钮恢复可用');
  assert(topControls().selects.every(node => node.props.disabled === false), '退出过渡展示后下拉框恢复可用');
  assert.equal(typeof leaf().table.props.onFocus, 'function'); assert.equal(typeof leaf().rankings.props.onFocus, 'function'); assert.equal(typeof leaf().rankings.props.onAll, 'function');
  assertInteractiveDisabled(false, '退出过渡展示 stale=false 后', true);
  pressure('all'); await render();
  const pagedDays = daily.length; refreshButton().props.onClick(); await render();
  assert.equal(daily.length, pagedDays + 1); assert.equal(daily.at(-1).snapshot_ref, undefined, '刷新放弃逐日明细旧快照，并只读一次');
  const resourceDays = answerDays; answerDays = () => new Promise(() => {});
  refreshButton().props.onClick(); await render(); nodes(tree).find(node => node.type === 'button' && text(node) === '取消逐日读取').props.onClick(); await render();
  answerDays = resourceDays; const cancelledDays = daily.length; refreshButton().props.onClick(); await render();
  assert.equal(daily.length, cancelledDays + 1, '已取消的逐日读取随刷新恢复，只读一次');
  const loadedResources = calls.length, loadedDays = daily.length;
  props.enabled = false; await render(); props.enabled = true; await render();
  assert.equal(calls.length, loadedResources); assert.equal(daily.length, loadedDays, '同上层快照重开资源与逐日面板复用各自成功读取');
  props.enabled = false; props.result = { ...overview, meta: { snapshot_ref: 't'.repeat(32) } }; await render();
  assert.equal(calls.length, loadedResources); assert.equal(daily.length, loadedDays, '隐藏资源面板随上层快照失效而不提前读取');
  props.enabled = true; await render();
  assert.equal(calls.length, loadedResources + 1); assert.equal(daily.length, loadedDays + 1, '重开刷新后的资源与逐日面板各读当前身份一次');
  const visibleQuery = clone(props.query), hiddenQuery = { ...props.query, resource_ref: outside }, normalized = [];
  props.enabled = false; props.query = hiddenQuery; props.onQuery = next => { normalized.push(next); props.query = next; }; await render();
  assert.equal(normalized.length, 0, '隐藏资源面板不回写查询规范化');
  props.query = visibleQuery; props.onQuery = next => { props.query = next; }; props.enabled = true; await render();
  console.log(JSON.stringify({ r18_resources: { same_snapshot_reopen: { resources: 0, days: 0 }, hidden_refresh: { resources: 0, days: 0 }, refreshed_reopen: { resources: 1, days: 1 }, hidden_query_updates: normalized.length } }));
  const remembered = clone(props.query.heatmap_focus), focusEvents = [], readsBeforeClose = calls.length, detailsBeforeClose = daily.length;
  const selectedCell = { disabled: false, dataset: { resourceRef: machines[20], resourceBucket: dates[24] }, focus: options => { focusEvents.push(['cell', options]); nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onCursor(remembered); }, scrollIntoView: options => focusEvents.push(['scroll', options]) };
  const nightBucketKey = dates[24] + '-night';
  const nightMainCell = { disabled: false, dataset: { resourceRef: machines[20], resourceBucket: nightBucketKey }, focus: options => focusEvents.push(['night-cell', options]), scrollIntoView: options => focusEvents.push(['scroll', options]) };
  const nightContinuationBtn = { disabled: false, dataset: { resourceRef: machines[20], resourceContinuation: nightBucketKey }, focus: options => focusEvents.push(['continuation', options]), scrollIntoView: options => focusEvents.push(['scroll', options]) };
  const resourceEntry = { disabled: false, dataset: { resourceEntry: machines[20] }, focus: options => focusEvents.push(['entry', options]), scrollIntoView: options => focusEvents.push(['scroll', options]) };
  // 资源筛选下拉框在「更多筛选」折叠区里：收起时它仍在 DOM 中却不可聚焦，focus 落空，焦点掉到页面开头。
  let filtersOpen = false;
  const resourceSelect = { disabled: false, focus: options => focusEvents.push([filtersOpen ? 'select' : 'select-hidden', options]), scrollIntoView: options => focusEvents.push(['scroll', options]) };
  const enabledOnly = (selector, list) => selector.endsWith(':not(:disabled)') ? list.filter(item => !item.disabled) : list;
  const pane = nodes(tree).find(node => node.props['aria-label'] === '资源使用对照'); let currentCells = [selectedCell], currentContinuations = [], currentEntries = [resourceEntry], queriedSelectors = [];
  pane.props.ref.current = {
    querySelectorAll: selector => {
      queriedSelectors.push(selector);
      return selector.startsWith('.rres-continuation') ? enabledOnly(selector, currentContinuations) : selector.startsWith('.rres-day-cell') ? enabledOnly(selector, currentCells) : selector.startsWith('[data-resource-entry]') ? enabledOnly(selector, currentEntries) : [];
    },
    // 只有限定展开折叠区的选择器，在收起时不命中折叠区里的下拉框。
    querySelector: selector => selector.endsWith('select[aria-label="资源影响筛选资源"]:not(:disabled)') && (filtersOpen || !selector.includes('details.rres-filter-details[open] '))
      ? enabledOnly(selector, [resourceSelect])[0] || null : null,
    focus: options => focusEvents.push(['owner', options]),
    scrollIntoView: options => focusEvents.push(['owner-scroll', options]),
  };
  queriedSelectors.length = 0;
  nodes(tree).find(node => node.type === localResources.SelectedWindow).props.onClose(); await render();
  assert.equal(focusEvents[0][0], 'cell'); assert.equal(focusEvents[0][1].preventScroll, true, '关闭时段明细恢复原热力图时段焦点');
  assert.deepEqual(queriedSelectors, ['.rres-day-cell:not(:disabled)'], 'OD 10：命中主格时短路，不再预扫延续按钮或行首入口');
  assert.equal(props.query.day_resource_ref, undefined, '焦点回写后关闭状态仍保持明细清除'); assert.equal(props.query.heatmap_focus.bucket_key, dates[24]);
  assert.equal(calls.length, readsBeforeClose); assert.equal(daily.length, detailsBeforeClose, '恢复焦点只更新呈现，不重读资源或时段明细');
  // W4 R12 MINOR 4 & W4 R13 MINOR 5 / OD 10：班段明细打开来源与可移动键盘游标解耦，且返焦 DOM 查找惰性短路。
  {
    const nightCellObj = { date: dates[24], bucket_key: nightBucketKey, start: dates[24] + 'T18:30:00', end: dates[25] + 'T02:30:00' };
    // 1) 跨页夜班延续（主格在上一页、本页仅有 .rres-continuation）：关闭返焦 .rres-continuation，不跳回行首 resource-entry。
    currentCells = []; currentContinuations = [nightContinuationBtn]; focusEvents.length = 0; queriedSelectors.length = 0;
    nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }, nightCellObj, 'continuation'); await render();
    assert.equal(props.query.heatmap_focus.trigger, 'continuation');
    nodes(tree).find(node => node.type === localResources.SelectedWindow).props.onClose(); await render();
    assert.equal(focusEvents[0][0], 'continuation', '跨页夜班延续关闭明细精确返焦 .rres-continuation');
    assert.equal(focusEvents[0][1].preventScroll, true);
    assert.deepEqual(queriedSelectors, ['.rres-continuation:not(:disabled)'], 'OD 10：命中班段延续时短路，不扫描主格与行首入口');
    // 2) 同页主格与 .rres-continuation 并存：从延续打开则返焦延续，从主格打开则返焦主格。
    currentCells = [nightMainCell]; currentContinuations = [nightContinuationBtn]; focusEvents.length = 0;
    nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }, nightCellObj, 'continuation'); await render();
    nodes(tree).find(node => node.type === localResources.SelectedWindow).props.onClose(); await render();
    assert.equal(focusEvents[0][0], 'continuation', '同页主格并存时从班段延续打开仍精确返焦 .rres-continuation');
    focusEvents.length = 0;
    nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }, nightCellObj, 'cell'); await render();
    nodes(tree).find(node => node.type === localResources.SelectedWindow).props.onClose(); await render();
    assert.equal(focusEvents[0][0], 'night-cell', '同页主格并存时从主格打开精确返焦主格 .rres-day-cell');
    // 3) 从延续打开但翻页后延续按钮已退出当前页、主格仍在当前页时，依次回退到主格。
    currentCells = [nightMainCell]; currentContinuations = []; focusEvents.length = 0;
    nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }, nightCellObj, 'continuation'); await render();
    nodes(tree).find(node => node.type === localResources.SelectedWindow).props.onClose(); await render();
    assert.equal(focusEvents[0][0], 'night-cell', '班段延续不在当前页时依次回退到同 bucket 主格');
    // 4) W4 R13 MINOR 5 ①：点击班段延续打开明细 → 仅聚焦主格触发 onCursor → 关闭明细，焦点回到原班段延续按钮。
    currentCells = [nightMainCell]; currentContinuations = [nightContinuationBtn]; focusEvents.length = 0;
    nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }, nightCellObj, 'continuation'); await render();
    nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onCursor(localHeatmap.cursor({ resource_ref: machines[20] }, nightCellObj, 'cell')); await render();
    assert.equal(props.query.heatmap_focus.trigger, 'cell', '键盘/焦点游标已移到主格');
    nodes(tree).find(node => node.type === localResources.SelectedWindow).props.onClose(); await render();
    assert.equal(focusEvents[0][0], 'continuation', 'MINOR 5：打开后仅移动游标到主格，关闭明细仍精确返焦原班段延续按钮');
    // 5) W4 R13 MINOR 5 ②：点击班段延续打开明细 → 点击「查看整个范围」(wholeDays) → 关闭明细，焦点仍回到原班段延续按钮。
    currentCells = [nightMainCell]; currentContinuations = [nightContinuationBtn]; focusEvents.length = 0;
    nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }, nightCellObj, 'continuation'); await render();
    nodes(tree).find(node => node.type === localResources.SelectedWindow).props.onWhole(); await render();
    assert.equal(props.query.heatmap_focus.bucket_key, undefined, '查看整个范围后 heatmap_focus 清除单格标记');
    nodes(tree).find(node => node.type === localResources.SelectedWindow).props.onClose(); await render();
    assert.equal(focusEvents[0][0], 'continuation', 'MINOR 5：查看整个范围后关闭明细仍精确返焦原班段延续按钮');
    currentCells = [selectedCell]; currentContinuations = []; focusEvents.length = 0;
  }
  nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }, { date: dates[24], bucket_key: dates[24], start: dates[24] + 'T00:00:00', end: dates[24] + 'T23:59:59' }); await render();
  nodes(tree).find(node => node.type === localResources.SelectedWindow).props.onWhole(); await render();
  const expandedRange = nodes(tree).find(node => node.type === localResources.SelectedWindow);
  assert.equal(expandedRange.props.whole, true); assert.equal(expandedRange.props.result.data.resource.ref, machines[20]);
  assert.equal(daily.at(-1).bucket_start, undefined); assert.equal(daily.at(-1).grain, 'day', '时段→整个范围仍在同一邻近详情，清除精确bucket并保留资源');
  expandedRange.props.onClose(); await render();
  nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }); await render();
  const wholePanel = nodes(tree).find(node => node.type === localResources.SelectedWindow);
  assert.equal(wholePanel.props.whole, true, '资源名复用精确时段的同一详情组件');
  const liveAnswerDays = answerDays;
  let failTransientOnce = true;
  answerDays = call => {
    const q = sent(call); daily.push(q);
    if (failTransientOnce && q.page === 2) { failTransientOnce = false; return json(failure('storage_failure', '逐日读取暂时失败，请重试。'), 500); }
    return payload(q, 'resource-days');
  };
  wholePanel.props.onQuery({ page: 2 }, true); await render();
  assert.equal(daily.at(-1).page, 2); assert.equal(daily.at(-1).snapshot_ref, token);
  assert(nodes(tree).some(node => node.type === 'error-box' && node.props.error && node.props.error.code === 'storage_failure'), '逐日明细第 2 页临时错误显示 500 storage_failure');
  const beforeTransientRetry = daily.length;
  nodes(tree).find(node => node.type === 'button' && text(node) === '重试逐日读取').props.onClick(); await render();
  assert.equal(daily.length, beforeTransientRetry + 1, '临时错误点击重试逐日读取只发 1 次新请求');
  assert.equal(daily.at(-1).page, 2, '非过期错误重试保留当前第 2 页');
  assert.equal(daily.at(-1).snapshot_ref, token, '非过期错误重试保留有效 snapshot_ref');
  const page2WholePanel = nodes(tree).find(node => node.type === localResources.SelectedWindow);
  assert(page2WholePanel && page2WholePanel.props.result.data.page.number === 2, '原页原票重试成功后停留在第 2 页');
  page2WholePanel.props.onQuery({ page: 1 }); await render();
  const page1WholePanel = nodes(tree).find(node => node.type === localResources.SelectedWindow);
  assert(page1WholePanel && page1WholePanel.props.result.data.page.number === 1);
  answerDays = call => {
    const q = sent(call); daily.push(q);
    return q.snapshot_ref === token ? json(failure('snapshot_stale', '比较资料已更新，请刷新后重试。'), 409) : payload(q, 'resource-days');
  };
  page1WholePanel.props.onQuery({ page: 2 }, true); await render();
  assert.equal(daily.at(-1).page, 2); assert.equal(daily.at(-1).snapshot_ref, token);
  assert(nodes(tree).some(node => node.type === 'error-box' && node.props.error && node.props.error.code === 'snapshot_stale'), '逐日明细第 2 页旧票过期显示 409 snapshot_stale');
  const beforeRetryDays = daily.length;
  nodes(tree).find(node => node.type === 'button' && text(node) === '重试逐日读取').props.onClick(); await render();
  answerDays = liveAnswerDays;
  assert.equal(daily.length, beforeRetryDays + 1, '点击重试逐日读取只发 1 次新请求');
  assert.equal(daily.at(-1).snapshot_ref, undefined, '重试逐日读取清除已失效的旧 snapshot_ref');
  assert.equal(daily.at(-1).page, 1, '重试逐日读取回到第 1 页重新请求成功');
  // MINOR-12：500 失败清理令牌，再点同一格后点击被动重试绝不遗留旧聚焦令牌。
  {
    const failCell = { date: dates[23], bucket_key: dates[23], start: dates[23] + 'T00:00:00', end: dates[23] + 'T23:59:59' };
    let failThisCell = true;
    answerDays = call => {
      const q = sent(call); daily.push(q);
      if (failThisCell && q.bucket_start === failCell.start) { failThisCell = false; return json(failure('storage_failure', '逐日读取失败'), 500); }
      return payload(q, 'resource-days');
    };
    nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }, failCell); await render();
    assert(nodes(tree).some(node => node.type === 'error-box' && node.props.error && node.props.error.code === 'storage_failure'));
    // 失败态下再次点击同一格，然后点「重试逐日读取」：重试成功后 revealToken 必须为 null。
    nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }, failCell); await render();
    nodes(tree).find(node => node.type === 'button' && text(node) === '重试逐日读取').props.onClick(); await render();
    const afterRetryDay = nodes(tree).find(node => node.type === localResources.SelectedWindow);
    assert(afterRetryDay && afterRetryDay.props.revealToken === null, '500 失败再点同一格并重试后不携带旧聚焦令牌');
    answerDays = liveAnswerDays;
    afterRetryDay.props.onClose(); await render();
    nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }); await render();
  }
  const retriedWholePanel = nodes(tree).find(node => node.type === localResources.SelectedWindow);
  assert(retriedWholePanel && retriedWholePanel.props.result.data.page.number === 1);
  currentCells = []; focusEvents.length = 0; retriedWholePanel.props.onClose(); await render();
  assert.equal(focusEvents[0][0], 'entry', '原时段已退出 DOM 时关闭明细回到同一资源入口'); assert.equal(props.query.day_resource_ref, undefined);
  // 原时段和同一资源入口都不在当前资源页：回到资源筛选下拉框只在「更多筛选」展开时成立，收起时回到可见的资源面板。
  for (const [open, target] of [[false, 'owner'], [true, 'select']]) {
    nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }); await render();
    currentCells = []; currentEntries = []; filtersOpen = open; focusEvents.length = 0;
    nodes(tree).find(node => node.type === localResources.SelectedWindow).props.onClose(); await render();
    assert.equal(focusEvents[0][0], target, (open ? '更多筛选展开' : '更多筛选收起') + '时关闭逐日明细的焦点去向'); assert.equal(props.query.day_resource_ref, undefined);
  }
  currentEntries = [resourceEntry]; filtersOpen = false;
  // 资源读取在途关闭逐日详情：热力图时段格、资源入口与资源筛选下拉框均已禁用，焦点必须落回可聚焦的 owner 容器，绝不落到已禁用按钮。
  nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }, { date: dates[24], bucket_key: dates[24], start: dates[24] + 'T00:00:00', end: dates[24] + 'T23:59:59' }); await render();
  answerResources = call => { const q = sent(call); calls.push(q); return new Promise(resolve => { releaseResources = () => resolve(payload(q)); }); };
  pressure('high_pressure'); await render();
  assertInteractiveDisabled(true, '资源读取在途关闭逐日详情前');
  assert.equal(nodes(tree).find(node => node.props['aria-label'] === '资源影响筛选资源').props.disabled, true, '资源读取在途资源下拉框禁用');
  assert.equal(pane.props.tabIndex, -1, 'owner 容器可程序聚焦');
  currentCells = [selectedCell]; selectedCell.disabled = true; resourceEntry.disabled = true; resourceSelect.disabled = true; focusEvents.length = 0;
  nodes(tree).find(node => node.type === localResources.SelectedWindow).props.onClose(); await render();
  assert.equal(focusEvents[0][0], 'owner', '资源读取在途关闭逐日详情时焦点恢复到 owner 容器');
  assert.equal(focusEvents[0][1].preventScroll, true);
  assert(!focusEvents.some(([target]) => ['cell', 'entry', 'select'].includes(target)), '绝不把焦点落到已禁用的热力图格、资源入口或下拉框上');
  assert.equal(props.query.day_resource_ref, undefined, '资源读取在途关闭逐日详情后明细清除');
  selectedCell.disabled = false; resourceEntry.disabled = false; resourceSelect.disabled = false;
  releaseResources(); await render(); answerResources = liveResources; pressure('all'); await render();
  props.query = { ...props.query, resource_ref: machines[0] }; await render();
  nodes(tree).find(node => node.type === 'button' && text(node) === '人员').props.onClick(); await render();
  assert.equal(calls.at(-1).resource_kind, 'operator'); assert.equal(calls.at(-1).resource_ref, undefined); assert.equal(props.query.day_resource_ref, undefined);
  assert.equal(calls.at(-1).snapshot_ref, undefined, '资源类别和筛选变化刷新业务快照');
  nodes(tree).find(node => node.props['aria-label'] === '资源影响排序').props.onChange({ target: { value: 'label' } }); await render(); assert.equal(calls.at(-1).page, 1);
  answerResources = call => { const q = sent(call); calls.push(q); return new Promise(resolve => { releaseResources = () => resolve(payload(q)); }); };
  nodes(tree).find(node => node.type === 'button' && text(node) === '小时').props.onClick(); await render(); assert.equal(calls.at(-1).grain, 'hour');
  assert.equal(leaf().map.props.data.heatmap.grain, 'day', '换粒度在途继续展示旧日粒度热力图');
  assertInteractiveDisabled(true, '换粒度 day->hour 读取在途');
  releaseResources(); await render(); answerResources = liveResources;
  assert.equal(leaf().map.props.data.heatmap.grain, 'hour', '换粒度读回后切换到小时热力图');
  assertInteractiveDisabled(false, '换粒度 hour 读回后');
  const hourMap = nodes(tree).find(node => node.type === localHeatmap.Heatmap);
  hourMap.props.onPage(2); await render(); assert.equal(calls.at(-1).snapshot_ref, undefined, '小时换页改变筛选显示范围，刷新事实快照'); assert.equal(calls.at(-1).page, 1);
  nodes(tree).find(node => node.props['aria-label'] === '资源高负荷关注线').props.onChange({ target: { value: '0.8' } }); await render(); assert.equal(calls.at(-1).pressure_threshold, 0.8);

  props.query = { ...props.query, resource_kind: 'machine', resource_ref: outside, day_resource_ref: outside, heatmap_focus: { resource_ref: outside, date: dates[0] } };
  await render(); assert.equal(calls.at(-1).resource_ref, undefined); assert.equal(props.query.day_resource_ref, undefined, 'view/cohort 收缩不继续读取已退出范围的资源');
  answerResources = call => { calls.push(sent(call)); signals.push(call.signal); return new Promise(() => {}); };
  nodes(tree).find(node => node.props['aria-label'] === '刷新资源影响').props.onClick(); await render();
  nodes(tree).find(node => node.type === 'button' && text(node) === '取消读取').props.onClick(); await render(); assert(signals.at(-1).aborted);

  // The real Pane consumes the combined response inside its existing read owner.
  const seeded = runtime(), seededResources = getMod(seeded.window, 'RunDecisionResources.jsx'), resourceCalls = [], normalizedQueries = [];
  // The resource workspace answer carries resource_result and resource_query inside data.
  const combined = query => ({ ...overview, data: { ...overview.data, resource_query: API.resourceFilters(query), resource_result: payload(query) } });
  const seedProps = { result: combined({}), query: {}, onQuery: next => { normalizedQueries.push(clone(next)); seedProps.query = next; }, onView() {}, onRange() {}, onDrill() {}, enabled: true };
  answerResources = call => { const q = sent(call); resourceCalls.push(q); return payload(q); }; answerDays = call => payload(sent(call), 'resource-days');
  let seededTree;
  async function seedRender() { for (let index = 0; index < 3; index++) { seededTree = seeded.state.render(() => seededResources.Pane(seedProps)); seeded.state.flush(); await turns(); } }
  await seedRender(); assert.equal(resourceCalls.length, 0, '组合首屏直接消费资源 envelope，不再发单独 resources 请求');
  assert(nodes(seededTree).some(node => node.type === seededResources.Summary));
  assert.equal(seedProps.query.snapshot_ref, undefined, '新签发资源 token 不回写叶查询');
  seedProps.enabled = false; await seedRender(); seedProps.enabled = true; await seedRender();
  assert.equal(resourceCalls.length, 0, '成功首屏隐藏重开复用现有读结果');
  nodes(seededTree).find(node => node.props['aria-label'] === '刷新资源影响').props.onClick(); await seedRender();
  assert.equal(resourceCalls.length, 1, '已消费组合响应后的明确刷新发一次真实资源请求');
  nodes(seededTree).find(node => node.type === 'pager' && node.props.label === '资源影响').props.onPage(2); await seedRender();
  assert.equal(resourceCalls.length, 2); assert.equal(resourceCalls.at(-1).page, 2); assert.equal(resourceCalls.at(-1).snapshot_ref, token);
  nodes(seededTree).find(node => node.props['aria-label'] === '资源高负荷关注线').props.onChange({ target: { value: '0.8' } }); await seedRender();
  assert.equal(resourceCalls.length, 3); assert.equal(resourceCalls.at(-1).pressure_threshold, 0.8); assert.equal(resourceCalls.at(-1).snapshot_ref, undefined);
  seedProps.result = combined(seedProps.query); await seedRender();
  assert.equal(resourceCalls.length, 3, '同 token 的新父响应按原对象身份消费一次');
  seedProps.enabled = false; seedProps.result = combined(seedProps.query); await seedRender();
  assert.equal(resourceCalls.length, 3, '隐藏的新组合响应等待显示');
  seedProps.enabled = true; await seedRender(); assert.equal(resourceCalls.length, 3, '显示后消费新父响应无需额外请求');
  seedProps.query = { resource_ref: outside, page: 2, snapshot_ref: token };
  seedProps.result = combined({ page: 1 }); const beforeNormalization = normalizedQueries.length; await seedRender();
  assert.equal(normalizedQueries.length, beforeNormalization + 1); assert.equal(resourceCalls.length, 3, '有效叶筛选回写稳定 canonical query，不触发第三次读取');
  assert.equal(seedProps.query.resource_ref, undefined); assert.equal(seedProps.query.snapshot_ref, undefined);
  const rejection = { ok: false, committed: false, status: 409, error: { code: 'snapshot_stale', message: '资源保存身份已变化。', fields: [], retryable: false, request_ref: '1'.repeat(32) } };
  const rejected = combined(seedProps.query); seedProps.result = { ...rejected, data: { ...rejected.data, resource_result: rejection } }; await seedRender();
  const error = nodes(seededTree).find(node => node.type === 'error-box' && node.props.error).props.error;
  assert.equal(error.code, rejection.error.code); assert.equal(error.status, 409); assert.equal(resourceCalls.length, 3);
  seedProps.enabled = false; await seedRender(); seedProps.enabled = true; await seedRender();
  assert.equal(resourceCalls.length, 4, '组合中的明确资源失败由原 hook 在重开时重试真实 resources 一次');
  console.log(JSON.stringify({ u5_resource_workspace_reads: { first_combined_resource_http: 0, same_result_reopen: 0, refresh: 1, page: 1, threshold: 1,
    new_parent_same_token_extra_http: 0, hidden_new_parent_extra_http: 0, normalized_query_extra_http: 0, explicit_failure_reopen: 1, new_token_query_updates: 0 } }));
}
async function transportContracts() {
  const calls = network.calls, responses = [], exportName = '排产方案对比.xlsx';
  routes[DECISION + 'resources'] = () => responses.shift(); routes[DECISION + 'export'] = () => responses.shift();
  const q = { ...common, page: 2, heatmap_page: 2, heatmap_size: 7, snapshot_ref: token };
  responses.push(payload(q)); await API.resources(run, API.resourceScope(run, q, 'resources'));
  assert.equal(calls.at(-1).url.searchParams.get('heatmap_page'), '2'); assert.equal(calls.at(-1).url.searchParams.get('snapshot_ref'), token);
  // Backend export (core/services/workbench/run/decision_export.py): attachment with its own filename, XLSX magic bytes and three business headers.
  const download = () => file(Uint8Array.from([0x50, 0x4b, 0x03, 0x04, 0x00]), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    { 'Content-Disposition': "attachment; filename*=UTF-8''" + encodeURIComponent(exportName), 'X-Workbench-Run-Ref': run, 'X-Workbench-Snapshot-Ref': token, 'X-Workbench-Row-Count': '23' });
  for (const section of ['resources', 'resource-days']) {
    const exportedQuery = { ...q, resource_ref: machines[0], filter_section: section }; responses.push(download()); const exported = await API.decisionExport(run, exportedQuery, token, 'xlsx', undefined, 'all');
    assert.equal(exported.filename, exportName); assert.equal(exported.row_count, 23);
    const params = calls.at(-1).url.searchParams; assert.equal(params.get('filter_section'), section); assert.equal(params.get('resource_ref'), machines[0]); assert.equal(params.get('resource_view'), 'selected_batches');
    for (const key of ['page', 'size', 'heatmap_page', 'heatmap_size']) assert.equal(params.has(key), false, '导出所有页删除显示分页:' + key);
  }
  const hourExport = { ...common, grain: 'hour', display_start: '2026-12-01T08:00:00.125000', display_end: '2026-12-01T15:00:00.125000', pressure_threshold: 0.8, pressure_filter: 'high_pressure', heatmap_page: 2, heatmap_size: 7 };
  responses.push(download()); await API.decisionExport(run, hourExport, token, 'xlsx', undefined, 'resources');
  assert.equal(calls.at(-1).url.searchParams.get('display_start'), hourExport.display_start, '小时筛选导出保服务给出的真实当前显示窗与精度');
  assert.equal(calls.at(-1).url.searchParams.get('display_end'), hourExport.display_end); assert.equal(calls.at(-1).url.searchParams.get('pressure_threshold'), '0.8');
  const bucketExport = { ...common, resource_ref: machines[0], grain: 'shift', bucket_start: '2026-12-01T18:30:00.125000', bucket_end: '2026-12-02T02:30:00.125000' };
  responses.push(download()); await API.decisionExport(run, bucketExport, token, 'xlsx', undefined, 'resource-days');
  assert.equal(calls.at(-1).url.searchParams.get('bucket_start'), bucketExport.bucket_start, '精确班次导出绑定选择时段');
  assert.equal(calls.at(-1).url.searchParams.get('bucket_end'), bucketExport.bucket_end);
}
async function main() { await identityContracts(); await presentationContracts(); await paneContracts(); await transportContracts(); console.log('decision resource contract: common cohort/calendar identity, correct-side drill, zero/unknown ratio, heatmap keyboard and day focus, kind/view reset, snapshot paging/export and cancellation passed'); }
main().catch(error => { console.error(error); process.exitCode = 1; });
