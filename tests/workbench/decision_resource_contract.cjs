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
  return { React: { createElement: h, Fragment: 'fragment', useContext: context => context._currentValue, useLayoutEffect() {}, useRef(initial) { const i = cursor++; if (!slots[i]) slots[i] = { current: initial }; return slots[i]; },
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
function metricWindow(extra = {}) { return { state: 'complete', calendar_state: 'complete', actual_work_state: 'not_recorded', work_available: true, source: 'archived_resource_calendar', metric_version: 'decision-resource-v5', issues: [], reservation_overlaps: [], reservations: [], contribution_operation_count: 2, known_contribution_operation_count: 2,
  available_hours: 8, occupied_hours: 4, summed_load_hours: 6, outside_calendar_hours: 1, overlap_hours: 2,
  span_occupied_hours: 5, span_summed_hours: 7, span_overlap_hours: 2, overlap_span_hours: 2,
  utilization_ratio: 0.5, demand_ratio: 0.75, peak_utilization: 0.9, high_pressure: true, off_shift_actual_work: false, zero_capacity_reservation: false, conflict: true, demand_overload: false, daily_peak_utilization: 0.9, high_pressure_period_count: 1, high_pressure_periods: [],
  unknown_days: 0, zero_capacity_days: 0, task_count: 2, operation_count: 2, known_available_hours: 8, known_occupied_hours: 4, known_summed_load_hours: 6,
  known_utilization_ratio: 0.5, numerator_hours: 4, denominator_hours: 8, ...extra }; }
function summary(extra = {}) { return { ...metricWindow(), resource_count: 23, used_resource_count: 20, known_capacity_count: 23, unknown_capacity_count: 0,
  high_pressure_count: 3, known_high_pressure_count: 3, off_shift_actual_work_count: 0, zero_capacity_reservation_count: 0, conflict_resource_count: 2, unknown_day_resource_count: 0,
  balance_cv: 0.5, known_balance_cv: 0.5, balance_state: 'complete', balance_reason: null, ...extra }; }
const deltas = { available_hours: 0, occupied_hours: 1, summed_load_hours: 2, outside_calendar_hours: 1, overlap_hours: 1, utilization_ratio: 0.125, peak_utilization: 0.25, demand_ratio: 0.25, balance_cv: 0.1 };
// 三项比例另带后端 resource_ratio_deltas 的四态差值（资源行、逐日、热力图格与汇总的 metric_deltas）；汇总再带占用分布差异的 metric_delta。
const ratioFields = ['utilization_ratio', 'demand_ratio', 'peak_utilization'];
const ratioDelta = (value, reference, selected) => ({ value, state: 'comparable', direction: 'neutral', reference_value: reference, selected_value: selected, reason: null });
const ratioDeltas = { utilization_ratio: ratioDelta(0.125, 0.375, 0.5), demand_ratio: ratioDelta(0.25, 0.5, 0.75), peak_utilization: ratioDelta(0.25, 0.65, 0.9) };
const metricDeltas = { ...ratioDeltas, balance_cv: { value: 0.1, state: 'comparable', direction: 'worse', reference_value: 0.4, selected_value: 0.5, reference_state: 'complete', selected_state: 'complete' } };
// 另两态：两侧确认没有可排容量时不适用，缺一侧比例（参考侧缺安排或班表未知）时缺值。
const zeroCapacityReason = { code: 'zero_available_capacity', message: '共同资源窗口内没有正容量，占用率不适用。' };
const idleRatios = () => Object.fromEntries(ratioFields.map(field => [field, { value: null, state: 'not_applicable', direction: 'neutral', reference_value: null, selected_value: null, reason: zeroCapacityReason }]));
const missingRatios = selected => Object.fromEntries(ratioFields.map(field => [field, { value: null, state: 'unavailable', direction: 'neutral', reference_value: null, selected_value: selected[field], reason: null }]));
// 与 core/services/workbench/facts/decision_metrics.py 下发的资源统计定义同形：页面读取的五项资源计数按设备、人员各一条，计数单位随资源种类。
const resourceCounts = [['high_pressure_count', '高负荷资源', 'lower', true], ['off_shift_actual_work_count', '非工作时段实绩', 'neutral', false], ['zero_capacity_reservation_count', '零容量时段预约', 'lower', false], ['conflict_resource_count', '班表内安排冲突', 'lower', false], ['unknown_day_resource_count', '班表未知资源', 'lower', false], ['used_resource_count', '范围内使用资源', 'neutral', false]];
const resourceDefinitions = [['machine', '设备', '台'], ['operator', '人员', '人']].flatMap(([kind, prefix, unit]) => resourceCounts.map(([key, label, improvement, common]) => ({
  key: kind + '_' + key, label: key === 'high_pressure_count' ? '高负荷' + prefix : prefix + label, group: 'resources', unit, precision: 0, improvement,
  scope: 'fixed_resource_window', source: 'archived_resource_calendar', common, metric_version: 'decision-resource-v5' })));
const coverage = { formal_state: 'available', formal_operation_count: 2, covered_formal_operation_count: 2, missing_formal_operation_count: 0, formal_coverage_complete: true, unplanned_operation_count: 0, deferred_operation_count: 0, missing_formal_arrangements: [] };
function drill(q, resource, side = 'selected') { const formal = side === 'reference' && q.comparison_mode === 'admission_official'; return { run_ref: run, candidate_ref: side === 'reference' && !formal ? baseline : chosen,
  comparison_mode: q.comparison_mode || 'candidates', resource_view: q.resource_view || 'selected_batches', resource_kind: q.resource_kind || 'machine', resource_ref: resource, range_start: start, range_end: end,
  ...(formal ? { reference_view: true, plan_ref: official } : {}) }; }
// 与 resource_projection.details 同形：reservations 是时段内全部保存安排段（is_actual 标明已保存的现场报工实绩段），tasks 是其中班内有占用（或班表不完整）的同一批段对象。
function day(q, resource, date) { const arranged = side => { const tasks = [{ row_ref: ref(500), operation_ref: ref(501), batch_ref: ref(502), batch_label: 'B-1', process_label: '车削', start: date + 'T08:00:00', end: date + 'T12:00:00', occupied_hours: 4, known_occupied_hours: 4, span_hours: 4, retention_reason: 'none', is_actual: false, drill: drill(q, resource, side) }];
    return metricWindow({ tasks, reservations: [...tasks], conflicts: [] }); };
  return { date, grain: q.grain, placeholder: null, key: date, bucket_key: date, group_key: date, start: date + 'T00:00:00', end: date === dates.at(-1) ? '2027-01-01T00:00:00' : '2026-12-' + String(Number(date.slice(-2)) + 1).padStart(2, '0') + 'T00:00:00', before: arranged('reference'), after: arranged('selected'), deltas: clone(deltas), metric_deltas: clone(ratioDeltas), drill: { selected: drill(q, resource), reference: drill(q, resource, 'reference') } }; }
function payload(q = {}, section = 'resources') {
  q = { ...common, ...q }; if (q.comparison_mode === 'admission_official') delete q.reference_candidate_ref; q = API.resourceScope(run, q, section); const s = scope(q), refs = s.resource_refs[q.resource_kind].filter(value => !q.resource_ref || value === q.resource_ref);
  const envelope = { ok: true, schema_version: 1, warnings: [], meta: { request_ref: '1'.repeat(32), source: 'production', time_basis: 'factory_local', snapshot_ref: token, as_of: end } };
  const base = { run_ref: run, scope: s, candidate: { candidate_ref: chosen, label: '所选候选' }, baseline: q.comparison_mode === 'admission_official' ? { kind: 'admission_official', baseline_ref: official, label: '受理时正式计划 v1', state: 'available' } : { kind: 'candidate', candidate_ref: baseline, label: '候选基准', state: 'available' },
    filters: { section, resource_kind: q.resource_kind, resource_ref: q.resource_ref || null, grain: q.grain, pressure_threshold: q.pressure_threshold, display_start: q.display_start || null, display_end: q.display_end || null, bucket_start: q.bucket_start || null, bucket_end: q.bucket_end || null }, coverage: { before: clone(coverage), after: clone(coverage) }, metric_version: 'decision-resource-v5', resource_business_codes: {} };
  if (section === 'resource-days') {
    const values = q.bucket_start ? [{ ...day(q, q.resource_ref, q.bucket_start.slice(0, 10)), start: q.bucket_start, end: q.bucket_end }] : dates.slice((q.page - 1) * q.size, q.page * q.size).map(date => day(q, q.resource_ref, date));
    const totalDays = q.bucket_start ? 1 : dates.length;
    return { ...envelope, data: { ...base, resource: { ref: q.resource_ref, label: '资源1', kind: q.resource_kind }, items: values, display_scope: { start: values[0].start, end: values.at(-1).end }, page: { number: q.page, size: q.size, total: totalDays, pages: Math.max(1, Math.ceil(totalDays / q.size)), has_more: q.bucket_start ? false : q.page * q.size < dates.length }, summary: { before: metricWindow(), after: metricWindow(), deltas: clone(deltas), metric_deltas: clone(ratioDeltas) } } };
  }
  const rows = refs.map(resource => ({ resource_ref: resource, resource_kind: q.resource_kind, label: '资源' + resource.slice(-3), before: metricWindow(), after: metricWindow(), filter_summary: { high_pressure_period_count: 1, demand_overload_period_count: 0, conflict_period_count: 0, period_peak_utilization: 0.9, daily_peak_utilization: 0.9, high_pressure_periods: [] }, deltas: clone(deltas), metric_deltas: clone(ratioDeltas), drill: { selected: drill(q, resource), reference: drill(q, resource, 'reference') } }));
  const items = rows.slice((q.page - 1) * q.size, q.page * q.size), visibleDates = dates.slice((q.heatmap_page - 1) * q.heatmap_size, q.heatmap_page * q.heatmap_size), buckets = visibleDates.map(date => { const cell = day(q, refs[0], date); return { key: date, date, label: date, start: cell.start, end: cell.end }; }), display = { start: buckets[0].start, end: buckets.at(-1).end };
  return { ...envelope, data: { ...base, filters: { ...base.filters, ...(q.grain === 'hour' ? { display_start: display.start, display_end: display.end } : {}), pressure_filter: q.pressure_filter, sort: q.sort, order: q.order }, items,
    filter_options: { resources: [...s.resource_refs.machine.map(ref => ({ ref, label: '设备', kind: 'machine' })), ...s.resource_refs.operator.map(ref => ({ ref, label: '人员', kind: 'operator' }))] }, page: { number: q.page, size: q.size, total: refs.length, pages: Math.max(1, Math.ceil(refs.length / q.size)), has_more: q.page * q.size < refs.length },
    summary: { before: summary({ balance_cv: 0.4, known_balance_cv: 0.4 }), after: summary(), deltas: clone(deltas), metric_deltas: clone(metricDeltas) }, rankings: { top_pressure: rows.slice(0, 10), top_increase: rows.slice(0, 10), limit: 10, total: rows.length },
    pressure_scope: { basis: q.grain === 'hour' ? 'displayed_hours' : 'full_resource_window', grain: q.grain, threshold: q.pressure_threshold, ...(q.grain === 'hour' ? display : { start, end }) }, heatmap: { grain: q.grain, window_scope: { basis: 'full_resource_window', start, end }, focus_scope: { basis: q.grain === 'hour' ? 'hour_focus' : 'full_resource_window', start, end }, display_scope: { basis: 'displayed_periods', ...display }, buckets, page: { number: q.heatmap_page, size: q.heatmap_size, total: dates.length, pages: Math.max(1, Math.ceil(dates.length / q.heatmap_size)), has_more: q.heatmap_page * q.heatmap_size < dates.length }, items: items.map(row => ({ resource_ref: row.resource_ref, resource_kind: row.resource_kind, label: row.label, continuations: [], cells: visibleDates.map(date => day(q, row.resource_ref, date)) })) } } };
}
async function readResource(value, query = common, section = 'resources') {
  routes[DECISION + section] = () => value;
  return (await (section === 'resource-days' ? API.resourceDays(run, API.resourceScope(run, query, 'resource-days')) : API.resources(run, API.resourceScope(run, query, 'resources')))).data;
}
// 经公开的资源面板读取一份资源结果（组合首屏携带的 resource_result），交出展开后的“数据来源”统计区：汇总、资源表、计算说明与排行。
async function paneStatistics(data) {
  const { state, window: local } = runtime(), Resources = getMod(local, 'RunDecisionResources.jsx');
  const overview = { data: { run: { run_ref: run }, scope: scope(common), metric_definitions: resourceDefinitions, resource_query: API.resourceFilters({}), resource_result: { ...payload(), data } }, meta: { snapshot_ref: token } };
  const props = { result: overview, query: {}, onQuery() {}, onView() {}, onRange() {}, onDrill() {}, enabled: true };
  let tree; for (let i = 0; i < 3; i++) { tree = state.render(() => Resources.Pane(props)); state.flush(); await turns(); }
  return expand(nodes(tree).find(node => node.props.className === 'rres-statistics'));
}
async function identityContracts() {
  const value = payload(); assert.deepEqual(await readResource(value, common), value.data);
  assert.equal(value.data.items[0].after.metric_version, 'decision-resource-v5', '时段资源明细采用同一v5资源投影');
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
  const zero = metricWindow({ state: 'complete', available_hours: 0, utilization_ratio: null, demand_ratio: null, peak_utilization: null, off_shift_actual_work: false, zero_capacity_reservation: false, high_pressure: false, conflict: false }), unknown = metricWindow({ state: 'unavailable', available_hours: null, utilization_ratio: null, demand_ratio: null, peak_utilization: null });
  for (const field of ratioFields) { assert(RM.metricText(zero, field).includes('不适用')); assert.equal(RM.metricText(unknown, field), '未知'); }
  assert.equal(RM.metricText(metricWindow({ state: 'partial', available_hours: 0, utilization_ratio: null }), 'utilization_ratio'), '未知', '缺安排一侧的 0 容量比例仍是未知，不冒充不适用');
  assert.equal(RM.metricText({ ...summary(), balance_cv: null, balance_state: 'not_applicable', balance_reason: { message: '全部资源无安排。' } }, 'balance_cv'), '不适用');
  // 计算说明经公开的资源面板读取：空闲工作日两侧都没有资源占用时，占用分布差异的差值读四态差值，写“本范围不适用”，不写“差值未知”。
  const calculationRow = statistics => nodes(nodes(statistics).find(node => node.type === 'details' && node.props.className === 'rres-basis')).filter(node => node.type === 'tr')[2];
  const lastSmall = node => text(nodes(node).filter(child => child.type === 'small').at(-1));
  assert.equal(lastSmall(calculationRow(await paneStatistics(payload().data)).children[3]), '增加 0.1', '两侧都有占用分布差异时写真实差值');
  const idleReason = { code: 'no_occupied_resources', message: '共同窗口内没有资源占用，均衡度不适用。' }, idle = payload().data;
  for (const side of ['before', 'after']) Object.assign(idle.summary[side], { balance_cv: null, known_balance_cv: null, balance_state: 'not_applicable', balance_reason: idleReason });
  idle.summary.deltas.balance_cv = null;
  idle.summary.metric_deltas.balance_cv = { value: null, state: 'not_applicable', direction: 'neutral', reference_value: null, selected_value: null, reason: idleReason, reference_state: 'not_applicable', selected_state: 'not_applicable' };
  const idleBalance = calculationRow(await paneStatistics(idle)).children[3];
  assert.equal(text(idleBalance).replace(/\s+/g, ' ').trim(), '不适用 ' + idleReason.message + ' 本范围不适用', '空闲日占用分布差异的差值写本范围不适用');
  // 三项比例读后端带状态的差值：两侧确认休息零容量写“本范围不适用”；参考侧缺安排（班表同为 0 容量）或班表未知写“差值待确认”。
  // 汇总、计算说明、资源表、逐日表与热力图差值格（文案、值状态、图例）及行末合计列同读一份差值。
  const rest = () => metricWindow({ available_hours: 0, occupied_hours: 0, summed_load_hours: 0, outside_calendar_hours: 0, overlap_hours: 0, utilization_ratio: null, demand_ratio: null, peak_utilization: null,
    known_available_hours: 0, known_occupied_hours: 0, known_summed_load_hours: 0, known_utilization_ratio: null, numerator_hours: 0, denominator_hours: 0,
    high_pressure: false, off_shift_actual_work: false, zero_capacity_reservation: false, conflict: false, daily_peak_utilization: null, high_pressure_period_count: 0 });
  const unrecorded = () => metricWindow({ state: 'partial', work_available: false, available_hours: 0, occupied_hours: null, summed_load_hours: null, outside_calendar_hours: null, overlap_hours: null, utilization_ratio: null, demand_ratio: null, peak_utilization: null,
    known_available_hours: 0, known_occupied_hours: null, known_summed_load_hours: null, known_utilization_ratio: null, numerator_hours: null, denominator_hours: 0,
    high_pressure: null, off_shift_actual_work: null, zero_capacity_reservation: null, conflict: null, demand_overload: null, daily_peak_utilization: null, high_pressure_period_count: null, task_count: null, operation_count: null });
  const uncalendared = () => metricWindow({ state: 'partial', calendar_state: 'unavailable', available_hours: null, occupied_hours: null, summed_load_hours: null, outside_calendar_hours: null, overlap_hours: null,
    utilization_ratio: null, demand_ratio: null, peak_utilization: null, known_available_hours: null, known_occupied_hours: null, known_summed_load_hours: null, known_utilization_ratio: null,
    numerator_hours: null, denominator_hours: null, high_pressure: null, off_shift_actual_work: null, zero_capacity_reservation: null, conflict: null, demand_overload: null, daily_peak_utilization: null, high_pressure_period_count: null, unknown_days: 1 });
  for (const [label, before, after, ratioState, baselineState, cellText, valueState, expected] of [
    ['两侧确认休息', rest, rest, idleRatios, 'available', WorkbenchTerms.delta_states.not_applicable, 'not_applicable', WorkbenchTerms.delta_states.not_applicable],
    ['参考侧缺安排', unrecorded, rest, missingRatios, 'absent', '待确认', 'unknown', '差值待确认'],
    ['班表未知', uncalendared, uncalendared, missingRatios, 'available', '待确认', 'unknown', '差值待确认'],
  ]) {
    const resources = payload().data, days = payload({ resource_ref: machines[0] }, 'resource-days');
    resources.baseline.state = days.data.baseline.state = baselineState;
    for (const row of [resources.summary, ...resources.items, ...resources.heatmap.items.flatMap(item => item.cells), days.data.summary, ...days.data.items]) {
      Object.assign(row.before, before()); Object.assign(row.after, after());
      for (const field of ratioFields) row.deltas[field] = null;
      Object.assign(row.metric_deltas, ratioState(row.after));
    }
    const statistics = await paneStatistics(resources);
    const summaryRow = nodes(nodes(statistics).find(node => node.props.className === 'wb-table rres-summary-table')).filter(node => node.type === 'tr')[2];
    assert.equal(lastSmall(summaryRow.children[3]), expected, label + '：汇总占用比例差值');
    assert.equal(lastSmall(calculationRow(statistics).children[2]), expected, label + '：计算说明需求比例差值');
    const resourceRow = nodes(nodes(statistics).find(node => node.props.className === 'wb-table rres-resource-table')).find(node => node.type === 'tr' && node.props['data-decision-resource']);
    const dayRow = nodes(expand(h(R.Days, { result: days, query: common, definitions: resourceDefinitions, onQuery() {}, onClose() {}, onDrill() {} }))).find(node => node.type === 'tr' && node.props['data-resource-date']);
    for (const row of [resourceRow, dayRow]) {
      assert.equal(lastSmall(row.children[3]), expected, label + '：占用比例差值');
      assert.equal(lastSmall(nodes(row.children[4]).filter(node => node.type === 'div')[1]), expected, label + '：需求比例差值');
    }
    assert.equal(lastSmall(resourceRow.children[5]), expected, label + '：单日最高占用比例差值');
    const mapState = hooks(), { window: mapWindow } = runtime(mapState), mapHeatmap = getMod(mapWindow, 'RunDecisionResourceHeatmap.jsx');
    const mapTree = mapState.render(() => mapHeatmap.Heatmap({ data: resources, definitions: resourceDefinitions, mode: 'delta', onCursor() {}, onFocus() {} }));
    const mapCells = nodes(mapTree).filter(node => node.props.className === 'rres-day-cell');
    assert(mapCells.length > 0 && mapCells.every(cell => text(cell) === cellText && cell.props['data-value-state'] === valueState && cell.props['data-change'] === undefined), label + '：热力图差值格');
    assert.equal(text(nodes(mapTree).find(node => node.props.className === 'rres-heatmap-legend')).includes('待确认'), valueState === 'unknown', label + '：图例只为缺值点亮待确认');
    const totals = nodes(mapTree).filter(node => node.props.className === 'rres-resource-total wb-col-actions');
    assert(totals.length > 0 && totals.every(cell => text(nodes(cell).find(node => node.type === 'strong')) === expected), label + '：行末合计差值');
  }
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
  const segmented = payload({ resource_ref: machines[0] }, 'resource-days'), secondTask = { ...segmented.data.items[0].after.tasks[0], row_ref: ref(506), operation_ref: ref(507) };
  segmented.data.items[0].after.tasks.push(secondTask); segmented.data.items[0].after.reservations.push(secondTask);
  const dailyTree = expand(h(R.Days, { result: segmented, query: common, definitions: resourceDefinitions, onQuery() {}, onClose() {}, onDrill() {} }));
  assert(nodes(dailyTree).some(node => node.type === 'summary' && text(node).replace(/\s/g, '').includes('当前方案：2段安排记录')), '同一资源同日的安排按实际安排记录条数展示');
  const data = payload().data; let presentationReads = 0; Object.defineProperty(data.heatmap.items[0].cells[0], 'after', { get() { presentationReads++; return zero; } });
  const selection = [], cursorEvents = [], focus = [], { state, window: local, context: localContext } = runtime(), localHeatmap = getMod(local, 'RunDecisionResourceHeatmap.jsx'), localResources = getMod(local, 'RunDecisionResources.jsx');
  let tree = state.render(() => localHeatmap.Heatmap({ data, focus: { resource_ref: machines[0], date: dates[0], bucket_key: dates[0] }, definitions: resourceDefinitions, mode: 'after', onCursor: value => cursorEvents.push(value), onFocus: (...args) => focus.push(args) }));
  const buttons = nodes(tree).filter(node => node.props['data-heatmap-row'] !== undefined);
  assert.equal(buttons.filter(node => node.props.tabIndex === 0).length, 1, '热图只有当前日格进入 Tab 顺序');
  assert.equal(buttons[0].props['data-value-state'], 'not_applicable'); assert.equal(text(buttons[0]), '休息'); assert.equal(buttons[0].props['data-conflict'], undefined, '跨夜休息不显示加工冲突'); assert.equal(buttons[0].props['data-zero-capacity'], undefined, '跨夜保留跨度不显示零容量工作警报');
  assert(buttons[0].props['aria-label'].includes('2026-12-01') && buttons[0].props['aria-label'].includes('当前方案：可排 0 小时'));
  // 冻结列是否扣减只看本行冻结单元格实际的 computed position：壳层写 data-sticky-release 释放后它们不再是 sticky。
  const keyCell = { sticky: true, getBoundingClientRect: () => ({ width: 180 }) }, totalCell = { sticky: true, getBoundingClientRect: () => ({ width: 120 }) };
  const line = { querySelector: selector => selector === '.wb-col-key' ? keyCell : selector === '.wb-col-actions' ? totalCell : null };
  localContext.getComputedStyle = node => ({ position: node.sticky ? 'sticky' : 'static' });
  let cellBox = { top: 581, left: 500, right: 600 };
  const target = { focus: options => { selection.push(options); buttons[1].props.onFocus(); }, scrollIntoView: () => selection.push('scroll'), getBoundingClientRect: () => cellBox, closest: selector => selector === 'tr' ? line : null }, frame = nodes(tree).find(node => node.props.ref);
  frame.props.ref.current = { scrollTop: 31, scrollLeft: 0, clientTop: 0, clientLeft: 0, getBoundingClientRect: () => ({ top: 581, left: 281, right: 1281 }), querySelector: selector => { if (selector === 'thead th.wb-col-key') return { getBoundingClientRect: () => ({ height: 28, width: 180 }) }; selection.push(selector); return target; } };
  buttons[0].props.onKeyDown({ key: 'ArrowRight', preventDefault() {} });
  assert.equal(cursorEvents.length, 1, 'OD 9：键盘移动焦点仅经目标按钮 onFocus 通知一次 onCursor，不重复触发');
  assert.equal(cursorEvents[0].date, dates[1]); assert.equal(focus.length, 0, '方向键移动焦点不触发单资源读请求');
  assert.equal(frame.props.ref.current.scrollTop, 3, '实际首格被28px固定表头遮挡时，热图滚动使其完整可见');
  const roam = (box, sticky) => { keyCell.sticky = sticky; totalCell.sticky = sticky; cellBox = box; frame.props.ref.current.scrollLeft = 100; buttons[0].props.onKeyDown({ key: 'ArrowRight', preventDefault() {} }); return frame.props.ref.current.scrollLeft; };
  assert.equal(roam({ top: 700, left: 400, right: 480 }, true), 39, '资源列仍贴左时，目标格被它遮住的 61px 横滚补回');
  assert.equal(roam({ top: 700, left: 400, right: 480 }, false), 100, '资源列已被释放（不再 sticky）时不扣它的宽度，横滚不停在留白处');
  assert.equal(roam({ top: 700, left: 1100, right: 1200 }, true), 139, '合计列仍贴右时，目标格被它遮住的 39px 横滚补回');
  assert.equal(roam({ top: 700, left: 1100, right: 1200 }, false), 100, '合计列已被释放时不扣它的宽度');
  assert.equal(selection.find(value => value && value.preventScroll === true).preventScroll, true, '先定位焦点再由热图职责处理滚动');
  buttons[0].props.onClick(); assert.equal(focus[0][0].resource_ref, machines[0]); assert.equal(focus[0][1].date, dates[0]);
  const preparedPresentationReads = presentationReads;
  state.render(() => localHeatmap.Heatmap({ data, focus: { resource_ref: machines[0], bucket_key: dates[1] }, definitions: resourceDefinitions, mode: 'after', onCursor() {}, onFocus() {} }));
  assert.equal(presentationReads, preparedPresentationReads, 'Moving the heatmap cursor reuses bucket presentation facts');
  state.render(() => localHeatmap.Heatmap({ data, mode: 'after', definitions: resourceDefinitions.map(row => row.key === 'machine_high_pressure_count' ? { ...row, label: '新的负荷定义' } : row), onCursor() {}, onFocus() {} }));
  assert(presentationReads > preparedPresentationReads, 'A changed metric definition rebuilds its affected presentation');
  const sideData = payload().data, compared = sideData.heatmap.items[0].cells[0];
  compared.after = metricWindow({ utilization_ratio: 1, occupied_hours: 8, high_pressure: true, off_shift_actual_work: true, zero_capacity_reservation: false, demand_overload: true, conflict: true });
  compared.before = metricWindow({ utilization_ratio: 0.852, occupied_hours: 6.816, high_pressure: false, off_shift_actual_work: null, zero_capacity_reservation: false, demand_overload: false, conflict: false }); compared.deltas.utilization_ratio = 0.148;
  compared.metric_deltas.utilization_ratio = ratioDelta(0.148, 0.852, 1);
  for (const mode of ['after', 'before', 'delta']) {
    const modeTree = state.render(() => localHeatmap.Heatmap({ data: { ...sideData, heatmap: { ...sideData.heatmap } }, definitions: resourceDefinitions, mode, onCursor() {}, onFocus() {} })), cell = nodes(modeTree).find(node => node.props['data-heatmap-row'] === 0 && node.props['data-heatmap-column'] === 0);
    assert.equal(cell.props['aria-label'], cell.props.title, '提示与读屏共享当前侧的数值和告警');
    for (const flag of ['data-pressure', 'data-zero-capacity', 'data-conflict']) assert.equal(cell.props[flag], mode === 'after' ? true : undefined, '颜色标记沿显示侧使用明确为真的告警');
    if (mode === 'before') {
      assert(text(cell).includes('85.2%') && cell.props.title.includes('固定对照：可排 8 小时，班表内占用 6.816 小时'), '固定对照显示自己的占用与容量');
      assert.equal(text(cell), '85.2%', '已知正常日格只突出数值，未知非工作时段实绩留在提示'); assert(cell.props.title.includes('非工作时段实绩待确认'));
      for (const warning of ['高负荷设备', '非工作时段实绩，', '需求超载', '班表内冲突']) assert(!cell.props.title.includes(warning), '固定对照不继承查看方案的告警:' + warning);
    } else if (mode === 'delta') {
      assert(cell.props.title.includes('当前方案：高负荷设备') && cell.props.title.includes('当前方案：需求超载') && cell.props.title.includes('当前方案：班表内冲突'), '差值格保留告警事实所属侧');
      assert(cell.props.title.includes('固定对照：可排 8 小时，班表内占用 6.816 小时'), '差值提示分别标注两侧事实');
      assert(cell.props.title.includes('固定对照：非工作时段实绩待确认') && !text(cell).includes('待确认'), '差值保留所属侧的未知依据，主格只突出明确警报');
    }
  }
  compared.before = metricWindow({ state: 'partial', calendar_state: 'unavailable', available_hours: 0, utilization_ratio: null, high_pressure: null, off_shift_actual_work: null, zero_capacity_reservation: null, demand_overload: null, conflict: null });
  const pendingTree = state.render(() => localHeatmap.Heatmap({ data: sideData, definitions: resourceDefinitions, mode: 'before', onCursor() {}, onFocus() {} })), pendingCell = nodes(pendingTree).find(node => node.props['data-heatmap-row'] === 0 && node.props['data-heatmap-column'] === 0);
  assert.equal(pendingCell.props['data-pressure'], undefined); assert.equal(pendingCell.props['data-zero-capacity'], undefined); assert.equal(pendingCell.props['data-conflict'], undefined);
  assert.equal(text(pendingCell), '待确认'); assert.equal(pendingCell.props['data-value-state'], 'unknown'); assert.equal(compared.before.off_shift_actual_work, null, '零容量的安排状态未知继续与已知休息分开');
  assert(pendingCell.props.title.includes('高负荷设备待确认') && pendingCell.props.title.includes('非工作时段实绩待确认') && pendingCell.props.title.includes('零容量时段预约待确认') && pendingCell.props.title.includes('需求超载待确认') && pendingCell.props.title.includes('班表内冲突待确认'), '零容量与未知标记保留待确认状态');
  // 正常跨周末计划保留（双信号均确定为 false）：日格直接显示「休息」；若任一信号为 null（真正未知），不再伪装为「休息」，诚实显示「待确认」。
  const preservedRest = { ...zero, calendar_state: 'complete', actual_work_state: 'not_recorded', occupied_hours: 0, off_shift_actual_work: false, zero_capacity_reservation: false, outside_calendar_hours: 24, span_occupied_hours: 24, overlap_hours: 0 }, savedRest = clone(preservedRest);
  compared.before = clone(preservedRest); compared.after = clone(preservedRest);
  for (const mode of ['before', 'after']) {
    const restTree = state.render(() => localHeatmap.Heatmap({ data: { ...sideData, heatmap: { ...sideData.heatmap } }, definitions: resourceDefinitions, mode, onCursor() {}, onFocus() {} })), restCell = nodes(restTree).find(node => node.props['data-heatmap-row'] === 0 && node.props['data-heatmap-column'] === 0);
    assert.equal(text(restCell), '休息'); assert.equal(restCell.props['data-value-state'], 'not_applicable'); assert.equal(restCell.props['data-zero-capacity'], undefined); assert.equal(restCell.props['data-conflict'], undefined);
    assert.equal(compared[mode].utilization_ratio, null, '无容量不补成0%'); assert.deepEqual(clone(compared[mode]), savedRest, '两侧原始信号及保留跨度全部保持');
  }
  const unknownZeroCap = { ...preservedRest, zero_capacity_reservation: null };
  compared.after = unknownZeroCap;
  const unknownRestTree = state.render(() => localHeatmap.Heatmap({ data: { ...sideData, heatmap: { ...sideData.heatmap } }, definitions: resourceDefinitions, mode: 'after', onCursor() {}, onFocus() {} }));
  const unknownRestCell = nodes(unknownRestTree).find(node => node.props['data-heatmap-row'] === 0 && node.props['data-heatmap-column'] === 0);
  assert.equal(text(unknownRestCell), '待确认', '零容量预约未知时不再被 !== true 遮羞成休息');
  assert.equal(unknownRestCell.props['data-value-state'], 'unknown');
  compared.before = { ...zero, off_shift_actual_work: true };
  const occupiedZero = localHeatmap.cellPresentation(sideData.heatmap.items[0], compared, 'before', '高负荷设备', 'available', {});
  assert.equal(occupiedZero.text, '非工作时段实绩'); assert.equal(occupiedZero.zeroCapacity, true);
  compared.before = { ...zero, zero_capacity_reservation: true };
  const zeroCapRes = localHeatmap.cellPresentation(sideData.heatmap.items[0], compared, 'before', '高负荷设备', 'available', {});
  assert.equal(zeroCapRes.text, '零容量时段预约'); assert.equal(zeroCapRes.zeroCapacity, true);
  // 正容量格在非工作时段有已保存实绩：差值模式的标记与同一概念的其余叫法一致写“非工作时段实绩”。
  compared.before = { ...zero, off_shift_actual_work: true };
  compared.after = metricWindow({ off_shift_actual_work: true, zero_capacity_reservation: false, conflict: false, high_pressure: false });
  const deltaZero = localHeatmap.cellPresentation(sideData.heatmap.items[0], compared, 'delta', '高负荷设备', 'available', {});
  assert.deepEqual(clone(deltaZero.markers), ['当前非工作时段实绩', '对照非工作时段实绩'], deltaZero.markers.join(' | '));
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
    assert.equal(localHeatmap.cellPresentation(shiftData.heatmap.items[0], firstCell, 'after', '高负荷设备', 'available', {}).compactText, WorkbenchFormat.compactRange(firstCell.start, firstCell.end), 'R5-OD-1b：cellPresentation 一次产出 compactText 供班次格复用');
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
  // 周粒度：格内副行与行末日峰值同读峰值占用比例。确认休息写“不适用（无可排时段）”而不是“未知”，正容量空闲写 0.0%，班表缺项写未知；
  // 缺基准时对照一侧不出副行；对照与差值视图的行末高负荷与日峰值标明属于当前方案。
  const weekView = (value, mode) => { const weekTree = state.render(() => localHeatmap.Heatmap({ data: value, definitions: resourceDefinitions, mode, onCursor() {}, onFocus() {} }));
    const smalls = node => nodes(node).filter(child => child.type === 'small').map(child => text(child).replace(/\s/g, ''));
    return { cell: smalls(nodes(weekTree).find(node => node.props['data-heatmap-row'] === 0 && node.props['data-heatmap-column'] === 0)).filter(line => line.includes('日峰值')), head: smalls(nodes(weekTree).find(node => node.props.className === 'rres-total-column wb-col-actions')),
      total: smalls(nodes(weekTree).find(node => node.props.className === 'rres-resource-total wb-col-actions')) }; };
  const idleWeek = () => metricWindow({ occupied_hours: 0, utilization_ratio: 0, demand_ratio: 0, peak_utilization: 0, daily_peak_utilization: 0, high_pressure: false, conflict: false, high_pressure_period_count: 0 });
  for (const [label, sideWindow, peak, count] of [['确认零容量休息', rest, '不适用（无可排时段）', '0'], ['正容量空闲', idleWeek, '0.0%', '0'], ['班表未知', uncalendared, '未知', '未知']]) {
    const week = payload({ grain: 'week' }).data;
    for (const row of [...week.items, ...week.heatmap.items.flatMap(item => item.cells)]) { Object.assign(row.before, sideWindow()); Object.assign(row.after, sideWindow()); }
    const shown = weekView(week, 'after');
    assert.deepEqual(shown.cell, ['日峰值' + peak + '·高负荷' + count + '天'], label + '：周格副行');
    assert.equal(shown.total[1], '日峰值' + peak, label + '：行末日峰值');
  }
  const comparedWeek = weekView(payload({ grain: 'week' }).data, 'delta');
  assert.deepEqual(comparedWeek.cell, ['当前方案：日峰值90.0%·高负荷1天', '固定对照：日峰值90.0%·高负荷1天'], '差值周格两侧副行各标所属侧');
  assert.deepEqual([comparedWeek.head, comparedWeek.total], [['当前方案高负荷'], ['当前方案：高负荷1天', '当前方案：日峰值90.0%']], '差值视图的行末高负荷与日峰值属于当前方案');
  const missingWeek = payload({ grain: 'week' }).data; missingWeek.baseline.state = 'absent';
  assert.deepEqual(weekView(missingWeek, 'before').cell, [], '缺基准的对照周格不出对照副行');
  assert.deepEqual(weekView(missingWeek, 'delta').cell, ['当前方案：日峰值90.0%·高负荷1天'], '缺基准的差值周格只留当前方案副行');
  const preciseQuery = { ...common, resource_ref: machines[0], grain: 'hour', bucket_start: dates[0] + 'T08:00:00', bucket_end: dates[0] + 'T09:00:00' }, preciseResult = payload(preciseQuery, 'resource-days');
  preciseResult.data.items[0].after.tasks[0].occupied_hours = 0.125;
  state.reset();
  const preciseTree = state.render(() => expand(h(localResources.SelectedWindow, { result: preciseResult, query: preciseQuery, definitions: resourceDefinitions, revealToken: null, onRevealed() {}, onQuery() {}, onClose() {}, onWhole() {}, onDrill() {} })));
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
    subSecItem.after.reservations = [subSecItem.after.tasks[0], { row_ref: ref(510), operation_ref: ref(511), batch_ref: ref(512), batch_label: 'B-2', process_label: '精磨', start: dates[0] + 'T08:00:00.200000', end: dates[0] + 'T08:00:00.500000', span_hours: 0.0001, occupied_hours: 0, known_occupied_hours: 0, retention_reason: 'none', is_actual: false }];
    subSecItem.after.reservation_overlaps = [{ start: dates[0] + 'T08:00:00.300000', end: dates[0] + 'T08:00:00.450000' }];
    const subSecState = hooks(), { window: subSecWin } = runtime(subSecState), subSecRes = getMod(subSecWin, 'RunDecisionResources.jsx');
    const subSecTree = subSecState.render(() => expand(h(subSecRes.SelectedWindow, { result: subSecResult, query: subSecQuery, definitions: resourceDefinitions, revealToken: null, onRevealed() {}, onQuery() {}, onClose() {}, onWhole() {}, onDrill() {} })));
    const headingNode = nodes(subSecTree).find(node => node.type === 'h3');
    assert(text(headingNode).includes('12-01 08:00:00.200000 至 08:00:00.600000'), 'SelectedWindow 标题展开亚秒区间，不坍缩为同一分钟');
    assert.equal(headingNode.props.title, '2026-12-01 08:00:00.200000 至 2026-12-01 08:00:00.600000');
    const titledTexts = new Map(nodes(subSecTree).filter(node => node.props && node.props.title).map(node => [node.props.title, text(node)]));
    assert(titledTexts.get('2026-12-01 08:00:00.250000 至 2026-12-01 08:00:00.550000')?.includes('12-01 08:00:00.250000 至 08:00:00.550000'), '班内冲突具备精确时间 title 与亚秒展示');
    assert(titledTexts.get('2026-12-01 08:00:00.200000 至 2026-12-01 08:00:00.500000')?.includes('12-01 08:00:00.200000 至 08:00:00.500000'), '保留安排具备精确时间 title 与亚秒展示');
    assert(titledTexts.get('2026-12-01 08:00:00.300000 至 2026-12-01 08:00:00.450000')?.includes('保留安排重叠'), '保留安排重叠具备精确时间 title 与亚秒展示');
  }
  // 逐日表与单格弹窗共用同一份侧安排详情：参照侧没有正式基准写“安排未记录”而不报 0 段；确认空闲写 0 段；
  // 只跨非工作时段保留的段照常计数、列出保留跨度；格级甘特入口只在单格弹窗给（逐日表由行末“定位”列定位，不重复一组）；单格弹窗的原因只出现一次。
  // 已保存的现场报工实绩落在非工作时段（is_actual）单列为已报实绩并各带工序定位，不说成跨非工作时段保留；只有这类段时括注写已报实绩，与保留段并存时括注两类都写。
  {
    const retainedRow = { row_ref: ref(520), segment_index: null, operation_ref: ref(521), batch_ref: ref(522), batch_label: 'B-3', process_label: '热处理', start: dates[0] + 'T20:00:00', end: dates[1] + 'T02:00:00', retention_reason: 'none', span_hours: 4, occupied_hours: 0, known_occupied_hours: 0, is_actual: false };
    const factsQuery = { ...common, resource_ref: machines[0], bucket_start: dates[0] + 'T00:00:00', bucket_end: dates[1] + 'T00:00:00' };
    const outsideRow = { row_ref: ref(530), segment_index: 0, operation_ref: ref(531), batch_ref: ref(532), batch_label: 'B-4', process_label: '精车', start: dates[0] + 'T20:00:00', end: dates[0] + 'T21:00:00', retention_reason: 'report_protected', span_hours: 1, occupied_hours: 0, known_occupied_hours: 0, is_actual: true, drill: drill(factsQuery, machines[0]) };
    const flat = node => text(node).replace(/\s/g, ''), summaries = tree => nodes(tree).filter(node => node.type === 'summary').map(flat);
    for (const [label, after, summaryText, emptyText] of [
      ['确认空闲', { occupied_hours: 0, tasks: [], reservations: [] }, '当前方案：0段安排记录', '这个时段没有班表内工序占用。'],
      ['班表待确认', { occupied_hours: null, tasks: [], reservations: [] }, '当前方案：0段安排记录', '这个时段班表内占用待确认。'],
      ['跨非工作时段保留', { occupied_hours: 0, tasks: [], reservations: [retainedRow] }, '当前方案：1段安排记录（跨非工作时段保留，班内占用0小时）', '这个时段没有班表内工序占用。'],
      ['非工作时段已报实绩', { occupied_hours: 0, tasks: [], reservations: [outsideRow] }, '当前方案：1段安排记录（非工作时段已报实绩，班内占用0小时）', '这个时段没有班表内工序占用。'],
      ['保留与已报实绩并存', { occupied_hours: 0, tasks: [], reservations: [retainedRow, outsideRow] }, '当前方案：2段安排记录（含跨非工作时段保留与已报实绩，班内占用0小时）', '这个时段没有班表内工序占用。'],
    ]) {
      const result = payload(factsQuery, 'resource-days'), item = result.data.items[0];
      result.data.baseline.state = 'absent';
      Object.assign(item.before, unrecorded(), { tasks: [], conflicts: [] });
      Object.assign(item.after, after, { issues: [{ code: 'calendar_partial', message: '部分日期班表待确认。' }] });
      const factsState = hooks(), { window: factsWindow } = runtime(factsState), factsResources = getMod(factsWindow, 'RunDecisionResources.jsx');
      const daysTree = expand(h(factsResources.Days, { result, query: factsQuery, definitions: resourceDefinitions, onQuery() {}, onClose() {}, onDrill() {} }));
      factsState.reset();
      const windowTree = factsState.render(() => expand(h(factsResources.SelectedWindow, { result, query: factsQuery, definitions: resourceDefinitions, revealToken: null, onRevealed() {}, onQuery() {}, onClose() {}, onWhole() {}, onDrill() {} })));
      for (const [surface, tree, reference] of [['逐日表', daysTree, '基准'], ['单格弹窗', windowTree, '对照']]) {
        assert(flat(tree).includes(reference + '安排未记录') && !flat(tree).includes(reference + '：0段安排记录'), label + '：' + surface + '无正式基准写安排未记录，不报 0 段');
        assert(summaries(tree).includes(summaryText), label + '：' + surface + '当前方案按全部保存安排段计数');
        const facts = nodes(tree).find(node => node.type === 'details' && node.props.className === 'rres-day-facts' && flat(node.children[0]).startsWith('当前方案：'));
        const retained = after.reservations.includes(retainedRow), outside = after.reservations.includes(outsideRow);
        assert.equal(flat(facts).includes('B-3·热处理') && flat(facts).includes('本时段保留跨度4小时·班内占用0小时'), retained, label + '：' + surface + '列出只跨非工作时段保留的段与跨度');
        assert.equal(nodes(facts).some(node => node.props.className === 'rd-locate'), surface === '单格弹窗' && retained, label + '：' + surface + (surface === '单格弹窗' ? '保留段经格级甘特入口定位' : '不重复行末定位按钮'));
        const outsideNode = nodes(facts).find(node => node.type === 'div' && flat(node).startsWith('B-4·精车'));
        assert.equal(Boolean(outsideNode && flat(outsideNode).includes('本时段已报实绩1小时·非工作时段（班内占用0小时）定位工序') && !flat(outsideNode).includes('保留跨度')), outside, label + '：' + surface + '班外已报实绩段单列并带工序定位');
      }
      assert.equal(flat(nodes(windowTree).find(node => node.props.className === 'rc-empty')), emptyText, label + '：单格弹窗主列表为空时的说明');
      assert.equal(nodes(windowTree).filter(node => node.type === 'reasons' && node.props.rows === item.after.issues).length, 1, label + '：单格弹窗原因只出现一次');
    }
  }
  const revealState = hooks(), { window: revealWindow } = runtime(revealState), revealResources = getMod(revealWindow, 'RunDecisionResources.jsx'), revealed = [], consumed = [];
  const openerBtn = { tagName: 'BUTTON' }, otherInput = { tagName: 'INPUT' };
  revealWindow.document.activeElement = openerBtn;
  const revealProps = { result: preciseResult, query: preciseQuery, definitions: resourceDefinitions, revealToken: { token: 1, opener: openerBtn }, onRevealed: id => consumed.push(id), onQuery() {}, onClose() {}, onWhole() {}, onDrill() {} };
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
  const partialTree = state.render(() => expand(h(localResources.SelectedWindow, { result: preciseResult, query: preciseQuery, definitions: resourceDefinitions, revealToken: null, onRevealed() {}, onQuery() {}, onClose() {}, onWhole() {}, onDrill() {} })));
  const partialText = text(partialTree).replace(/\s+/g, ' ');
  assert(partialText.includes('未知') && partialText.includes('已知小计 1'), '缺项贡献工序数保留未知与真实已知小计');
  const wholeResult = payload({ ...common, resource_ref: machines[0] }, 'resource-days'), wholeDrills = [];
  Object.assign(wholeResult.data.summary.after, { occupied_hours: 6.75, utilization_ratio: 0.84375 });
  // 多段实绩工序的贡献行是它的一段实占（decision_resource_engine 明细任务）：钻取带安排行与实占段序号。
  for (const item of wholeResult.data.items) for (const task of item.after.tasks) {
    task.segment_index = 1; Object.assign(task.drill, { operation_ref: task.operation_ref, selected_row_ref: task.row_ref, selected_segment_index: 1 });
  }
  const wholeTree = state.render(() => expand(h(localResources.SelectedWindow, { result: wholeResult, query: common, definitions: resourceDefinitions, revealToken: null, onRevealed() {}, onQuery() {}, onClose() {}, onWhole() {}, onDrill: value => wholeDrills.push(value) })));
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
// Let fetch, response parsing and the query session drain before the next mock render.
const turns = () => new Promise(resolve => setImmediate(resolve));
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
  // 逐日明细只有「整个范围」带分页器（单个时段的占用详情没有）：先切到整个范围读回，再点窗口里实际渲染的「资源贡献日期」分页器。
  // 同一资源、同一类别翻页的读取进行中继续显示上一页（days.shown，标 busy）；导出、分页与定位甘特只认当前读取结果（live 为 null、onDrill 不交出），读回后恢复。
  const dayWindow = () => nodes(tree).find(node => node.type === localResources.SelectedWindow), answeredDays = answerDays;
  const pageView = runtime(), pageResources = getMod(pageView.window, 'RunDecisionResources.jsx');
  const dayPager = () => { pageView.state.reset(); return nodes(pageView.state.render(() => expand(h(pageResources.SelectedWindow, dayWindow().props)))).find(node => node.type === 'pager' && node.props.label === '资源贡献日期'); };
  const beforeWhole = daily.length; dayWindow().props.onWhole(); await render();
  assert.equal(daily.length, beforeWhole + 1); assert.equal(dayWindow().props.result.data.filters.bucket_start, null, '查看整个范围读回整个范围的逐日明细');
  const shownDays = dayWindow().props.result, wholePager = dayPager();
  assert(wholePager && wholePager.props.pages > 1 && wholePager.props.disabled === false, '整个范围的逐日明细渲染可用的分页器');
  let releaseDays; answerDays = call => { const q = sent(call); daily.push(q); return new Promise(resolve => { releaseDays = () => resolve(payload(q, 'resource-days')); }); };
  wholePager.props.onPage(2); await render(); assert.equal(daily.at(-1).page, 2, '分页器翻到第 2 页'); assert.equal(daily.at(-1).snapshot_ref, token, '逐日翻页带当前结果的票');
  assert(dayWindow() && dayWindow().props.result === shownDays, '逐日翻页的读取进行中继续显示上一页');
  assert.equal(dayWindow().props.busy, true, '逐日翻页的读取进行中标 busy'); assert.equal(dayWindow().props.live, null, '逐日翻页的读取进行中不交出导出与分页'); assert.equal(dayWindow().props.onDrill, null, '逐日翻页的读取进行中不交出定位甘特');
  releaseDays(); answerDays = answeredDays; await render();
  assert(dayWindow().props.live && dayWindow().props.result !== shownDays && dayWindow().props.busy === false && typeof dayWindow().props.onDrill === 'function', '逐日新页读回后导出、分页与定位甘特恢复');
  // 方案对比父读取换了首屏票（同候选原地刷新）：逐日明细按新票重读，读取进行中同样继续显示上一次结果并锁住动作。
  const pagedShown = dayWindow().props.result; answerDays = call => { const q = sent(call); daily.push(q); return new Promise(resolve => { releaseDays = () => resolve(payload(q, 'resource-days')); }); };
  const daysBeforeTicket = daily.length; props.result = { ...overview, meta: { snapshot_ref: 'v'.repeat(32) } }; await render();
  assert.equal(daily.length, daysBeforeTicket + 1, '换首屏票时逐日明细按新票重读一次');
  const ticketWindow = dayWindow();
  assert(ticketWindow && ticketWindow.props.result === pagedShown && ticketWindow.props.busy === true && ticketWindow.props.live === null && ticketWindow.props.onDrill === null, '换首屏票的读取进行中逐日明细继续显示上一次结果并锁住导出、分页与定位');
  releaseDays(); answerDays = answeredDays; await render(); assert(dayWindow().props.live, '换票后的逐日明细读回后恢复');
  props.result = overview; await render();
  // 以下各段按单个时段的明细断言：再点一次热力图上的原时段格回到单个时段，并消费这次主动点击签发的聚焦令牌。
  nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }, { date: dates[24], bucket_key: dates[24], start: dates[24] + 'T00:00:00', end: dates[24] + 'T23:59:59' }); await render();
  assert.notEqual(dayWindow().props.result.data.filters.bucket_start, null, '点回原时段格回到单个时段明细');
  dayWindow().props.onRevealed(dayWindow().props.revealToken.token); await render();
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
      assert.notEqual(leaf().day.props.result.data.filters.bucket_start, null, label + '：展示中的逐日结果是单个时段，显示查看整个范围按钮');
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
  assert.equal(refreshButton().props.disabled, true, '上层过渡展示时资源刷新不可点，不按旧范围重读');
  assert.equal(leaf().day.props.live, null, '上层过渡展示时逐日明细不交出导出与分页'); assert.equal(leaf().day.props.onDrill, null, '上层过渡展示时逐日明细定位甘特不可点');
  props.stale = false; await render();
  assert(topControls().segments.every(node => node.props.disabled === false), '退出过渡展示后分段按钮恢复可用');
  assert(topControls().selects.every(node => node.props.disabled === false), '退出过渡展示后下拉框恢复可用');
  assert.equal(typeof leaf().table.props.onFocus, 'function'); assert.equal(typeof leaf().rankings.props.onFocus, 'function'); assert.equal(typeof leaf().rankings.props.onAll, 'function');
  assertInteractiveDisabled(false, '退出过渡展示 stale=false 后', true);
  assert(!refreshButton().props.disabled, '退出过渡展示后资源刷新恢复');
  pressure('all'); await render();
  const pagedDays = daily.length; refreshButton().props.onClick(); await render();
  assert.equal(daily.length, pagedDays + 1); assert.equal(daily.at(-1).snapshot_ref, undefined, '刷新放弃逐日明细旧快照，并只读一次');
  const resourceDays = answerDays; answerDays = () => new Promise(() => {});
  refreshButton().props.onClick(); await render(); nodes(tree).find(node => node.type === 'button' && text(node) === '取消逐日读取').props.onClick(); await render();
  const resumeDays = () => nodes(tree).find(node => node.type === 'button' && text(node) === '继续读取逐日');
  assert(!resumeDays().props.disabled, '逐日读取取消后可继续读取');
  props.stale = true; await render();
  assert.equal(resumeDays().props.disabled, true, '上层过渡展示时继续读取逐日锁住，不在过渡期换逐日读取身份');
  props.stale = false; await render();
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
  // P8: enabled=true 但 stale=true（上层过渡展示旧 scope）期间严禁回写归一化；stale 解除后才执行一次归一化回写。
  props.enabled = true; props.stale = true; props.query = hiddenQuery; await render();
  assert.equal(normalized.length, 0, 'P8: stale=true 过渡期不按旧 scope 回写清空 resource_ref');
  props.stale = false; await render();
  assert.equal(normalized.length, 1, 'P8: stale 解除后才执行一次查询规范化回写');
  assert.equal(normalized[0].resource_ref, undefined, 'P8: 规范化回写移除不在当前 cohort 的 resource_ref');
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
  // 时段→整个范围的逐日读取在途：时段详情按展示中的时段结果渲染，标题、「查看整个范围」与分页都与屏上数据同源；读回后一并换成整个范围。
  const windowView = () => { const windowProps = nodes(tree).find(node => node.type === localResources.SelectedWindow).props, view = expandLeaf(inspectResources.SelectedWindow, windowProps);
    return { busy: windowProps.busy, heading: text(nodes(view).find(node => node.type === 'h3')), wholeButton: nodes(view).some(node => node.type === 'button' && text(node) === '查看整个范围'), pager: nodes(view).some(node => node.type === 'pager' && node.props.label === '资源贡献日期') }; };
  const settledDays = answerDays; answerDays = call => { const q = sent(call); daily.push(q); return new Promise(resolve => { releaseDays = () => resolve(payload(q, 'resource-days')); }); };
  nodes(tree).find(node => node.type === localResources.SelectedWindow).props.onWhole(); await render();
  const pendingWhole = windowView();
  assert(pendingWhole.busy && !pendingWhole.heading.includes('整个统计范围') && pendingWhole.wholeButton && !pendingWhole.pager, '整个范围读取在途时仍按展示中的单个时段渲染，不把时段结果标成整个统计范围');
  releaseDays(); answerDays = settledDays; await render();
  const settledWhole = windowView();
  assert(!settledWhole.busy && settledWhole.heading.includes('整个统计范围') && !settledWhole.wholeButton && settledWhole.pager, '整个范围读回后标题、按钮与分页一并换成整个统计范围');
  const expandedRange = nodes(tree).find(node => node.type === localResources.SelectedWindow);
  assert.equal(expandedRange.props.result.data.filters.bucket_start, null); assert.equal(expandedRange.props.result.data.resource.ref, machines[20]);
  assert.equal(daily.at(-1).bucket_start, undefined); assert.equal(daily.at(-1).grain, 'day', '时段→整个范围仍在同一邻近详情，清除精确bucket并保留资源');
  expandedRange.props.onClose(); await render();
  nodes(tree).find(node => node.type === localHeatmap.Heatmap).props.onFocus({ resource_ref: machines[20] }); await render();
  const wholePanel = nodes(tree).find(node => node.type === localResources.SelectedWindow);
  assert.equal(wholePanel.props.result.data.filters.bucket_start, null, '资源名复用精确时段的同一详情组件');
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
  assert(text(tree).includes('资源影响读取已取消，点击刷新继续。'), '取消读取后进入暂停态');
  const callsAfterCancel = calls.length;
  answerResources = call => { const q = sent(call); calls.push(q); signals.push(call.signal); return payload(q); };
  props.result = { ...overview, meta: { snapshot_ref: 'z'.repeat(32) } };
  tree = state.render(() => localResources.Pane(props));
  assert(!text(tree).includes('资源影响读取已取消，点击刷新继续。'), '取消后换父票首帧即解除暂停');
  assert(text(tree).includes('正在读取所选时间范围的资源使用情况。'), '取消后换父票首帧即进入读取态');
  state.flush();
  await turns();
  assert.equal(calls.length, callsAfterCancel + 1, '取消后换父票首帧即解除暂停并发出新请求');
  assert.equal(signals.at(-1).aborted, false, '取消后换父票的新请求未被中止');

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
async function sameNameDisambiguationContracts() {
  const m1 = machines[0], m2 = machines[1];
  const codes = { [m1]: 'M1', [m2]: 'M2' };
  const data = payload().data;
  data.resource_business_codes = codes;
  data.items[0].label = '数控车床';
  data.items[1].label = '数控车床';
  data.rankings.top_pressure[0].label = '数控车床';
  data.rankings.top_pressure[1].label = '数控车床';
  data.heatmap.items[0].label = '数控车床';
  data.heatmap.items[1].label = '数控车床';
  data.heatmap.items[0].continuations = [{
    group_key: dates[0],
    bucket_key: 'shift:cont',
    date: dates[0],
    start: '2026-12-01T22:00:00',
    end: '2026-12-02T06:00:00',
    continuation_start: '2026-12-02T00:00:00',
    continuation_end: '2026-12-02T06:00:00',
    basis: 'continuation_of_archived_work_period',
  }];
  data.filter_options.resources[0].label = '数控车床';
  data.filter_options.resources[1].label = '数控车床';

  const tableText = text(expand(h(R.ResourceTable, { data, definitions: resourceDefinitions, onFocus() {}, onDrill() {} })));
  assert(tableText.includes('M1 · 数控车床') && tableText.includes('M2 · 数控车床'), 'Wave 2: ResourceTable 同名资源用 编码 · 名称 消歧');
  const rankText = text(expand(h(R.Rankings, { data, onFocus() {}, onAll() {} })));
  assert(rankText.includes('M1 · 数控车床') && rankText.includes('M2 · 数控车床'), 'Wave 2: Rankings 同名资源用 编码 · 名称 消歧');

  const daysEnvelope = payload({ resource_ref: m1 }, 'resource-days');
  daysEnvelope.data.resource_business_codes = codes;
  daysEnvelope.data.resource.label = '数控车床';
  const daysTree = expand(h(R.Days, { result: daysEnvelope, live: daysEnvelope, query: common, definitions: resourceDefinitions, onQuery() {}, onRefresh() {}, onClose() {}, onDrill() {} }));
  assert(text(daysTree).includes('M1 · 数控车床'), 'Wave 2: Days 标题同名资源用 编码 · 名称 消歧');
  const winTree = expand(h(R.SelectedWindow, { result: daysEnvelope, live: daysEnvelope, query: common, definitions: resourceDefinitions, onQuery() {}, onRefresh() {}, onClose() {}, onWhole() {}, onDrill() {}, revealToken: null, onRevealed() {} }));
  assert(text(winTree).includes('M1 · 数控车床'), 'Wave 2: SelectedWindow 标题同名资源用 编码 · 名称 消歧');

  const mapState = hooks(), { window: mapWin } = runtime(mapState), mapHeatmap = getMod(mapWin, 'RunDecisionResourceHeatmap.jsx');
  const mapTree = mapState.render(() => mapHeatmap.Heatmap({ data, definitions: resourceDefinitions, mode: 'after', onCursor() {}, onFocus() {} }));
  const mapNodes = nodes(mapTree);
  const rowButtons = mapNodes.filter(n => n.type === 'button' && n.props.className === 'btn link' && text(n).includes('数控车床'));
  assert(rowButtons.some(n => text(n) === 'M1 · 数控车床') && rowButtons.some(n => text(n) === 'M2 · 数控车床'), 'Wave 2: Heatmap 行标题同名资源用 编码 · 名称 消歧');
  const firstCell = mapNodes.find(n => n.props['data-heatmap-row'] === 0 && n.props['data-heatmap-column'] === 0);
  assert(firstCell.props['aria-label'].startsWith('M1 · 数控车床，'), 'Wave 2: Heatmap 单元格读屏名用 编码 · 名称 消歧');
  const contNode = mapNodes.find(n => n.props['data-resource-continuation'] === 'shift:cont');
  assert(contNode && contNode.props['aria-label'].startsWith('M1 · 数控车床，'), 'Wave 2: Heatmap 跨夜续段读屏名用 编码 · 名称 消歧');
}
async function bilateralAnomalyDisplayContracts() {
  const m1 = machines[0];
  const data = payload({ pressure_filter: 'zero_capacity_reservation' }).data;
  const row = data.items[0];
  row.after = metricWindow({ high_pressure: false, demand_overload: false, off_shift_actual_work: false, zero_capacity_reservation: false, conflict: false, unknown_days: 0 });
  row.before = metricWindow({ high_pressure: false, demand_overload: false, off_shift_actual_work: false, zero_capacity_reservation: true, conflict: false, unknown_days: 0 });
  row.filter_summary = { ...row.filter_summary, zero_capacity_reservation: false, matched_sides: ['before'] };

  const tableTree = expand(h(R.ResourceTable, { data, definitions: resourceDefinitions, onFocus() {}, onDrill() {} }));
  const tableText = text(tableTree);
  assert(tableText.includes('基准命中') && tableText.includes('基准：') && tableText.includes('零容量时段预约'), 'R2 B3: 主表呈现基准侧命中与基准侧零容量预约异常');
  assert(nodes(tableTree).some(n => n.props && n.props['data-rres-filter-hit'] === 'before'), 'R2 B3: 主表标记 data-rres-filter-hit=before');
  assert(nodes(tableTree).some(n => n.props && n.props['data-rres-flags-side'] === 'before'), 'R2 B3: 主表标记 data-rres-flags-side=before');

  const daysEnvelope = payload({ resource_ref: m1 }, 'resource-days');
  Object.assign(daysEnvelope.data.items[0].after, { high_pressure: false, demand_overload: false, off_shift_actual_work: false, zero_capacity_reservation: false, conflict: false, unknown_days: 0 });
  Object.assign(daysEnvelope.data.items[0].before, { high_pressure: false, demand_overload: false, off_shift_actual_work: false, zero_capacity_reservation: true, conflict: false, unknown_days: 0 });
  Object.assign(daysEnvelope.data.summary.after, { high_pressure: false, demand_overload: false, off_shift_actual_work: false, zero_capacity_reservation: false, conflict: false, unknown_days: 0 });
  Object.assign(daysEnvelope.data.summary.before, { high_pressure: false, demand_overload: false, off_shift_actual_work: false, zero_capacity_reservation: true, conflict: false, unknown_days: 0 });

  const daysTree = expand(h(R.Days, { result: daysEnvelope, live: daysEnvelope, query: common, definitions: resourceDefinitions, onQuery() {}, onRefresh() {}, onClose() {}, onDrill() {} }));
  assert(text(daysTree).includes('基准：') && text(daysTree).includes('零容量时段预约'), 'R2 B3: 逐日明细表呈现基准侧异常标记');
  const winTree = expand(h(R.SelectedWindow, { result: daysEnvelope, live: daysEnvelope, query: common, definitions: resourceDefinitions, onQuery() {}, onRefresh() {}, onClose() {}, onWhole() {}, onDrill() {}, revealToken: null, onRevealed() {} }));
  assert(text(winTree).includes('基准：') && text(winTree).includes('零容量时段预约'), 'R2 B3: 时段详情呈现基准侧异常标记');
}
async function main() { await identityContracts(); await presentationContracts(); await paneContracts(); await transportContracts(); await sameNameDisambiguationContracts(); await bilateralAnomalyDisplayContracts(); console.log('decision resource contract: common cohort/calendar identity, correct-side drill, zero/unknown ratio, heatmap keyboard and day focus, kind/view reset, snapshot paging/export and cancellation passed'); }
main().catch(error => { console.error(error); process.exitCode = 1; });
