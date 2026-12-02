'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const { routeFetch, browser, loadTransport, json, file, failure } = require('./route_fetch.cjs');
const { memoryStorage } = require('../_support/memory_storage.cjs');
const root = path.resolve(__dirname, '../..'), app = path.join(root, 'frontend/workbench/app');
const runRef = 'a'.repeat(48), first = 'b'.repeat(48), recommended = 'c'.repeat(48), third = 'd'.repeat(48);
const snapshot = 's'.repeat(32), range_start = '2026-10-01T00:00:00', range_end = '2026-10-05T00:00:00';
const coreMetricKeys = ['expected_operation_count', 'scheduled_operation_count', 'unplanned_operation_count', 'deferred_operation_count', 'overdue_count', 'total_tardiness_hours', 'makespan_hours', 'weighted_tardiness_hours', 'elapsed_seconds', 'changeover_count', 'machine_used_count', 'operator_used_count', 'machine_busy_hours_total', 'operator_busy_hours_total', 'machine_util_avg', 'operator_util_avg'];
// Transport contracts send requests through the real RunDecisionAPI and APSWorkbenchTransport; only the network answer comes from these routes.
const routes = {}, network = routeFetch(routes), DECISION = 'GET /api/workbench/v1/scheduling/runs/*/decision';
const h = (type, props, ...children) => ({ type, props: props || {}, children: children.flat(Infinity).filter(value => value !== null && value !== false && value !== undefined) });
const writes = [], navigation = [], remembered = [];
const React = { createElement: h, Fragment: 'fragment', useId: () => 'process-chart', useMemo: fn => fn(), useState: initial => { let value = typeof initial === 'function' ? initial() : initial; return [value, update => { value = typeof update === 'function' ? update(value) : update; writes.push(value); }]; }, useRef: initial => ({ current: initial }), useEffect: () => {}, useLayoutEffect: () => {}, useReducer: () => [0, () => {}] };
const defaultQueryStub = { useQuery: (load, deps, { enabled = true } = {}) => { const result = enabled ? load() : null; return { result, shown: result, loading: false, error: null }; } };
const baseStubs = {
  'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error-box', Pager: 'pager', EmptyState: 'empty-state' },
  'WorkbenchReferences.jsx': { WorkbenchReference: 'reference' },
  'RunCandidateControls.jsx': { Status: 'candidate-status', ErrorBox: 'error-box' },
  'RunReasons.jsx': { Reasons: 'reasons' },
  'RunCandidateModel.js': { number: String, timeLabel: value => value || '未记录' },
  'WorkbenchPageContext.jsx': { useSnapshot: value => remembered.push(value) },
  'WorkbenchCaption.jsx': { useCaption: () => {} },
  'shared/session/query.js': defaultQueryStub,
  'RunCandidateAnalysis.jsx': {},
  'RunDecisionDetails.jsx': { Pane: 'detail-pane' },
};
const files = ['WorkbenchFormat.js', 'WorkbenchTerms.js', 'resource-contract.js', 'FieldContract.js', 'PointContract.js', 'RunGenerationContract.js', 'RunCandidateAPI.js', 'RunBaselineAPI.js', 'RunDecisionAPI.js', 'RunDecisionMetrics.jsx', 'RunDecisionExport.jsx', 'RunDecisionRecommendation.jsx', 'RunDecisionComparison.jsx', 'RunDecisionCompletion.jsx', 'RunDecisionProcessChart.jsx', 'RunDecisionProcess.jsx'];
const built = compile({ sources: files.map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })) });
function createSandbox({ react = React, stubs = {}, win = {}, globals = {} } = {}) {
  return vm.createContext({
    React: react,
    window: win,
    __wbStubs: { ...baseStubs, ...stubs },
    AbortController,
    DOMException,
    setTimeout,
    clearTimeout,
    URLSearchParams,
    ...globals,
  });
}
function runFiles(ctx, names) {
  for (const output of compile({ sources: names.map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })) }).outputs) {
    if (ctx.__wbRuntime) ctx.__wbRuntime.setStub(output.path, undefined);
    else if (ctx.__wbStubs) delete ctx.__wbStubs[output.path];
    vm.runInContext(output.code, ctx, { filename: output.path });
  }
  return rel => ctx.__wbRuntime.getModule(rel);
}
const baseCtx = createSandbox();
browser(baseCtx, network); loadTransport(baseCtx);
for (const file of built.outputs) vm.runInContext(file.code, baseCtx, { filename: file.path });
const getBaseMod = rel => baseCtx.__wbRuntime.getModule(rel);
const definitions = [
  ['overdue_count', '超期批次', 'delivery', '批'], ['total_tardiness_hours', '总拖期', 'delivery', '小时'],
  ['makespan_hours', '安排时长', 'time', '小时'], ['changeover_count', '换型次数', 'preparation', '次'],
  ['changed_operation_count', '安排变化', 'stability', '道'], ['scheduled_setup_hours', '新安排准备标准工时', 'preparation', '小时'],
  ['machine_high_pressure_count', '设备高压力资源', 'resources', '台'], ['operator_high_pressure_count', '人员高压力资源', 'resources', '人'], ['type_changeover_count', '工种切换次数', 'preparation', '次'],
  ...coreMetricKeys.filter(key => !['overdue_count', 'total_tardiness_hours', 'makespan_hours', 'changeover_count'].includes(key)).map(key => [key, key, 'time', ''])
].map(([key, label, group, unit], index) => ({ key, label, group, unit, precision: 3, common: index !== 2, metric_version: 'decision-preparation-v4',
  scope: group === 'resources' ? 'fixed_resource_window' : key === 'type_changeover_count' ? 'fixed_changeover_window' : ['makespan_hours', 'changeover_count'].includes(key) ? 'full_candidate' : 'full_admission',
  source: group === 'resources' ? 'archived_resource_calendar' : key === 'changed_operation_count' ? 'candidate_comparison' : key === 'scheduled_setup_hours' ? 'runtime_operation_effort' : key === 'type_changeover_count' ? 'archived_changeover_events' : ['makespan_hours', 'changeover_count'].includes(key) ? 'saved_algorithm' : 'archived_delivery' }));
const memberUnitFor = key => ['overdue_count', 'total_tardiness_hours', 'weighted_tardiness_hours'].includes(key) ? 'batch'
  : ['expected_operation_count', 'scheduled_operation_count', 'unplanned_operation_count', 'deferred_operation_count', 'changed_operation_count', 'scheduled_setup_hours', 'type_changeover_count'].includes(key) ? 'operation'
  : key.startsWith('machine_') ? 'machine' : key.startsWith('operator_') ? 'operator' : 'record';
const metric = { scope: 'full_admission', value: 2, state: 'complete', known_subtotal: 2, known_count: 3, unknown_count: 0, total_count: 3, reason: null, metric_version: 'decision-preparation-v4', member_unit: 'record' };
const delta = { value: -1, state: 'comparable', direction: 'better', reference_value: 3, selected_value: 2 };
const clone = value => JSON.parse(JSON.stringify(value));
const fieldOrders = {
  min_overdue: ['failed_ops', 'overdue_count', 'weighted_tardiness_hours', 'total_tardiness_hours', 'makespan_hours', 'changeover_count'],
  min_tardiness: ['failed_ops', 'total_tardiness_hours', 'overdue_count', 'weighted_tardiness_hours', 'makespan_hours', 'changeover_count'],
  min_weighted_tardiness: ['failed_ops', 'weighted_tardiness_hours', 'total_tardiness_hours', 'makespan_hours', 'changeover_count'],
  min_changeover: ['failed_ops', 'changeover_count', 'overdue_count', 'total_tardiness_hours', 'weighted_tardiness_hours', 'makespan_hours']
};
const Terms = getBaseMod('WorkbenchTerms.js').default, Format = getBaseMod('WorkbenchFormat.js').default;
const BaselineAPI = getBaseMod('RunBaselineAPI.js').default, CandidateAPI = getBaseMod('RunCandidateAPI.js').default;
const RecommendationMod = getBaseMod('RunDecisionRecommendation.jsx').default, Transport = getBaseMod('shared/network/transport.js').default;
// Candidates come only from the unified search by business objective, carrying its generation metadata.
const objectives = ['min_overdue', 'min_tardiness', 'min_changeover'];
const scoringScope = { scheduled_operation_count: 0, complete_batch_count: 1, objective_scope: 'all_batches', components_known: true, is_complete: true };
const score = (objective, index) => fieldOrders[objective].map((_, field) => field ? index + 1 : 0);
const generation = (objective, index) => ({ representative_objectives: [objective],
  evaluations: { [objective]: { field_order: fieldOrders[objective], score: score(objective, index), scoring_scope: clone(scoringScope) } },
  origin: { search_objective: objective, phase: 'construct', origin: 'seed', dispatch_mode: null, dispatch_rule: null, strategy: 'greedy', repair_decision: null },
  first_found_elapsed_ms: 10 * (index + 1), search_evidence_ref: { run_ref: runRef, source_event_id: null } });
const candidateObjectives = ['min_tardiness', 'min_overdue', 'min_changeover'];
const candidates = [first, recommended, third].map((candidate_ref, index) => ({ candidate_ref, label: ['拖期更轻方案', '交期优先方案', '切换更少方案'][index], status: 'partial', completeness: 'partial', task_count: 3,
  ...generation(candidateObjectives[index], index), selection_role: index === 1 ? ['recommended', 'min_overdue'] : [candidateObjectives[index]],
  coverage: { schedulable: { state: 'complete', scheduled_count: 3, expected_count: 3, missing_count: 0, deferred_count: 1 }, delivery: { complete_batch_count: 1, closed_out_batch_count: 0, batch_count: 2, deferred_batch_count: 1 } },
  metrics: Object.fromEntries(definitions.map(row => [row.key, { ...metric, member_unit: memberUnitFor(row.key) }])), deltas: Object.fromEntries(definitions.map(row => [row.key, { ...delta }])) }));
// Recommendation follows the business objectives: the saved primary objective, per-objective winners and the selected score.
const basis = { primary_objective: 'min_overdue', target_objectives: objectives,
  selected_candidate_ref: recommended, objective_winners: { min_overdue: recommended, min_tardiness: first, min_changeover: null }, objective_winner_reasons: { min_overdue: null, min_tardiness: null, min_changeover: '本轮未保存该方向的代表方案。' },
  objective_field_order: Object.fromEntries(objectives.map(name => [name, fieldOrders[name]])), selected_score: score('min_overdue', 1), reason_code: 'primary_objective_best_found',
  scoring_scope: clone(scoringScope), evidence_state: 'partial',
  explanation: { headline: '按“最少超期”推荐本次找到的最佳完整方案。', entries: [
    { key: 'shared_objectives', label: '共同优化', text: '多个业务方向共用一次求解和一份安排档案。', state: 'complete', unit: null, selected_value: null, source: 'saved_selection', scope: 'shared_search' },
    { key: 'score_failed_ops', label: '未安排工序', text: '按计算时保存的完整指标顺序选择。', state: 'complete', unit: '道', selected_value: 0, source: 'saved_selection', scope: 'saved_scoring_scope' },
    { key: 'score_total_tardiness_hours', label: '算法总拖期', text: '按计算时保存的完整指标顺序选择。', state: 'complete', unit: '小时', selected_value: 2, source: 'saved_selection', scope: 'saved_scoring_scope' }
  ], issues: [{ code: 'score_components_unavailable', message: '所选范围缺少完整评分分量。' }] } };
const runOptions = { primary_objective: 'min_overdue', target_objectives: objectives, time_budget_seconds: 10, algo_mode: 'improve', graph_analysis_mode: 'off' };
const prepKeys = ['pending_setup_hours', 'scheduled_setup_hours', 'unplanned_setup_hours', 'deferred_setup_hours', 'pending_processing_hours', 'scheduled_processing_hours', 'unplanned_processing_hours', 'deferred_processing_hours'];
const completionScope = { scope: 'full_admission', state: 'partial', source_available: true, complete_batch_count: 1, closed_out_batch_count: 0, incomplete_batch_count: 1, ordinary_incomplete_batch_count: 0, deferred_batch_count: 1, unknown_batch_count: 0,
  unplanned_operation_count: 0, deferred_operation_count: 1,
  remaining_work: { metrics: Object.fromEntries(prepKeys.map(key => [key, { ...metric, member_unit: 'operation' }])), operation_count: 1, unplanned_operation_count: 0, deferred_operation_count: 1 },
  drill: { run_ref: runRef, candidate_ref: recommended, reference_candidate_ref: first, comparison_mode: 'candidates', resource_view: 'selected_batches', range_start, range_end, selected_candidate_ref: recommended, comparison_tab: 'preparation', detail_query: { work_scope: 'remaining' } } };
const allDifferences = definitions.map((definition, index) => {
  const neutral = definition.key === 'scheduled_setup_hours', direction = neutral ? 'neutral' : index < 4 ? 'better' : 'worse';
  const tab = definition.group === 'delivery' || definition.group === 'time' ? 'batches' : definition.group === 'resources' ? 'resources' : definition.group === 'stability' ? 'operations' : definition.key === 'type_changeover_count' ? 'changeovers' : 'preparation';
  return { metric_key: definition.key, label: definition.label, unit: definition.unit, precision: definition.precision,
    value: direction === 'worse' ? 1 : -1, reference_value: 3, selected_value: direction === 'worse' ? 4 : 2, state: neutral ? 'different_coverage' : 'comparable', direction,
    scope: definition.group === 'delivery' ? 'common_completed_batches' : definition.scope, source: definition.source, metric_version: 'decision-preparation-v4', reason: neutral ? { code: 'preparation_allocation_changed', message: '两侧计入的工序不同，工时按各自范围汇总。' } : null,
    text: neutral ? '两侧计入的工序不同，' + definition.label + '减少 1 小时。推荐方案未安排工序及已保存的工时见明细。' : definition.label + '按本次保存差值核对。', compared_batch_count: definition.group === 'delivery' ? 1 : 0, sample_compared_batch_refs: definition.group === 'delivery' ? ['e'.repeat(48)] : [],
    supporting_refs: [{ kind: { batches: 'batch', resources: 'resource', operations: 'operation', preparation: 'preparation', changeovers: 'changeover' }[tab], ref: 'e'.repeat(48), candidate_ref: recommended,
      drill: { run_ref: runRef, candidate_ref: recommended, reference_candidate_ref: first, comparison_mode: 'candidates', resource_view: 'selected_batches', range_start, range_end, comparison_tab: tab, detail_query: {} } }] };
});
const data = { run: { run_ref: runRef, accepted_at: range_start, finished_at: range_end }, scope: { run_ref: runRef, comparison_mode: 'candidates', resource_view: 'selected_batches', resource_refs: { machine: [], operator: [] }, selected_candidate_ref: third, reference: { kind: 'candidate', candidate_ref: first }, reference_state: 'available', range_start, range_end, batch_count: 1, operation_count: 1, run_options: runOptions }, candidates, metric_definitions: definitions, catalog_complete: true,
  baseline: { kind: 'candidate', candidate_ref: first, baseline_ref: null, version: null, label: candidates[0].label, state: 'available', source_candidate_ref: null },
  recommendation: { recommendation_version: 'decision-recommendation-v1', candidate_ref: recommended, viewed_candidate_ref: third, state: 'available', recommendation_type: 'schedulable_scope', headline: '本次应排工序已安排，待料工序继续暂缓。',
    axes: { algorithm: { state: 'selected', reason_code: basis.reason_code, evidence_state: basis.evidence_state }, completion: { schedulable: candidates[1].coverage.schedulable, delivery: completionScope }, preflight: { state: 'not_checked', source: 'existing_adoption_preview' } }, completion_scope: completionScope,
    current_comparison: { state: 'available', candidate_ref: recommended, viewed_candidate_ref: third, reference: { kind: 'candidate', candidate_ref: first }, benefits: allDifferences.filter(row => row.direction === 'better').slice(0, 3), costs: allDifferences.filter(row => row.direction === 'worse').slice(0, 3), all_differences: allDifferences,
      common_completed_delivery: { scope: 'common_completed_batches', state: 'complete', batch_count: 1, before: { total_tardiness_hours: 3 }, after: { total_tardiness_hours: 2 }, delay_delta_hours: -1, overdue_delta_count: -1 } } }, selection_basis: basis };
data.baseline.metrics = JSON.parse(JSON.stringify(candidates[0].metrics)); data.baseline.coverage = JSON.parse(JSON.stringify(candidates[0].coverage));
data.difference_summary = { scope: 'full_admission', items: ['overdue_count', 'total_tardiness_hours', 'makespan_hours'].map(key => ({ ...definitions.find(row => row.key === key), ...delta, reference_coverage: { ...metric, member_unit: memberUnitFor(key) }, selected_coverage: { ...metric, member_unit: memberUnitFor(key) } })) };
const payload = { ok: true, schema_version: 1, data, warnings: [], meta: { request_ref: '1'.repeat(32), source: 'production', time_basis: 'factory_local', snapshot_ref: snapshot, as_of: range_end } };
const summaryPayload = clone(payload);
for (const row of [...summaryPayload.data.candidates, summaryPayload.data.baseline]) { row.metrics = Object.fromEntries(coreMetricKeys.map(key => [key, row.metrics[key]])); if (row.deltas) row.deltas = Object.fromEntries(coreMetricKeys.map(key => [key, row.deltas[key]])); }
function bindRecommendationScope(value) {
  const { scope, recommendation: rec } = value.data, current = rec.current_comparison;
  rec.viewed_candidate_ref = current.viewed_candidate_ref = scope.selected_candidate_ref; current.reference = clone(scope.reference);
  const targets = [...current.all_differences, ...current.benefits, ...current.costs].flatMap(row => row.supporting_refs).map(row => row.drill);
  if (rec.completion_scope && rec.completion_scope.drill) targets.push(rec.completion_scope.drill);
  for (const target of targets) {
    target.comparison_mode = scope.comparison_mode; target.resource_view = scope.resource_view;
    target.range_start = scope.range_start; target.range_end = scope.range_end;
    if (scope.comparison_mode === 'candidates') target.reference_candidate_ref = scope.reference.candidate_ref;
    else delete target.reference_candidate_ref;
  }
  return value;
}
function expand(node) { if (!node || typeof node !== 'object') return node; if (typeof node.type === 'function') return expand(node.type({ ...node.props, children: node.children })); return { ...node, children: node.children.map(expand) }; }
function nodes(node) { return !node || typeof node !== 'object' ? [] : [node, ...node.children.flatMap(nodes)]; }
function text(node) { return node == null ? '' : typeof node !== 'object' ? String(node) : node.children.map(text).join(' '); }
function visibleText(node) { if (node == null || typeof node !== 'object') return node == null ? '' : String(node); return node.type === 'details' && !node.props.open ? visibleText(node.children.find(child => child && child.type === 'summary')) : node.children.map(visibleText).join(' '); }
const D = getBaseMod('RunDecisionComparison.jsx').default, MetricsMod = getBaseMod('RunDecisionMetrics.jsx'), API = getBaseMod('RunDecisionAPI.js').default;
const comparisonCode = built.outputs.find(output => output.path === 'RunDecisionComparison.jsx').code;
// Component-ownership renders answer the Workspace's own reads on its RunDecisionAPI object (a deviation from fetch-level stubs for synchronous renders);
// the HTTP path, envelope and snapshot binding of decisionSummary/decision/resourceWorkspace are covered by transportContracts.
function comparisonWindow(reads, extraStubs = {}, react = React) {
  const ctx = createSandbox({ react, stubs: { ...extraStubs, 'RunDecisionAPI.js': { ...API, ...reads } } });
  vm.runInContext(comparisonCode, ctx, { filename: 'RunDecisionComparison.jsx' });
  return ctx.__wbRuntime.getModule('RunDecisionComparison.jsx').default;
}
const comparisonWorkspace = (reads, extraStubs) => comparisonWindow(reads, extraStubs).Workspace;
// The single production mount (SchedulingWorkspace) always passes these props.
const workspaceDefaults = { onNavigate: () => {}, renderAdoption: () => null, renderTrial: () => null, runHistoryReturn: { view: 'analysis', context: {} } };
// The resource workspace answer carries the embedded resource read and its effective filters inside data.
function resourceWorkspaceFixture(value, saved = {}) {
  return { ...value, data: { ...value.data, resource_query: API.resourceFilters(API.savedResourceView(API.resourceFilters(saved), value.data.scope.resource_refs, value.data.scope)),
    resource_result: { ok: false, committed: false, status: 409, error: { code: 'snapshot_stale', message: '资源快照已变化，请刷新资源影响。', fields: [], retryable: false, request_ref: '1'.repeat(32) } } } };
}
async function withRoute(pattern, value, fn) {
  const prev = { ...routes };
  for (const key of Object.keys(routes)) delete routes[key];
  routes[pattern] = () => value;
  try { return await fn(); }
  finally { for (const key of Object.keys(routes)) delete routes[key]; Object.assign(routes, prev); }
}
const readDecision = (value, ref, q) => withRoute(DECISION, value, () => API.decision(ref, q).then(r => clone(r.data)));
const readDecisionSummary = (value, ref, q) => withRoute(DECISION + '/summary', value, () => API.decisionSummary(ref, q).then(r => clone(r.data)));
const readCompletionBatches = (value, ref, q) => withRoute(DECISION + '/completion-batches', value, () => API.completionBatches(ref, API.completionScope(ref, q)).then(r => clone(r.data)));
const readProcess = (value, ref, q) => withRoute(DECISION + '/process', value, () => API.process(ref, API.processScope(ref, q)).then(r => clone(r.data)));
const readDetails = (value, ref, q, section) => withRoute(DECISION + '/' + section, value, () => API.decisionDetails(ref, API.detailScope(ref, q, section), section).then(r => clone(r.data)));
const readReferenceWorkspace = (value, ref, q) => withRoute(DECISION + '/reference-workspace', value, () => API.referenceWorkspace(ref, q).then(r => clone(r.data)));
const readBaseline = (value, ws) => withRoute('GET /api/workbench/v1/scheduling/candidates/*/baseline', value, () => BaselineAPI.read(ws).then(r => clone(r.data)));
const query = { selected_candidate_ref: third, reference_candidate_ref: first, range_start, range_end };
const table = expand(h(D.CandidateTable, { data, selectedRef: third, referenceRef: first, onSelect: row => writes.push(row.candidate_ref), onReference: row => writes.push(row.candidate_ref), busy: false }));
assert.equal(nodes(table).filter(node => node.props['data-decision-candidate']).length, 3, '全部候选始终进入真实方案卡片');
assert.equal(nodes(table).filter(node => node.props.className === 'rd-candidate-choice' && node.props['aria-pressed']).length, 1);
assert(!text(table).includes('正在查看') && !nodes(table).some(node => node.type === 'candidate-status'), '选中由aria与外框表达，完成候选卡省去重复成功状态');
const baselineCard = nodes(table).find(node => node.props['data-decision-candidate'] === first);
assert(text(baselineCard).includes('对照'));
const partialData = clone(data), longReason = '部分批次的全链安排或交期资料缺失，已知小计列出当前可核对的交付结果。';
partialData.candidates.forEach(candidate => { for (const [key, subtotal] of [['overdue_count', 1], ['total_tardiness_hours', 11.61]]) {
  candidate.metrics[key] = { ...candidate.metrics[key], value: null, state: 'partial', known_subtotal: subtotal, known_count: 9, unknown_count: 1, total_count: 10, reason: { code: 'delivery_incomplete', message: longReason } };
  candidate.deltas[key] = { value: null, state: 'unavailable', direction: 'neutral', reference_value: null, selected_value: null };
} });
const partialTable = expand(h(D.CandidateTable, { data: partialData, selectedRef: third, referenceRef: first, onSelect: () => {}, onReference: () => {}, busy: false }));
const partialVisible = visibleText(partialTable).replace(/\s+/g, ' ');
assert(partialVisible.includes('1 批待确认') && partialVisible.includes('已知拖期 11.61 小时'), '常用行保留实际待确认批次与有单位的已知交付小计');
const partialCard = nodes(partialTable).find(node => node.props['data-decision-candidate'] === third);
assert.equal(visibleText(partialCard).split('1 批待确认').length - 1, 1, '同卡只提示一次未知交付范围');
for (const [key, expected] of [['overdue_count', '1 批'], ['total_tardiness_hours', '11.61 小时']]) {
  const field = nodes(partialCard).find(node => node.props['data-card-metric'] === key);
  assert.equal(text(nodes(field).find(node => node.type === 'strong')).trim(), expected, '已知小计作为主值并保留单位：' + key);
}
const zeroAndUnknown = clone(partialData);
for (const key of ['overdue_count', 'total_tardiness_hours']) {
  zeroAndUnknown.candidates[0].metrics[key] = { ...zeroAndUnknown.candidates[0].metrics[key], value: null, known_count: 0, unknown_count: 10, known_subtotal: 0, state: 'unavailable' };
  zeroAndUnknown.candidates[1].metrics[key] = { ...zeroAndUnknown.candidates[1].metrics[key], value: 0, known_count: 10, unknown_count: 0, known_subtotal: 0, state: 'complete' };
}
const zeroCards = expand(h(D.CandidateTable, { data: zeroAndUnknown, selectedRef: third, referenceRef: first, onSelect: () => {}, onReference: () => {}, busy: false }));
const unknownCard = nodes(zeroCards).find(node => node.props['data-decision-candidate'] === first), actualZeroCard = nodes(zeroCards).find(node => node.props['data-decision-candidate'] === recommended);
assert(nodes(unknownCard).filter(node => node.props['data-card-metric']).every(node => text(nodes(node).find(field => field.type === 'strong')).trim() === '未知'), '没有已知对象时保存小计0继续显示未知');
assert(!visibleText(unknownCard).includes('已知超期') && !visibleText(unknownCard).includes('已知拖期'));
assert.deepEqual(nodes(actualZeroCard).filter(node => node.props['data-card-metric']).map(node => text(nodes(node).find(field => field.type === 'strong')).trim()), ['0 批', '0 小时'], '真实完整零值保留零与单位');
assert(partialVisible.includes(Terms.missing_arrangements(0, 1)), '缺料未安排仍由共同工序摘要展示');
const partialFacts = expand(h(D.CandidateFacts, { data: partialData, candidate: partialData.candidates[2] }));
assert(!partialVisible.includes(longReason) && text(partialFacts).includes(longReason), '完整缺项理由在当前候选全宽原生依据中保留');
assert.equal(nodes(partialTable).filter(node => node.type === 'details').length, 0, '方案卡片只承载候选身份与共同核心事实');
const fullMetrics = expand(h(D.Details, { data: partialData, selectedRef: third })); assert(text(fullMetrics).includes(longReason) && !visibleText(fullMetrics).includes(longReason), '原全部指标矩阵保留可展开完整依据，默认省略长原因');
const Recommendation = RecommendationMod.Panel, recommendedLabel = data.candidates.find(candidate => candidate.candidate_ref === recommended).label;
const recommendation = expand(h(Recommendation, { data, onSelect: row => writes.push(row.candidate_ref), onSupport: () => {} }));
assert(text(recommendation).includes(recommendedLabel), '查看第三候选仍展示保存的推荐');
assert(text(recommendation).includes('共同优化') && text(recommendation).includes('未安排工序'), '推荐详情展示保存的共同优化选择依据');
nodes(recommendation).find(node => node.type === 'button' && node.props['aria-label'] === '查看推荐方案：' + recommendedLabel).props.onClick();
assert.equal(writes.at(-1), recommended);
const catalogReturn = { view: 'analysis', context: { source: 'run_history', history_topic: 'run_catalog', history_query: { accepted_from: '2026-10-01', accepted_to: '2026-10-14', state: 'complete', sort: 'accepted_at', order: 'asc', page: 2, size: 20 } } };
const original = { run_ref: runRef, candidate_ref: third, selected_batch_ref: 'e'.repeat(48), return_to: catalogReturn, range_start, range_end, reference_candidate_ref: first };
const runHistoryReturn = { view: 'analysis', context: { source: 'run_history', history_topic: 'run_catalog', history_query: catalogReturn.context.history_query } };
const workspace = expand(h(comparisonWorkspace({ decisionSummary: () => payload }), { ...workspaceDefaults, initialContext: original, runHistoryReturn, onNavigate: (page, context) => navigation.push({ page, context }), renderAdoption: (ref, metadata) => h('adoption', { candidateRef: ref, ...metadata }) }));
const workspaceRemembered = remembered.at(-1);
baseStubs['RunDecisionResources.jsx'] = { Pane: 'resource-pane' }; baseCtx.__wbRuntime.setStub('RunDecisionResources.jsx', baseStubs['RunDecisionResources.jsx']);
const resourceEntry = expand(h(comparisonWorkspace({ resourceWorkspace: (reference, q, saved) => resourceWorkspaceFixture(summaryPayload, saved) }), { ...workspaceDefaults, initialContext: { ...original, comparison_tab: 'resources', resource_kind: 'operator', resource_ref: '0'.repeat(48) } }));
assert.equal(nodes(resourceEntry).find(node => node.type === 'resource-pane').props.query.resource_kind, 'operator', '显式分析入口消费公有资源种类');
assert.equal(nodes(resourceEntry).find(node => node.type === 'resource-pane').props.query.resource_ref, '0'.repeat(48), '显式分析入口消费公有资源身份');
assert.equal(nodes(workspace).filter(node => node.props['data-decision-candidate']).length, 3, '默认展示全部候选卡片');
assert.equal(nodes(workspace).find(node => node.type === 'detail-pane').props.section, 'delivery', '默认阅读当前交期与未排');
assert.equal(nodes(workspace).filter(node => node.type === 'table' && node.props['aria-label'] === '全部候选详细指标比较').length, 0, '全部指标表按需打开');
assert.deepEqual(nodes(workspace).filter(node => node.props.className === 'rd-run-coverage').map(node => text(node).replace(/\s+/g, ' ')), ['共保存 3 个候选方案'], '本次候选数只在共同范围栏展示一次');
const gantt = nodes(workspace).find(node => node.type === 'button' && text(node) === '看甘特');
gantt.props.onClick();
const target = navigation.at(-1);
assert.equal(target.page, 'gantt'); assert.equal(target.context.candidate_ref, third); assert.equal(target.context.reference_candidate_ref, first);
assert.equal(target.context.return_to.view, 'analysis');
assert.deepEqual(clone(target.context.return_to.context), clone(workspaceRemembered), '甘特返回链接是方案对比当前状态：基准、查看候选、时间窗和来源');
assert.equal(target.context.return_to.context.range_start, range_start); assert.deepEqual(clone(target.context.return_to.context.return_to), catalogReturn, '方案对比自己的返回链接（排产记录列表）原样接在返回链上');
assert.equal(target.context.return_to.context.selected_batch_ref, original.selected_batch_ref, '返回同一批次阅读锚');
assert.equal(nodes(workspace).find(node => node.type === 'adoption').props.candidateRef, third, '采用入口对应当前查看候选');
assert.deepEqual(clone(nodes(workspace).find(node => node.type === 'adoption').props.candidateDisplay), { candidate_ref: third, label: candidates[2].label, batch_count: 1, operation_count: 1 }, '采用名称、候选身份与计算范围来自同份共同选择资料');
const batchRef = 'e'.repeat(48), operationRef = 'f'.repeat(48), resourceRef = '0'.repeat(48), planRef = '1'.repeat(48);
const rowRef = '2'.repeat(48), secondSegmentRef = '3'.repeat(48), otherRowRef = '4'.repeat(48), missingOperationRef = '5'.repeat(48);
const candidateBaseline = clone(data.baseline);
const officialBaseline = { kind: 'admission_official', candidate_ref: null, baseline_ref: planRef, plan_ref: planRef, version: 7,
  label: '受理时正式计划 v7', state: 'available', source_candidate_ref: recommended, source_run_ref: first };
function comparisonScope(query = {}) {
  const formal = query.comparison_mode === 'admission_official';
  return { ...clone(data.scope), selected_candidate_ref: query.selected_candidate_ref || third,
    comparison_mode: formal ? 'admission_official' : 'candidates',
    reference: formal ? { kind: 'admission_official', baseline_ref: planRef } : { kind: 'candidate', candidate_ref: query.reference_candidate_ref || first },
    range_start: query.range_start || range_start, range_end: query.range_end || range_end };
}
function detailsFixture(section, query = {}) {
  const formal = query.comparison_mode === 'admission_official', scope = comparisonScope(query);
  const drill = { run_ref: runRef, candidate_ref: scope.selected_candidate_ref, comparison_mode: scope.comparison_mode,
    ...(formal ? {} : { reference_candidate_ref: scope.reference.candidate_ref }), range_start: scope.range_start, range_end: scope.range_end, batch_ref: batchRef, operation_ref: operationRef };
  const standardEffort = { basis: 'archived_operation_standard', setup_standard_hours: 0.5, unit_standard_hours: 0.5, standard_total_hours: 2, target_quantity: 3, remaining_quantity: 3, state: 'complete', reason: null };
  const sideEffort = evidence_source => ({ source: 'internal', quantity_basis: 'batch', target_quantity: 3, execution_target_quantity: 3, execution_quantity_basis: 'batch', remaining_quantity: 3,
    setup_standard_hours: 0.5, processing_standard_hours: 1.5, required_standard_hours: 2, setup_state: 'pending', requirement_role: 'new_schedule', allocation_state: 'new_schedule',
    external_cycle_days: null, external_group_id: null, external_merge_mode: null, effort_basis: 'runtime_requirement_v1', evidence_source, state: 'complete', data_gaps: [], standard: clone(standardEffort) });
  return { ...clone(payload), data: { run_ref: runRef, scope, baseline: formal ? clone(officialBaseline) : clone(candidateBaseline),
    candidate: { candidate_ref: scope.selected_candidate_ref, label: '均衡候选' },
    filters: { section, batch_ref: query.batch_ref || null, resource_ref: section === 'operations' ? query.resource_ref || null : null,
      change_kind: query.change_kind || 'all', sort: query.sort || (section === 'batches' ? 'worsened' : 'sequence'), order: query.order || (section === 'batches' ? 'desc' : 'asc') },
    filter_options: { batches: [{ ref: batchRef, label: 'B-001' }], resources: section === 'operations' ? [{ ref: resourceRef, label: '车床', kind: 'machine' }] : [] },
    items: [{ batch_ref: batchRef, operation_ref: operationRef, before: { row_ref: otherRowRef }, after: { row_ref: rowRef }, change_kinds: ['moved'],
      ...(section === 'operations' ? { effort: clone(standardEffort), runtime_effort: {
        before: sideEffort(formal ? { kind: 'run', run_ref: 'e'.repeat(48), candidate_ref: 'f'.repeat(48), plan_ref: planRef, version: 7 } : { kind: 'run', run_ref: runRef, candidate_ref: scope.reference.candidate_ref }),
        after: sideEffort({ kind: 'run', run_ref: runRef, candidate_ref: scope.selected_candidate_ref }) } } : {}),
      drill: { selected: drill, reference: formal ? { ...drill, reference_view: true, plan_ref: planRef } : { ...drill, candidate_ref: first } } }],
    page: { number: query.page || 1, size: query.size || 20, total: 21, pages: Math.max(1, Math.ceil(21 / (query.size || 20))), has_more: (query.page || 1) === 1 },
    summary: { operation_changes: { changed_operation_count: { ...metric, member_unit: 'operation' }, machine_change_count: { ...metric, member_unit: 'operation' } },
      before: { state: 'complete', batch_count: 1, complete_batch_count: 1, closed_out_batch_count: 0, completed_actual_batch_count: 0, deferred_batch_count: 0, overdue_count: 0, total_tardiness_hours: 0, known_due_count: 1, unknown_due_count: 0, due_eligible_count: 1, excluded_due_count: 0, invalid_due_count: 0 },
      after: { state: 'complete', batch_count: 1, complete_batch_count: 1, closed_out_batch_count: 0, completed_actual_batch_count: 0, deferred_batch_count: 0, overdue_count: 0, total_tardiness_hours: 0, known_due_count: 1, unknown_due_count: 0, due_eligible_count: 1, excluded_due_count: 0, invalid_due_count: 0 },
      common_completed_batch_count: 1, common_delivery: { before: {}, after: {}, delay_delta_hours: 0, overdue_delta_count: 0 } },
    metric_version: 'decision-delivery-v2' } };
}
function referenceFixture(query = {}) {
  return { ...clone(payload), data: { plan_ref: planRef, candidate: { candidate_ref: third, run_ref: runRef, label: officialBaseline.label,
    status: 'completed' }, reference: { ...officialBaseline },
    scope: { resource_view: query.resource_view || 'selected_batches' }, tasks: [], task_count: 0, candidate_task_count: 0, unplanned_operations: [], unplanned_operation_count: 0,
    gantt_graph: { state: 'unavailable', reason: 'No captured process order', scope: 'full_candidate', nodes: [], critical_task_refs: [], critical_edges: [] },
    batch_ref: query.batch_ref || null, time_scope: { range_start: query.range_start || null, range_end: query.range_end || null,
      interval: 'half_open_overlap', time_basis: 'factory_local', unplanned_policy: 'included_without_time_interval' } } };
}
async function detailContracts() {
  assert.deepEqual(await readDecision(payload, runRef, query), clone(data));
  assert.throws(() => API.scope('invalid-run', query), /排产记录/);
  assert.throws(() => API.scope(runRef, { ...query, range_end: undefined }), /开始和结束时间/);
  const batchQuery = { ...query, batch_ref: batchRef, change_kind: 'later', sort: 'delay_delta_hours', order: 'asc', page: 2, size: 50, snapshot_ref: snapshot };
  const batchPayload = detailsFixture('batches', batchQuery), readBatch = value => readDetails(value, runRef, batchQuery, 'batches');
  assert.deepEqual(await readBatch(batchPayload), clone(batchPayload.data));
  assert.throws(() => API.detailScope(runRef, {}, 'batches'), /候选|方案/, '明细必须显式选择候选');
  for (const paging of [{ page: 0 }, { size: 10 }]) assert.throws(() => API.detailScope(runRef, { ...query, ...paging }, 'operations'), /20|页码/);
  const operationQuery = { ...query, resource_ref: resourceRef, change_kind: 'machine_changed', sort: 'end_delta_hours', order: 'desc' };
  const operations = detailsFixture('operations', operationQuery);
  assert.deepEqual(await readDetails(operations, runRef, operationQuery, 'operations'), clone(operations.data));
  const formalQuery = { comparison_mode: 'admission_official', selected_candidate_ref: third, range_start, range_end };
  const formal = detailsFixture('operations', formalQuery), readFormal = value => readDetails(value, runRef, formalQuery, 'operations');
  assert.deepEqual(await readFormal(formal), clone(formal.data));
  assert.throws(() => API.scope(runRef, { ...formalQuery, reference_candidate_ref: first }), /正式|基准/);
  const absent = clone(formal); absent.data.scope.reference = { kind: 'admission_official', baseline_ref: null }; absent.data.scope.reference_state = 'absent';
  absent.data.baseline = { ...officialBaseline, baseline_ref: null, plan_ref: null, version: null, state: 'absent', source_candidate_ref: null, source_run_ref: null };
  absent.data.items[0].before = null; absent.data.items[0].start_delta_hours = null; absent.data.items[0].end_delta_hours = null; absent.data.items[0].drill.reference = null;
  assert.equal((await readFormal(absent)).items[0].after.row_ref, rowRef, '无正式归档仍查看所选方案保存的安排');
  const overview = { ...clone(payload), data: { ...clone(data), scope: comparisonScope(formalQuery), baseline: clone(officialBaseline) } };
  bindRecommendationScope(overview);
  assert.equal((await readDecision(overview, runRef, formalQuery)).scope.reference.kind, 'admission_official');
}
async function referenceContracts() {
  const q = { comparison_mode: 'admission_official', selected_candidate_ref: third, plan_ref: planRef, batch_ref: batchRef, range_start, range_end, snapshot_ref: snapshot };
  const value = referenceFixture(q), read = result => readReferenceWorkspace(result, runRef, q);
  const referenceRead = await read(value);
  assert.deepEqual(referenceRead, clone(value.data));
  assert.equal(referenceRead.candidate.candidate_ref, third); assert.equal(referenceRead.reference.source_candidate_ref, recommended, '导航候选身份和正式归档来源分别保存');
  {
    const dueCases = [
      { due_date: '2026-10-16', due_state: 'specified', due_issue: null },
      { due_date: null, due_state: 'invalid', due_issue: 'due_date_missing' },
      { due_date: null, due_state: 'invalid', due_issue: 'due_date_invalid' },
      { due_date: '9999-12-31', due_state: 'unspecified', due_issue: null }
    ];
    const officialDetail = JSON.parse(fs.readFileSync(path.join(__dirname, '../gantt/fixtures/admission_official_detail.json'), 'utf8'));
    const prepWorkspace = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/decision_preparation_workspace.json'), 'utf8')).payload.data;
    const baseTask = { ...officialDetail.data.tasks[0], process_type_ref: prepWorkspace.tasks[0].process_type_ref, process_type_label: prepWorkspace.tasks[0].process_type_label };
    const baseUnplanned = prepWorkspace.unplanned_operations[0];
    const withRows = clone(value);
    withRows.data.tasks = dueCases.map((item, index) => ({ ...clone(baseTask), plan_ref: planRef, batch_ref: batchRef, operation_ref: (index + 1).toString(16).padStart(48, '0'), row_ref: (index + 11).toString(16).padStart(48, '0'), task_ref: (index + 21).toString(16).padStart(48, '0'), ...item }));
    withRows.data.unplanned_operations = dueCases.map((item, index) => ({ ...clone(baseUnplanned), batch_ref: batchRef, operation_ref: (index + 31).toString(16).padStart(48, '0'), ...item }));
    withRows.data.task_count = withRows.data.candidate_task_count = withRows.data.tasks.length;
    withRows.data.unplanned_operation_count = withRows.data.unplanned_operations.length;
    assert.deepEqual(await read(withRows), clone(withRows.data), '正式参考详情接受四种交期状态的已排与未排工序');
  }
  {
    const fixture = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/decision_candidate_baseline.json'), 'utf8')), { baseline, workspace } = fixture;
    const saved = clone(baseline), checkBaseline = result => readBaseline(result, workspace);
    assert.deepEqual(await checkBaseline(baseline), clone(baseline.data), '真实HTTP200原安排对照接受保存工种字段');
    assert(baseline.data.comparisons.some(row => row.process_type_ref && row.process_type_label), '实际响应包含保存工种身份与名称');
    for (const dueCase of [
      { due_date: '2026-10-16', due_state: 'specified', due_issue: null },
      { due_date: null, due_state: 'invalid', due_issue: 'due_date_missing' },
      { due_date: null, due_state: 'invalid', due_issue: 'due_date_invalid' },
      { due_date: '9999-12-31', due_state: 'unspecified', due_issue: null }
    ]) {
      const pairedBaseline = clone(baseline), pairedWorkspace = clone(workspace);
      pairedBaseline.data.comparisons.forEach(row => Object.assign(row, dueCase));
      pairedWorkspace.tasks.forEach(row => Object.assign(row, dueCase));
      assert.deepEqual(await readBaseline(pairedBaseline, pairedWorkspace), clone(pairedBaseline.data), '原安排对照接受交期状态：' + dueCase.due_state + '/' + dueCase.due_issue);
    }
    const unknown = clone(baseline); unknown.data.comparisons.forEach(row => { row.process_type_ref = null; row.process_type_label = null; });
    assert.deepEqual(await checkBaseline(unknown), clone(unknown.data), '历史工种缺项保持null可读');
    assert.deepEqual(clone(baseline), saved, '原安排校验保持真实DTO原值');
    console.log('actual saved candidate baseline: typed and unknown process-type fields passed');
  }
}
async function recommendationContracts() {
  const read = value => readDecision(value, runRef, query);
  const readSummary = value => readDecisionSummary(value, runRef, query), savedSummary = clone(summaryPayload);
  assert.deepEqual(await readSummary(summaryPayload), clone(summaryPayload.data), '首屏读取轻量core指标摘要与保存推荐');
  assert.deepEqual(clone(summaryPayload), savedSummary, '摘要读取保留候选原数、范围、推荐和导出快照');
  const unselectedSummary = clone(summaryPayload);
  unselectedSummary.data.candidates = [];
  unselectedSummary.data.scope.selected_candidate_ref = null;
  unselectedSummary.data.scope.reference_state = 'selection_required';
  unselectedSummary.data.scope.reference = { kind: 'candidate', candidate_ref: null };
  unselectedSummary.data.baseline = { kind: 'candidate', candidate_ref: null, label: null, state: 'selection_required', metrics: {}, coverage: { schedulable: { state: 'unavailable' } } };
  unselectedSummary.data.selection_basis = { primary_objective: null, target_objectives: [],
    selected_candidate_ref: null, objective_winners: {}, objective_winner_reasons: {}, objective_field_order: {}, selected_score: [], reason_code: null,
    scoring_scope: null, evidence_state: 'unavailable', explanation: { headline: '本次排产尚未保存推荐方案。', entries: [], issues: [] } };
  unselectedSummary.data.recommendation = { ...unselectedSummary.data.recommendation, state: 'unavailable', candidate_ref: null, viewed_candidate_ref: null,
    recommendation_type: null, completion_scope: null, axes: { ...unselectedSummary.data.recommendation.axes, algorithm: { state: 'unavailable', reason_code: null, evidence_state: 'unavailable' } },
    current_comparison: { state: 'selection_required', candidate_ref: null, viewed_candidate_ref: null, reference: { kind: 'candidate', candidate_ref: null }, benefits: [], costs: [], all_differences: [], common_completed_delivery: null } };
  assert.deepEqual(await readDecisionSummary(unselectedSummary, runRef, { range_start, range_end }), clone(unselectedSummary.data), '未产出候选的运行摘要按缺省范围原样读取空selection_basis');
  const statusCtx = createSandbox();
  const statusMod = runFiles(statusCtx, ['RunCandidateControls.jsx', 'RunDecisionRecommendation.jsx']);
  const unselectedPanel = expand(h(statusMod('RunDecisionRecommendation.jsx').Panel, { data: unselectedSummary.data, onSelect: () => {}, onSupport: () => {} }));
  assert(visibleText(unselectedPanel).includes('本次排产暂无推荐方案') && text(unselectedPanel).includes('共同优化的推荐规则与数值') && !text(unselectedPanel).includes('推荐评分范围'), '未产出候选时推荐面板与依据渲染不读取空scoring_scope');
  const status = expand(h(statusMod('RunCandidateControls.jsx').Status, { candidate: data.candidates[0] }));
  assert.equal(Terms.candidate_statuses.partial, Terms.delivery_completion_states.incomplete, 'partial候选沿共同工序安排状态表达');
  assert(nodes(status).some(node => node.props['data-candidate-status'] === data.candidates[0].status), '工序未排齐绑定派生状态');
  assert(text(status).includes(Terms.candidate_statuses.partial));
  for (const kind of ['complete', 'schedulable_scope', 'partial']) {
    const value = clone(data); value.recommendation.recommendation_type = kind;
    const tree = expand(h(Recommendation, { data: value, onSelect: () => {}, onSupport: () => {} }));
    assert.equal(tree.props['data-recommendation-type'], kind); assert(visibleText(tree).includes(value.candidates.find(candidate => candidate.candidate_ref === value.recommendation.candidate_ref).label), '推荐类别和候选身份沿用后端保存结果');
    assert(!visibleText(tree).includes('建议采用'), '算法推荐标题与当前采用预检分别表达');
  }
  // The comparison page mounts only the compact panel: one summary line, with tradeoffs and evidence inside 推荐详情.
  const tree = expand(h(Recommendation, { data, onSelect: () => {}, onSupport: () => {} })), full = text(tree), shown = visibleText(tree), compact = tree, compactShown = shown;
  assert(compactShown.includes('本次建议') && compactShown.includes(data.baseline.label) && compactShown.includes(data.recommendation.current_comparison.benefits[0].label) && compactShown.includes(data.recommendation.current_comparison.costs[0].label), '顶区固定推荐与当前真实收益、代价分别显示');
  assert(compactShown.includes(basis.explanation.headline), '推荐主文使用保存的推荐主因，完整目标、容差和原数继续保留');
  assert(!compactShown.includes('主要收益') && text(compact).includes('主要收益') && text(compact).includes('主要代价'), '紧凑入口仍在原生详情内保留全部当前取舍');
  const summaryData = clone(data);
  summaryData.difference_summary = { scope: 'full_admission', items: ['overdue_count', 'total_tardiness_hours', 'makespan_hours'].map((key, index) => ({ ...definitions.find(row => row.key === key), value: [0, null, 0.00009][index], state: index === 1 ? 'unavailable' : 'comparable', direction: ['equal', 'neutral', 'worse'][index], reference_value: [2, null, 12][index], selected_value: [2, null, 12.00009][index], reference_coverage: { ...metric, member_unit: memberUnitFor(key) }, selected_coverage: { ...metric, member_unit: memberUnitFor(key) } })) };
  const summarySaved = clone(summaryData), summary = expand(h(D.DifferenceSummary, { data: summaryData }));
  const zero = nodes(summary).find(row => row.props['data-summary-metric'] === 'overdue_count'), unknown = nodes(summary).find(row => row.props['data-summary-metric'] === 'total_tardiness_hours'), tiny = nodes(summary).find(row => row.props['data-summary-metric'] === 'makespan_hours');
  assert(zero.props.className.endsWith('rd-equal') && visibleText(zero).includes('持平'), '真实零差值保持中性');
  assert(visibleText(unknown).includes('待确认') && !visibleText(unknown).includes('0 小时'), '完整未知值不补零');
  assert(visibleText(tiny).replace(/\s+/g, '').includes('+<0.001小时') && nodes(tiny).some(row => row.props.title === '0.00009'), '微小真实差值保留方向、量级与完整原值');
  assert.deepEqual(clone(summaryData), summarySaved, '三项摘要直接消费DTO，不重算指标');
  for (const tab of ['delivery', 'differences']) {
    const page = expand(h(comparisonWorkspace({ decisionSummary: () => ({ ...payload, data: summaryData }) }), { ...workspaceDefaults, initialContext: { run_ref: runRef, candidate_ref: third, reference_candidate_ref: first, range_start, range_end, comparison_tab: tab } }));
    assert.equal(nodes(page).filter(node => node.props.className === 'rd-difference-summary').length, tab === 'differences' ? 1 : 0, '三项差异只在差异页出现：' + tab);
  }
  assert.equal(nodes(tree).filter(row => row.props['data-recommendation-metric']).length, 6, '首屏采用后端最多3+3主要条目');
  assert.equal(nodes(tree).filter(row => row.props['data-recommendation-difference']).length, definitions.length, '原生展开保留全部差值');
  assert(full.includes('共同优化') && full.includes('未安排工序') && full.includes('所选范围缺少完整评分分量。'), '推荐详情保留保存的选择依据与缺项说明');
  const floatingBasis = clone(basis), floatingEntry = floatingBasis.explanation.entries.find(row => row.key === 'score_total_tardiness_hours');
  floatingEntry.selected_value = 17.24000000000001;
  const floatingSaved = clone(floatingBasis), floatingTree = expand(h(RecommendationMod.SelectionEvidence, { basis: floatingBasis, data }));
  const floatingField = nodes(floatingTree).find(row => row.props['data-selection-evidence'] === 'score_total_tardiness_hours');
  assert(text(floatingField).replace(/\s+/g, ' ').includes('本项值 17.24 小时') && !text(floatingField).includes('17.24000000000001'), '真实浮点尾差按共同格式显示');
  assert(nodes(floatingField).some(row => row.props.title === '17.24000000000001'), '原保存数值仍可悬停核对');
  assert.deepEqual(clone(floatingBasis), floatingSaved, '显示格式保留DTO原值');
  assert(!shown.includes('所选范围缺少完整评分分量。'), '长选择缺项位于原生展开中');
  assert(shown.includes(basis.explanation.headline) && full.includes(basis.explanation.headline), '默认推荐区保留唯一真实选择主因，展开继续完整保存依据');
  const recommendationCause = tree.children.find(row => row && row.props && row.props.className === 'rd-recommend-cause');
  assert.equal(text(recommendationCause), basis.explanation.headline, '原推荐主因逐字保留在全宽独立正文，未截断或页面重算');
  const comparisonTitles = nodes(tree).filter(row => row.props.className === 'rd-tradeoffs-title');
  assert.equal(comparisonTitles.length, 1); assert.equal(text(comparisonTitles[0]).replace(/\s+/g, ''), '当前比较：推荐方案相对' + data.baseline.label, '收益与代价共用一个真实当前基准标题');
  assert(!nodes(tree).some(row => row.props.className === 'rd-tradeoff-reference'), '两个取舍栏保留各自标题，比较对象不逐栏重复');
  assert(full.includes('两侧计入的工序不同，新安排准备标准工时减少 1 小时。推荐方案未安排工序及已保存的工时见明细。') && full.includes('两侧计入的工序不同，工时按各自范围汇总。') && !nodes(tree).filter(row => row.props['data-recommendation-metric']).some(row => row.props['data-recommendation-metric'] === 'scheduled_setup_hours'), '计入工序不同的准备工时差按定稿说明保留在中性完整差值中');
  const partial = clone(data); partial.recommendation.recommendation_type = 'partial'; partial.recommendation.completion_scope.unplanned_operation_count = 2; partial.recommendation.completion_scope.unknown_batch_count = 1;
  const partialShown = text(expand(h(Recommendation, { data: partial, onSelect: () => {}, onSupport: () => {} }))).replace(/\s+/g, ' ');
  assert(partialShown.includes(Terms.completion_summary(partial.recommendation.completion_scope)), '部分结果推荐详情沿共同摘要明确未安排与待确认批次');
  const noDue = clone(payload), currentNoDue = noDue.data.recommendation.current_comparison;
  for (const entry of currentNoDue.all_differences.filter(row => row.scope === 'common_completed_batches')) Object.assign(entry, { value: null, reference_value: null, selected_value: null, state: 'not_applicable', direction: 'neutral', text: entry.label + '在当前范围不适用。', reason: { code: 'common_due_unspecified', message: '两份安排都已排齐工序的批次均未填写交期。' } });
  currentNoDue.benefits = currentNoDue.all_differences.filter(row => row.direction === 'better').slice(0, 3); currentNoDue.costs = currentNoDue.all_differences.filter(row => row.direction === 'worse').slice(0, 3);
  Object.assign(currentNoDue.common_completed_delivery, { state: 'not_applicable', delay_delta_hours: null, overdue_delta_count: null });
  assert.deepEqual(await read(noDue), clone(noDue.data));
  const noDueTree = expand(h(RecommendationMod.Differences, { items: currentNoDue.all_differences }));
  const noDueRow = text(nodes(noDueTree).find(row => row.props['data-recommendation-difference'] === 'overdue_count'));
  assert(noDueRow.includes('本范围不适用') && noDueRow.includes('超期批次在当前范围不适用。'), '未指定交期独立表达不适用，不转成零或未知');
  assert(nodes(noDueTree).some(row => row.type === 'p' && text(row).includes('两份安排都已排齐工序的批次均未填写交期。')), '不适用正文与共同范围的具体原因各自显示');
  assert.equal(nodes(noDueTree).filter(row => row.type === 'p' && row.props.id && row.props.id.startsWith('rd-recommend-reason-')).length, 2, '全部差值中的重复理由按实际不同原因保留一次');
  const remainingWork = clone(completionScope.remaining_work), remainingDefinitions = prepKeys.map(key => ({ key, label: key, unit: '小时', precision: 3, source: 'runtime_operation_effort', scope: 'full_admission' }));
  for (const key of prepKeys) remainingWork.metrics[key] = { ...remainingWork.metrics[key], value: null, state: 'partial', known_count: 2, unknown_count: 1, reason: { code: 'remaining_requirement_missing', message: longReason } };
  const sharedRemaining = RecommendationMod.RemainingMetrics({ work: remainingWork, definitions: remainingDefinitions, label: '剩余工时' }), remainingMetrics = nodes(sharedRemaining).filter(row => row.type === MetricsMod.Metric);
  assert.equal(remainingMetrics.length, prepKeys.length);
  remainingMetrics.forEach((row, index) => assert.strictEqual(row.props.metric, remainingWork.metrics[prepKeys[index]], '共同剩余工时表沿用原metric'));
  assert.equal(nodes(expand(sharedRemaining)).filter(row => row.type === 'p' && text(row) === longReason).length, 1, '共同剩余工时表只显示一次完整缺项原因');
  for (const [key, unit] of [['overdue_count', '批'], ['scheduled_setup_hours', '道工序'], ['machine_high_pressure_count', '台设备'], ['operator_high_pressure_count', '人'], ['makespan_hours', '项']]) {
    const definition = definitions.find(row => row.key === key), empty = { ...metric, member_unit: memberUnitFor(key), value: null, state: 'unavailable', known_count: 0, known_subtotal: 0, unknown_count: 1, total_count: 1 }, savedEmpty = clone(empty);
    for (const Component of [MetricsMod.Metric, MetricsMod.CompactValue]) {
      const shownEmpty = expand(h(Component, { metric: empty, definition })), primary = nodes(shownEmpty).find(row => row.type === 'strong');
      assert.equal(text(primary).trim(), '1 ' + unit + '待确认', '覆盖人数沿实际对象grain显示：' + key);
      assert(!visibleText(shownEmpty).includes('已知'), '没有已知对象时保存小计0只保留在资料和title中');
      assert(primary.props.title.includes('已知 0 / 1 ' + unit));
      assert(primary.props.title.includes('保存小计 0') || text(shownEmpty).replace(/\s+/g, ' ').includes('保存小计 0'), '原保存0与完整计数仍可查');
      const knownZero = expand(h(Component, { metric: { ...empty, state: 'partial', known_count: 1, total_count: 2 }, definition }));
      assert(nodes(knownZero).some(row => row.type === 'small' && text(row).startsWith('已知') && /\s0(?:\s|$)/.test(text(row))), '有已知对象的真实0小计继续显示');
    }
    assert.deepEqual(clone(empty), savedEmpty);
  }
  const original = { run_ref: runRef, candidate_ref: third, reference_candidate_ref: first, comparison_mode: 'candidates', resource_view: 'selected_batches', range_start, range_end, comparison_tab: 'delivery',
    return_to: { view: 'analysis', context: { source: 'run_history', history_topic: 'run_catalog', history_query: { state: 'complete' } } }, detail_queries: { 'completion-batches': { completion_filter: 'ordinary', open: false, page: 2, size: 50, snapshot_ref: snapshot }, 'difference-chain': { page: 2, size: 50, batch_ref: batchRef, snapshot_ref: snapshot }, resources: { page: 3, heatmap_page: 2, day_page: 4, resource_kind: 'operator', resource_ref: resourceRef, snapshot_ref: snapshot, day_snapshot_ref: 't'.repeat(32) }, preparation: { page: 2, size: 20, allocation_state: 'unplanned', snapshot_ref: snapshot }, changeovers: { event_side: 'reference', sort: 'machine_label', order: 'desc', snapshot_ref: snapshot } } };
  const links = [], main = expand(h(comparisonWorkspace({ decisionSummary: () => payload }), { ...workspaceDefaults, initialContext: original, onNavigate: (page, context) => links.push({ page, context }) }));
  const originalRemembered = clone(remembered.at(-1)), differences = nodes(main).filter(row => row.props['data-recommendation-difference']);
  const seen = new Set();
  for (const row of differences) {
    const button = nodes(row).find(node => node.type === 'button'); if (!button) continue;
    button.props.onClick(); const target = links.at(-1), pane = target.context.comparison_tab; seen.add(pane);
    assert.equal(target.page, 'analysis'); assert.equal(target.context.candidate_ref, recommended); assert.equal(target.context.reference_candidate_ref, first);
    assert.equal(target.context.range_start, range_start); assert.equal(target.context.resource_view, 'selected_batches');
    assert.equal(target.context.return_to.view, 'analysis');
    assert.deepEqual(clone(target.context.return_to.context), originalRemembered, '返回保留第三候选、基准、窗口、指标、页签、所有筛选/页码/快照');
    assert.equal(target.context.detail_queries[pane].page, 1);
    for (const query of Object.values(target.context.detail_queries)) { assert.equal(query.snapshot_ref, undefined); assert.equal(query.day_snapshot_ref, undefined, '新推荐支撑范围清除原候选各页签快照'); }
  }
  assert.deepEqual([...seen].sort(), ['changeovers', 'delivery', 'differences', 'preparation', 'resources'], '五类聚合支撑进入实际独立页签');
  const direct = clone(payload), directEntry = direct.data.recommendation.current_comparison.all_differences.find(row => row.metric_key === 'changed_operation_count');
  Object.assign(directEntry.supporting_refs[0].drill, { operation_ref: operationRef, selected_row_ref: rowRef, range_start: '2026-09-30T00:00:00', range_end: '2026-10-06T00:00:00', drill_range_adjusted: true });
  delete directEntry.supporting_refs[0].drill.comparison_tab; delete directEntry.supporting_refs[0].drill.detail_query;
  assert.deepEqual(await read(direct), clone(direct.data), '真实工序支撑复用既有准确定位与合法扩窗');
  const directPage = expand(h(comparisonWorkspace({ decisionSummary: () => direct }), { ...workspaceDefaults, initialContext: original, onNavigate: (page, context) => links.push({ page, context }) }));
  nodes(nodes(directPage).find(row => row.props['data-recommendation-difference'] === 'changed_operation_count')).find(node => node.type === 'button').props.onClick();
  assert.equal(links.at(-1).page, 'gantt'); assert.equal(links.at(-1).context.candidate_ref, recommended); assert.equal(links.at(-1).context.operation_ref, operationRef); assert.equal(links.at(-1).context.selected_row_ref, rowRef);
  assert.deepEqual(clone(links.at(-1).context.return_to.context), originalRemembered, '真实工序甘特返回原第三候选比较，保留原窗口');
  const referenceSupport = clone(direct), beforeTarget = referenceSupport.data.recommendation.current_comparison.all_differences.find(row => row.metric_key === 'changed_operation_count').supporting_refs[0];
  beforeTarget.side = 'reference'; beforeTarget.drill.candidate_ref = first;
  assert.deepEqual(await read(referenceSupport), clone(referenceSupport.data), '已移除工序支撑使用实际候选基准侧，推荐锚点仍固定');
  const referencePage = expand(h(comparisonWorkspace({ decisionSummary: () => referenceSupport }), { ...workspaceDefaults, initialContext: original, onNavigate: (page, context) => links.push({ page, context }) }));
  const beforeButton = nodes(nodes(referencePage).find(row => row.props['data-recommendation-difference'] === 'changed_operation_count')).find(node => node.type === 'button');
  assert(text(beforeButton).includes('基准')); beforeButton.props.onClick();
  assert.equal(links.at(-1).page, 'gantt'); assert.equal(links.at(-1).context.candidate_ref, first); assert.equal(links.at(-1).context.selected_candidate_ref, undefined); assert.equal(links.at(-1).context.selected_row_ref, rowRef);
  assert.deepEqual(clone(links.at(-1).context.return_to.context), originalRemembered, '基准侧定位返回原第三查看与比较范围');
  const formalSupport = bindRecommendationScope({ ...clone(referenceSupport), data: { ...clone(referenceSupport.data), scope: comparisonScope({ comparison_mode: 'admission_official' }), baseline: clone(officialBaseline) } });
  const formalBefore = formalSupport.data.recommendation.current_comparison.all_differences.find(row => row.metric_key === 'changed_operation_count').supporting_refs[0];
  Object.assign(formalBefore.drill, { candidate_ref: recommended, reference_view: true, plan_ref: planRef });
  assert.deepEqual(await readDecision(formalSupport, runRef, { comparison_mode: 'admission_official', selected_candidate_ref: third }), clone(formalSupport.data), '正式基准保留推荐锚点与真实只读计划身份');
  baseStubs['RunDecisionDetails.jsx'] = { Pane: 'detail-pane' }; baseCtx.__wbRuntime.setStub('RunDecisionDetails.jsx', baseStubs['RunDecisionDetails.jsx']);
  const supportContext = links.find(row => row.context.comparison_tab === 'differences').context;
  const supportData = bindRecommendationScope({ ...clone(payload), data: { ...clone(data), scope: { ...clone(data.scope), selected_candidate_ref: recommended } } });
  const supportPage = expand(h(comparisonWorkspace({ decisionSummary: () => supportData }), { ...workspaceDefaults, initialContext: supportContext, onNavigate: (page, context) => links.push({ page, context }) }));
  nodes(supportPage).find(node => node.type === 'detail-pane').props.onDrill({ run_ref: runRef, candidate_ref: recommended, reference_candidate_ref: first, comparison_mode: 'candidates', batch_ref: batchRef, operation_ref: operationRef, range_start, range_end });
  assert.equal(links.at(-1).page, 'gantt'); assert.deepEqual(clone(links.at(-1).context.return_to.context.return_to.context), originalRemembered, '第二层甘特完整携带返回原比较链');
  nodes(supportPage).find(node => node.type === 'button' && text(node) === '返回原比较').props.onClick();
  assert.deepEqual(clone(links.at(-1).context), originalRemembered);
}
function hooks() {
  let cursor = 0; const slots = [], effects = [];
  const same = (a, b) => a && b && a.length === b.length && a.every((value, index) => value === b[index]);
  const useMemo = (make, deps) => { const index = cursor++; if (!slots[index] || !same(slots[index].deps, deps)) slots[index] = { deps, value: make() }; return slots[index].value; };
  const useCallback = (fn, deps) => useMemo(() => fn, deps);
  const useEffect = (effect, deps) => { const index = cursor++, old = slots[index]; if (!old || !same(old.deps, deps)) { slots[index] = { deps, cleanup: old && old.cleanup }; effects.push(() => { if (slots[index].cleanup) slots[index].cleanup(); slots[index].cleanup = effect(); }); } };
  return { React: { createElement: h, Fragment: 'fragment', useId: () => 'process-chart', useMemo, useCallback, useEffect, useLayoutEffect() {},
    useRef(initial) { const index = cursor++; if (!slots[index]) slots[index] = { current: initial }; return slots[index]; },
    useState(initial) { const index = cursor++; if (!slots[index]) slots[index] = { value: typeof initial === 'function' ? initial() : initial }; return [slots[index].value, update => { slots[index].value = typeof update === 'function' ? update(slots[index].value) : update; }]; },
    useReducer(reducer, initial) { const [value, set] = this.useState(initial); return [value, action => set(old => reducer(old, action))]; } },
    render(fn) { cursor = 0; return fn(); }, flush() { while (effects.length) effects.shift()(); },
    unmount() { effects.length = 0; slots.forEach(slot => { if (slot.cleanup) { slot.cleanup(); slot.cleanup = null; } }); } };
}
function schedulingNavigationContracts() {
  const localReact = { ...React, useMemo: make => make() }, links = [], historyQuery = { state: 'complete', sort: 'accepted_at', order: 'desc', page: 2, size: 20 };
  const navCtx = createSandbox({
    react: localReact,
    stubs: {
      'ResourceControls.jsx': { ...baseStubs['ResourceControls.jsx'], Icon: 'icon' },
      'WorkbenchTerms.js': { ...Terms, candidate: '候选方案' },
      'RunJobAPI.js': {},
      'RunJobControls.jsx': { Button: 'button' },
      'RunCandidateWorkspace.jsx': 'candidate-workspace',
      'RunHistoryWorkspace.jsx': 'history-workspace',
      'PlanWorkspace.jsx': 'formal-workspace',
      'RunDecisionComparison.jsx': { Workspace: 'comparison-workspace' },
    },
  });
  const navMod = runFiles(navCtx, ['RunHistoryAPI.js', 'DecisionHistoryAPI.js', 'PlanNavigation.js', 'SchedulingWorkspace.jsx']);
  const PlanCenterWorkspace = navMod('SchedulingWorkspace.jsx').PlanCenterWorkspace;
  const onNavigate = (page, context) => links.push({ page, context }), context = { ...original, return_to: { view: 'analysis', context: { source: 'run_history', history_topic: 'run_catalog', history_query: historyQuery } } };
  const analysis = PlanCenterWorkspace({ view: 'analysis', variant: 'candidate', initialContext: context, onNavigate });
  const candidate = nodes(analysis).find(node => node.type === 'candidate-workspace'), navigation = candidate.props.navigation;
  assert(navigation, '候选分析页将唯一计划中心导航交给比较工作区');
  assert.strictEqual(candidate.props.initialContext, context); assert.strictEqual(candidate.props.onNavigate, onNavigate);
  assert.deepEqual(clone(candidate.props.runHistoryReturn), { view: 'analysis', context: { source: 'run_history', history_topic: 'run_catalog', history_query: historyQuery } }, '共同列表上下文由Scheduling生成并去掉run/candidate选择');
  assert.equal(nodes(expand(analysis)).filter(node => node.props.className === 'scheduling-navigation').length, 0, '比较页外层保留内容入口，不再创建第二个导航条');
  const navigationTree = expand(navigation), buttons = nodes(navigationTree).filter(node => node.type === 'button');
  assert.equal(nodes(navigationTree).filter(node => node.props.className === 'scheduling-navigation').length, 1);
  buttons.find(node => node.props.icon === 'files').props.onClick(); assert.deepEqual(clone(links.at(-1)), { page: 'analysis', context: {} });
  assert(!buttons.some(node => node.props.icon === 'history'), '候选外层导航的记录入口由工作区唯一返回列表承接');
  for (const view of ['gantt', 'delay']) {
    const tree = expand(PlanCenterWorkspace({ view, variant: 'candidate', initialContext: context, onNavigate })), work = nodes(tree).find(node => node.type === 'candidate-workspace');
    assert.equal(nodes(tree).filter(node => node.props.className === 'scheduling-navigation').length, 0, '候选甘特/交付页外层由工作区页头承接导航：' + view);
    assert(work.props.navigation); assert.equal(nodes(expand(work.props.navigation)).filter(node => node.props.className === 'scheduling-navigation').length, 1); assert.equal(work.props.view, view); assert.strictEqual(work.props.initialContext, context);
  }
  for (const view of ['analysis', 'gantt', 'delay']) {
    const formal = { plan_ref: planRef };
    const tree = expand(PlanCenterWorkspace({ view, variant: 'plan', initialContext: formal, onNavigate })), work = nodes(tree).find(node => node.type === 'formal-workspace');
    assert(work && work.props.navigation); assert.equal(nodes(tree).filter(node => node.props.className === 'scheduling-navigation').length, 0);
    assert.strictEqual(work.props.initialContext, formal, '正式计划分支把导航边界接受的原对象交给计划页，不拷贝');
    assert.equal(nodes(expand(work.props.navigation)).filter(node => node.props.className === 'scheduling-navigation').length, 1, '正式计划工作区继续拥有原导航：' + view);
  }
  const history = expand(PlanCenterWorkspace({ view: 'analysis', variant: 'history', initialContext: { source: 'run_history', history_query: historyQuery }, onNavigate }));
  const historyWork = nodes(history).find(node => node.type === 'history-workspace'); assert.equal(nodes(history).filter(node => node.props.className === 'scheduling-navigation').length, 0); assert(historyWork.props.navigation); assert.equal(nodes(expand(historyWork.props.navigation)).filter(node => node.props.className === 'scheduling-navigation').length, 1); assert.deepEqual(clone(historyWork.props.initialContext), historyQuery);
  // 页面记忆里的列表条件带着本次快照钉（RunHistoryWorkspace 的 remembered）；“排产记录”入口发出的返回条件不带它。
  const pinned = expand(PlanCenterWorkspace({ view: 'analysis', variant: 'history', initialContext: { source: 'run_history', history_query: { ...historyQuery, snapshot_ref: 'S'.repeat(32) } }, onNavigate }));
  nodes(expand(nodes(pinned).find(node => node.type === 'history-workspace').props.navigation)).find(node => node.type === 'button' && node.props.icon === 'history').props.onClick();
  assert.deepEqual(clone(links.at(-1)), { page: 'analysis', context: { source: 'run_history', history_topic: 'run_catalog', history_query: historyQuery } }, '返回排产记录去掉快照钉，其余列表条件原样带回');
  runFiles(navCtx, ['RunCandidateWorkspace.jsx']);
  const comparison = navMod('RunCandidateWorkspace.jsx').RunCandidateWorkspace(candidate.props);
  assert.equal(comparison.type, 'comparison-workspace'); assert.strictEqual(comparison.props.navigation, navigation, '实际候选分发器继续透传导航到比较组件');
  return { navigation, runHistoryReturn: candidate.props.runHistoryReturn };
}
function comparisonHeaderContracts({ navigation, runHistoryReturn }) {
  for (const times of [[range_start, range_end], ['2026-10-01T08:30:12.250', '2026-10-05T18:45:00'], ['2026-12-31T23:59:45.250', '2027-01-01T08:00:05']]) {
    const state = hooks(), queries = [], snapshots = [], links = [], value = bindRecommendationScope(clone(payload));
    value.data.scope.range_start = times[0]; value.data.scope.range_end = times[1]; bindRecommendationScope(value);
    const headerCtx = createSandbox({
      react: state.React,
      stubs: {
        'WorkbenchPageContext.jsx': { useSnapshot: current => snapshots.push(clone(current)) },
        'shared/session/query.js': defaultQueryStub,
        'RunDecisionAPI.js': { ...API, decisionSummary: (run, current) => { queries.push(clone(current)); return value; } },
      },
    });
    vm.runInContext(comparisonCode, headerCtx, { filename: 'RunDecisionComparison.jsx' });
    const Workspace = headerCtx.__wbRuntime.getModule('RunDecisionComparison.jsx').Workspace;
    const returnRun = { run_ref: first, range_start: '2026-09-30T00:00:00', range_end }, props = { navigation, runHistoryReturn, initialContext: { ...original, range_start: times[0], range_end: times[1], return_run_context: returnRun },
      onNavigate: (page, context) => links.push({ page, context }), renderAdoption: () => null, renderTrial: () => null };
    let tree;
    const render = () => { tree = state.render(() => expand(Workspace(props))); state.flush(); };
    render(); const untouched = clone(value), originalSnapshot = clone(snapshots.at(-1));
    const header = nodes(tree).find(node => node.props.className === 'rc-heading rd-heading scheduling-page-tools');
    assert(header); assert.equal(nodes(header).filter(node => node.props.className === 'scheduling-navigation').length, 1);
    assert(!header.children.some(node => node && typeof node === 'object' && node.children.length === 0), '工具区只承载导航和操作组，空标题容器退出布局');
    assert(nodes(tree).some(node => node.type === 'h2' && node.props.className === 'rd-page-title'), '结果页主标题保留可见的语义入口');
    const headerTools = nodes(header).find(node => node.props.className === 'rc-tools rd-header-tools'), scopeTools = nodes(headerTools).find(node => node.props.className === 'rc-tools rd-scope-tools');
    assert(headerTools && scopeTools);
    const back = nodes(headerTools).find(node => node.type === 'button' && node.props.icon === 'chevron-left'), rangeButton = nodes(tree).find(node => node.type === 'button' && node.props.icon === 'calendar-days');
    assert(back && rangeButton); assert(nodes(scopeTools).some(node => node.type === 'button' && node.props.icon === 'download')); assert(nodes(scopeTools).some(node => node.type === 'button' && node.props.icon === 'refresh-cw'));
    back.props.onClick(); assert.deepEqual(clone(links.at(-1)), clone({ page: runHistoryReturn.view, context: runHistoryReturn.context }), '页头直接使用共同列表目标，保留原筛选与列表页签');
    for (const time of times) {
      const completeTime = Format.dateTime(time, { seconds: true, fractions: true });
      assert(rangeButton.props.title.includes(completeTime) && rangeButton.props['aria-label'].includes(completeTime), '紧凑显示保留完整起止时间的可访问说明');
    }
    assert(rangeButton.props.title.includes('包含') && rangeButton.props.title.includes('不含'), '完整说明保留左闭右开边界');
    const shownRange = text(rangeButton).replace(/\s+/g, ' ').trim();
    assert.equal(shownRange, Format.compactRange(times[0], times[1]), '页面沿共同格式显示分钟，原秒与小数保留在完整说明');
    if (times[0].slice(0, 4) === times[1].slice(0, 4)) assert(!shownRange.includes(times[0].slice(0, 4)), '同年窗口沿共同格式简洁展示');
    else assert(shownRange.includes('2026') && shownRange.includes('2027'), '跨年窗口保留两个年份');
    rangeButton.props.onClick(); render();
    assert.equal(nodes(tree).find(node => node.props['aria-label'] === '资源比较时间窗开始').props.value, times[0]);
    assert.equal(nodes(tree).find(node => node.props['aria-label'] === '资源比较时间窗结束').props.value, times[1]);
    assert(queries.every(current => current.range_start === times[0] && current.range_end === times[1]), '打开紧凑时间窗保持原API查询值');
    assert.deepEqual(snapshots.at(-1), originalSnapshot); assert.deepEqual(clone(value), untouched, '页头布局与显示精简保持原导航快照和业务DTO');
  }
}
const turns = async () => { for (let i = 0; i < 8; i++) await Promise.resolve(); };
async function candidateWorkspace(context, value, loadWorkspace = () => value) {
  const state = hooks(), calls = [], recalled = [], links = [], captions = [], controls = { ...baseStubs['RunCandidateControls.jsx'], Catalog: 'catalog', Generation: 'generation', Detail: 'candidate-detail' };
  const gantt = 'candidate-gantt', ganttComponent = props => h(gantt, props); ganttComponent.TaskList = 'candidate-task-list';
  // The candidate workspace's own reads are answered on its API module objects (component ownership); their HTTP paths belong to the API contracts.
  const record = name => async (...args) => { calls.push({ name, args }); return ['workspace', 'referenceWorkspace'].includes(name) ? loadWorkspace(...args) : null; };
  const cwCtx = createSandbox({
    react: state.React,
    stubs: {
      'RunCandidateControls.jsx': controls,
      'WorkbenchReferences.jsx': { ...baseStubs['WorkbenchReferences.jsx'], WorkbenchError: 'error-box' },
      'RunCandidateGantt.jsx': ganttComponent,
      'WorkbenchControls.jsx': { usePrintLayout: () => false },
      'RunCandidateAPI.js': { ...CandidateAPI, catalog: record('catalog'), workspace: record('workspace') },
      'RunCandidateAnalysisAPI.js': { analysis: record('analysis'), adoptions: record('adoptions') },
      'RunDecisionAPI.js': { ...API, referenceWorkspace: record('referenceWorkspace') },
      'WorkbenchPageContext.jsx': { useSnapshot: current => recalled.push(current) },
      'WorkbenchCaption.jsx': { useCaption: current => captions.push(current) },
      'RunCandidateAnalysis.jsx': {},
    },
  });
  const cwMod = runFiles(cwCtx, ['shared/session/query.js', 'WorkbenchFormat.js', 'WorkbenchDatePickerModel.js', 'PointContract.js', 'PointGanttModel.js', 'GanttGraph.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunBaselineControls.jsx', 'RunCandidateGantt.jsx', 'RunCandidateWorkspace.jsx']);
  const ganttGraphMod = cwMod('GanttGraph.js');
  const createGraph = ganttGraphMod.create; let graphBuilds = 0;
  ganttGraphMod.create = graph => { graphBuilds++; return createGraph(graph); };
  ganttComponent.TaskList = cwMod('RunCandidateGantt.jsx').RunCandidateGantt.TaskList;
  cwCtx.__wbRuntime.setStub('RunCandidateGantt.jsx', ganttComponent);
  const props = { view: 'gantt', initialContext: context, onNavigate: (page, current) => links.push({ page, context: current }),
    renderAdoption: (ref, metadata) => h('adoption', { candidateRef: ref, ...metadata }), renderTrial: () => h('trial'), navigation: null, runHistoryReturn: { view: 'analysis', context: {} } };
  let tree;
  const render = async () => { for (let i = 0; i < 4; i++) { tree = state.render(() => expand(h(cwMod('RunCandidateWorkspace.jsx').RunCandidateWorkspace, props))); state.flush(); await turns(); } return tree; };
  await render();
  return { get tree() { return tree; }, get graphBuilds() { return graphBuilds; }, render, calls, recalled, links, captions, baselineSource: cwMod('RunBaselineControls.jsx').Source, chosen: nodes(tree).find(node => node.type === gantt)?.props.selected };
}
async function workspaceContracts() {
  {
    // The Workspace's own reads are answered on its RunDecisionAPI object; their HTTP path, envelope and snapshot binding are covered by transportContracts.
    const state = hooks(), reads = [], decisionReads = { ...API };
    const wsCtx1 = createSandbox({
      react: state.React,
      stubs: {
        'RunDecisionAPI.js': decisionReads,
        'RunDecisionResources.jsx': { Pane: 'resource-pane' },
        'RunDecisionDetails.jsx': { Pane: 'detail-pane' },
      },
    });
    const wsMod1 = runFiles(wsCtx1, ['shared/session/query.js', 'RunDecisionComparison.jsx']);
    const response = q => { const value = clone(summaryPayload); value.data.scope = { ...comparisonScope(q), resource_refs: { machine: [], operator: [] }, batch_count: 1, operation_count: 1 };
      value.data.baseline.candidate_ref = value.data.scope.reference.candidate_ref; return bindRecommendationScope(value); };
    const saved = { resource_kind: 'operator', pressure_threshold: 0.8, page: 2, heatmap_page: 2, snapshot_ref: 'r'.repeat(32) };
    Object.assign(decisionReads, {
      resourceWorkspace: async (run, q, leaf, signal) => { reads.push({ name: 'combined', query: clone(q), leaf: clone(leaf), signal }); return resourceWorkspaceFixture(response(q), leaf); },
      decisionSummary: async (_, q) => { reads.push({ name: 'summary', query: clone(q) }); return response(q); }
    });
    const props = { ...workspaceDefaults, initialContext: { ...original, comparison_tab: 'resources', detail_queries: { resources: saved } } };
    let tree; const render = async () => { for (let index = 0; index < 3; index++) { tree = state.render(() => expand(wsMod1('RunDecisionComparison.jsx').Workspace(props))); state.flush(); await turns(); } };
    await render(); assert.deepEqual(reads.map(row => row.name), ['combined']); assert.deepEqual(reads[0].leaf, saved);
    const pane = nodes(tree).find(row => row.type === 'resource-pane'); assert.equal(pane.props.result.data.resource_result.ok, false);
    assert.equal(nodes(tree).filter(row => row.props['data-decision-candidate']).length, 3, '资源明确失败时成功的摘要候选与推荐继续展示');
    nodes(tree).find(row => row.props.id === 'rd-tab-delivery').props.onClick(); await render();
    nodes(tree).find(row => row.props.id === 'rd-tab-resources').props.onClick(); await render(); assert.equal(reads.length, 1, '普通页签切换保留同一父读取，不为切换重读摘要');
    nodes(tree).find(row => row.type === 'resource-pane').props.onQuery({ ...saved, page: 3 }); await render(); assert.equal(reads.length, 1, '资源叶分页由自身读 owner 处理');
    nodes(tree).find(row => row.props['aria-label'] === '刷新方案对比').props.onClick(); await render();
    assert.equal(reads.length, 2); assert.equal(reads[1].name, 'combined'); assert.equal(reads[1].leaf.page, 1); assert.equal(reads[1].leaf.snapshot_ref, undefined, '上层刷新沿用既有清分页与旧令牌规则');
    nodes(nodes(tree).find(row => row.props['data-decision-candidate'] === first)).find(row => row.props.className === 'rd-candidate-choice').props.onClick(); await render();
    assert.equal(reads.length, 3); assert.equal(reads[2].name, 'combined'); assert.equal(reads[2].query.selected_candidate_ref, first); assert.equal(reads[0].signal.aborted, true);
    console.log(JSON.stringify({ u5_resource_workspace_parent_reads: { cold_resources: 1, cold_summary: 0, tab_reopen: 0, resource_leaf_page: 0, header_refresh: 1, selected_candidate_change: 1 } }));
  }
  {
    const state = hooks(), requests = [], summaries = [], decisionReads = { ...API };
    const wsCtx2 = createSandbox({
      react: state.React,
      stubs: {
        'RunDecisionAPI.js': decisionReads,
        'RunDecisionDetails.jsx': { Pane: 'detail-pane' },
      },
    });
    const wsMod2 = runFiles(wsCtx2, ['shared/session/query.js', 'RunDecisionComparison.jsx']);
    const responseFor = (q, summary = false) => {
      const next = clone(summary ? summaryPayload : payload); next.data.scope = comparisonScope(q); next.data.scope.resource_view = q.resource_view || 'selected_batches';
      next.meta.snapshot_ref = summary ? String(summaries.length).padStart(32, '0') : q.snapshot_ref;
      if (summary) next.meta.as_of = '2026-10-05T00:00:' + String(summaries.length).padStart(2, '0');
      next.data.baseline.candidate_ref = next.data.scope.reference.candidate_ref; return bindRecommendationScope(next);
    };
    Object.assign(decisionReads, {
      decisionSummary: async (run, q) => { summaries.push(clone(q)); return responseFor(q, true); },
      decision: (run, q, signal) => new Promise((resolve, reject) => requests.push({ q: clone(q), signal, resolve, reject }))
    });
    const props = { ...workspaceDefaults, initialContext: original };
    let tree;
    const render = async () => { for (let i = 0; i < 3; i++) { tree = state.render(() => expand(wsMod2('RunDecisionComparison.jsx').Workspace(props))); state.flush(); await turns(); } };
    await render();
    assert.equal(summaries.length, 1); assert.equal(requests.length, 0, '关闭全部指标和数据来源时只读首屏，不预取完整概览');
    assert(!nodes(tree).some(row => row.props.className === 'rd-candidate-facts'), '关闭来源不挂载要求重矩阵的CandidateFacts');
    nodes(tree).find(row => row.props.className === 'rd-official rd-data-source').props.onToggle({ currentTarget: { open: true } }); await render();
    assert.equal(requests.length, 1); assert(text(tree).includes('正在读取全部方案指标'));
    nodes(tree).find(row => row.props.id === 'rd-tab-metrics').props.onClick(); await render();
    assert.equal(requests.length, 1, '全部指标与已展开来源共用一次完整读取');
    assert.deepEqual(requests[0].q, { comparison_mode: 'candidates', resource_view: 'selected_batches', selected_candidate_ref: third, reference_candidate_ref: first, range_start, range_end, snapshot_ref: String(1).padStart(32, '0') }, '完整读取使用同份精确候选、固定基准、时间、资源范围与首屏快照');
    assert.strictEqual(nodes(tree).find(row => row.props['aria-label'] === '刷新全部方案指标').props.onClick,
      nodes(tree).find(row => row.props['aria-label'] === '刷新方案对比').props.onClick, '完整区域和顶部刷新共用工作区reload');
    requests[0].resolve(responseFor(requests[0].q)); await render();
    assert(nodes(tree).some(row => row.props.className === 'rd-candidate-facts') && nodes(tree).some(row => row.props.className === 'rd-details'));
    nodes(nodes(tree).find(row => row.props['data-decision-candidate'] === first)).find(row => row.props.className === 'rd-candidate-choice').props.onClick();
    tree = state.render(() => expand(wsMod2('RunDecisionComparison.jsx').Workspace(props)));
    assert(!nodes(tree).some(row => row.props.className === 'rd-details' || row.props.className === 'rd-candidate-facts'), '候选身份变化同一渲染即清空旧完整结果');
    state.flush(); await render(); assert.equal(requests.length, 2); assert(requests[0].signal.aborted);
    nodes(tree).find(row => row.type === 'button' && row.props.icon === 'x' && text(row) === '取消读取').props.onClick(); await render();
    assert(requests[1].signal.aborted && text(tree).includes('全部方案指标读取已取消'));
    assert.equal(nodes(tree).filter(row => row.props['data-decision-candidate']).length, 3, '取消完整读取保持已读候选和推荐可用');
    const summaryReads = summaries.length;
    nodes(tree).find(row => row.props['aria-label'] === '刷新全部方案指标').props.onClick(); await render();
    assert.equal(summaries.length, summaryReads + 1, '取消后刷新先读取新summary');
    assert.equal(requests.length, 3); assert.equal(summaries.at(-1).snapshot_ref, undefined);
    assert.notEqual(requests[2].q.snapshot_ref, requests[1].q.snapshot_ref, '新summary令牌随后绑定当前开启的完整读取');
    const previousToken = requests[2].q.snapshot_ref, previousSummaryCount = summaries.length;
    const previousRefreshTime = Format.dateTime(responseFor(requests[2].q, true).meta.as_of, { seconds: true, fractions: true });
    const stale = Object.assign(new Error('比较资料已变化，请刷新后重新读取。'), { code: 'snapshot_stale', status: 409 });
    requests[2].reject(stale); await render();
    assert(nodes(tree).some(row => row.type === 'error-box' && row.props.error === stale), '完整区域保留实际snapshot_stale错误');
    assert.equal(summaries.length, previousSummaryCount); assert.equal(requests.length, 3, '快照失效等待用户刷新，不自动重试旧令牌');
    assert(text(tree).includes(previousRefreshTime), '完整快照失效保留摘要原刷新时间');
    assert.equal(nodes(tree).filter(row => row.props['data-decision-candidate']).length, 3, '完整区域失败保持候选目录可用');
    nodes(tree).find(row => row.props['aria-label'] === '刷新全部方案指标').props.onClick(); await render();
    assert.equal(summaries.length, previousSummaryCount + 1); assert.notEqual(requests[3].q.snapshot_ref, previousToken, '完整区域刷新经过新summary使用新令牌');
    nodes(nodes(tree).find(row => row.props['data-decision-candidate'] === third)).find(row => row.props.className === 'rd-candidate-choice').props.onClick(); await render();
    assert.equal(requests.length, 5); assert(requests[3].signal.aborted);
    requests[3].resolve(responseFor(requests[3].q)); await render();
    assert(!nodes(tree).some(row => row.props.className === 'rd-details'), '旧候选迟到完整响应保持失效');
    requests[4].resolve(responseFor(requests[4].q)); await render();
    assert(nodes(tree).some(row => row.props.className === 'rd-details'));
    nodes(tree).find(row => row.props.id === 'rd-tab-delivery').props.onClick(); await render();
    nodes(tree).find(row => row.props.className === 'rd-official rd-data-source').props.onToggle({ currentTarget: { open: false } }); await render();
    assert.equal(requests.length, 5); assert(requests[4].signal.aborted);
    assert(!nodes(tree).some(row => row.props.className === 'rd-candidate-facts') && !text(tree).includes('正在读取全部方案指标'));
    const metricsPanel = nodes(tree).find(row => row.props['data-decision-panel'] === 'metrics');
    assert(metricsPanel.props.hidden, '已访问指标面板隐藏后保留原组件身份');
    nodes(tree).find(row => row.props.id === 'rd-tab-metrics').props.onClick(); await render();
    assert.equal(requests.length, 5, '同摘要快照重开指标直接复用已成功完整读取');
    assert.equal(nodes(tree).find(row => row.props['data-decision-panel'] === 'metrics').props.key, metricsPanel.props.key);
    assert.equal(nodes(tree).find(row => row.type === 'detail-pane').props.enabled, false, '已访问交付面板保留且关闭内部读取');
    assert(!nodes(tree).some(row => row.props['data-decision-panel'] === 'resources'), '尚未访问的资源面板保持未挂载');
    nodes(tree).find(row => row.props.id === 'rd-tab-delivery').props.onClick(); await render();
    const hiddenSummaryReads = summaries.length;
    nodes(tree).find(row => row.props['aria-label'] === '刷新方案对比').props.onClick(); await render();
    assert.equal(summaries.length, hiddenSummaryReads + 1); assert.equal(requests.length, 5, '摘要刷新时隐藏指标不提前读取');
    nodes(tree).find(row => row.props.id === 'rd-tab-metrics').props.onClick(); await render();
    assert.equal(requests.length, 6, '重开刷新后的指标只读当前摘要快照一次');
    requests[5].resolve(responseFor(requests[5].q)); await render();
    console.log(JSON.stringify({ r18_full_read: { same_snapshot_reopen: 0, hidden_refresh: 0, refreshed_reopen: 1 } }));
  }
  {
    // 切换比较基准（切候选基准与切回正式计划）清除依赖旧对照的资源/设备筛选，保留非资源筛选；切换查看候选 choose 保留资源筛选只重置页码与快照。
    const state = hooks(), snapshots = [], decisionReads = { ...API };
    const wsCtx3 = createSandbox({
      react: state.React,
      stubs: {
        'WorkbenchPageContext.jsx': { useSnapshot: current => snapshots.push(clone(current)) },
        'RunDecisionAPI.js': decisionReads,
        'RunDecisionDetails.jsx': { Pane: 'detail-pane' },
        'RunDecisionPreparation.jsx': { Pane: 'prep-pane' },
      },
    });
    const wsMod3 = runFiles(wsCtx3, ['shared/session/query.js', 'RunDecisionComparison.jsx']);
    const responseFor = q => {
      const next = clone(summaryPayload);
      next.data.scope = comparisonScope(q);
      next.data.baseline = q.comparison_mode === 'admission_official'
        ? clone(officialBaseline)
        : { ...clone(candidateBaseline), candidate_ref: next.data.scope.reference.candidate_ref };
      return bindRecommendationScope(next);
    };
    Object.assign(decisionReads, { decisionSummary: async (_run, q) => responseFor(q) });
    const initialQueries = {
      'difference-chain': { batch_ref: batchRef, resource_ref: resourceRef, change_kind: 'removed', page: 2, snapshot_ref: snapshot },
      preparation: { machine_ref: resourceRef, allocation_state: 'unplanned', page: 2, snapshot_ref: snapshot },
      changeovers: { machine_ref: resourceRef, event_side: 'reference', page: 2, snapshot_ref: snapshot },
    };
    const props = { ...workspaceDefaults, initialContext: { run_ref: runRef, candidate_ref: third, comparison_mode: 'admission_official', comparison_tab: 'differences', range_start, range_end, detail_queries: initialQueries } };
    let tree;
    const render = async () => { for (let i = 0; i < 3; i++) { tree = state.render(() => expand(wsMod3('RunDecisionComparison.jsx').Workspace(props))); state.flush(); await turns(); } };
    await render();
    nodes(nodes(tree).find(row => row.props['data-decision-candidate'] === first)).find(row => row.props.className === 'rd-candidate-choice').props.onClick(); await render();
    const afterChoose = snapshots.at(-1).detail_queries;
    assert.deepEqual(afterChoose['difference-chain'], { batch_ref: batchRef, resource_ref: resourceRef, change_kind: 'removed', page: 1 }, '切换查看候选保留差异工序资源筛选，仅重置页码与快照');
    assert.deepEqual(afterChoose.preparation, { machine_ref: resourceRef, allocation_state: 'unplanned', page: 1 }, '切换查看候选保留准备需求设备筛选');
    assert.deepEqual(afterChoose.changeovers, { machine_ref: resourceRef, event_side: 'reference', page: 1 }, '切换查看候选保留工种切换设备筛选');
    assert.equal(nodes(tree).find(row => row.type === 'detail-pane').props.chainQuery.resource_ref, resourceRef);

    const refSelect = () => nodes(tree).find(row => row.type === 'select' && row.props['aria-label'] === '候选比较基准');
    refSelect().props.onChange({ target: { value: recommended } }); await render();
    const afterRef = snapshots.at(-1).detail_queries;
    assert.deepEqual(afterRef['difference-chain'], { batch_ref: batchRef, change_kind: 'removed', page: 1 }, '切换到候选基准清除差异工序旧资源筛选并保留变化类型筛选');
    assert.deepEqual(afterRef.preparation, { allocation_state: 'unplanned', page: 1 }, '切换到候选基准清除准备需求旧设备筛选并保留分配状态筛选');
    assert.deepEqual(afterRef.changeovers, { event_side: 'reference', page: 1 }, '切换到候选基准清除工种切换旧设备筛选并保留对照侧筛选');
    assert.equal(nodes(tree).find(row => row.type === 'detail-pane').props.chainQuery.resource_ref, undefined);

    nodes(tree).find(row => row.type === 'detail-pane').props.onChainQuery({ batch_ref: batchRef, resource_ref: resourceRef, change_kind: 'machine_changed', page: 2, snapshot_ref: snapshot }); await render();
    nodes(tree).find(row => row.props.id === 'rd-tab-preparation').props.onClick(); await render();
    nodes(tree).find(row => row.type === 'prep-pane' && row.props.section === 'preparation').props.onQuery({ machine_ref: resourceRef, allocation_state: 'deferred', page: 2, snapshot_ref: snapshot }); await render();
    nodes(tree).find(row => row.type === 'button' && text(row).trim() === '工种切换').props.onClick(); await render();
    nodes(tree).find(row => row.type === 'prep-pane' && row.props.section === 'changeovers').props.onQuery({ machine_ref: resourceRef, event_side: 'selected', page: 2, snapshot_ref: snapshot }); await render();
    refSelect().props.onChange({ target: { value: 'admission_official' } }); await render();
    const afterOfficial = snapshots.at(-1).detail_queries;
    assert.deepEqual(afterOfficial['difference-chain'], { batch_ref: batchRef, change_kind: 'machine_changed', page: 1 }, '切回正式计划清除差异工序旧资源筛选并保留非资源筛选');
    assert.deepEqual(afterOfficial.preparation, { allocation_state: 'deferred', page: 1 }, '切回正式计划清除准备需求旧设备筛选并保留分配状态筛选');
    assert.deepEqual(afterOfficial.changeovers, { event_side: 'selected', page: 1 }, '切回正式计划清除工种切换旧设备筛选并保留事件侧筛选');
  }
  const task = (ref, op) => ({ row_ref: ref, operation_ref: op, batch_ref: batchRef, batch_label: 'B-001', part_label: '零件', process_label: '车削', sequence: 1, start: range_start, end: range_end, source: 'internal', machine: null, operator: null, occupied_machine_refs: [], occupied_operator_refs: [], occupied_segments: [], data_gaps: [] });
  const value = referenceFixture(); value.data.tasks = [task(otherRowRef, missingOperationRef), task(rowRef, operationRef), task(secondSegmentRef, operationRef)];
  value.data.task_count = value.data.candidate_task_count = 3;
  const capacityError = Object.assign(new Error('候选方案超过 32 MB，请缩小读取范围。'), { code: 'candidate_capacity_exceeded', status: 413 });
  const capacity = await candidateWorkspace({ candidate_ref: third }, value, (_ref, scope) => {
    if (!scope.range_start) throw capacityError;
    return value;
  });
  const workspaceReads = () => capacity.calls.filter(call => call.name === 'workspace');
  assert.equal(workspaceReads().length, 1);
  assert.equal(capacity.graphBuilds, 0, 'A failed workspace read does not prepare a graph');
  assert(nodes(capacity.tree).some(node => node.type === 'error-box' && node.props.error === capacityError));
  assert(!nodes(capacity.tree).some(node => node.type === 'candidate-gantt' || node.props.transfer === 'export'));
  const rangeButton = nodes(capacity.tree).find(node => node.type === 'button' && text(node) === '读取范围');
  assert(rangeButton, '首次容量错误后仍可从同一候选直接调整读取范围');
  rangeButton.props.onClick(); await capacity.render();
  nodes(capacity.tree).find(node => node.type === 'form' && node.props.className === 'rc-range').props.onSubmit({ preventDefault() {} }); await capacity.render();
  assert(nodes(capacity.tree).some(node => node.type === 'error-box' && node.props.error && /读取范围需要成对时间/.test(node.props.error.message)), '失败外壳继续呈现同一范围表单的校验错误');
  nodes(capacity.tree).find(node => node.props['aria-label'] === '候选读取开始').props.onChange({ target: { value: '2026-10-01 00:00:00' } }); await capacity.render();
  nodes(capacity.tree).find(node => node.props['aria-label'] === '候选读取结束').props.onChange({ target: { value: '2026-10-02 00:00:00' } }); await capacity.render();
  assert.equal(workspaceReads().length, 1, '打开范围与填写日期均保持本地状态，不提前读取或自动重试');
  nodes(capacity.tree).find(node => node.type === 'form' && node.props.className === 'rc-range').props.onSubmit({ preventDefault() {} }); await capacity.render();
  assert.equal(workspaceReads().length, 2, '应用手动范围仅重新读取一次');
  assert.equal(capacity.graphBuilds, 1, 'The candidate workspace prepares its graph once after the successful read');
  assert.equal(workspaceReads()[1].args[0], third, '缩窗保留同一候选编号');
  assert.deepEqual(clone(workspaceReads()[1].args[1]), { range_start, range_end: '2026-10-02T00:00:00' });
  assert.deepEqual(clone(CandidateAPI.workspaceScope(third, workspaceReads()[1].args[1])), { sort: 'sequence', order: 'asc', range_start, range_end: '2026-10-02T00:00:00' });
  assert(nodes(capacity.tree).some(node => node.type === 'candidate-gantt'));
  assert(nodes(capacity.tree).some(node => node.props.transfer === 'export'));
  assert(!nodes(capacity.tree).some(node => node.type === 'error-box' && node.props.error));
  assert(text(capacity.tree).includes('当前显示 3 道安排'));
  const candidateOnly = await candidateWorkspace({ candidate_ref: third }, value);
  assert.equal(candidateOnly.graphBuilds, 1);
  assert.equal(candidateOnly.calls.filter(call => call.name === 'workspace').length, 1, '只有候选编号时发现排产编号仍只读一次workspace');
  assert.equal(candidateOnly.calls.filter(call => call.name === 'catalog').length, 1, '发现排产编号只启动一次目录读取');
  nodes(candidateOnly.tree).find(row => row.props.id === 'rc-detail-tab-history').props.onClick(); await candidateOnly.render();
  assert.equal(candidateOnly.calls.filter(call => call.name === 'adoptions').length, 1);
  nodes(candidateOnly.tree).find(row => row.props.id === 'rc-detail-tab-tasks').props.onClick(); await candidateOnly.render();
  nodes(candidateOnly.tree).find(row => row.props.id === 'rc-detail-tab-history').props.onClick(); await candidateOnly.render();
  assert.equal(candidateOnly.calls.filter(call => call.name === 'adoptions').length, 1, '候选采用记录同workspace快照重开不重复读取');
  assert.equal(candidateOnly.graphBuilds, 1, 'Local tabs reuse the graph prepared by the workspace');
  nodes(candidateOnly.tree).find(row => row.props['aria-label'] === '刷新候选方案').props.onClick(); await candidateOnly.render();
  assert.equal(candidateOnly.calls.filter(call => call.name === 'workspace').length, 2);
  assert.equal(candidateOnly.calls.filter(call => call.name === 'adoptions').length, 2, '显式刷新候选后重读当前采用记录');
  // 采用确收后（RunAdoptionAction 交回已确认的回执）宿主只让采用记录这条查询重读：打开着的立即重读，收起的下次打开再读；
  // 不整页重读，主读取期间候选编号暂为空会关掉刚拿到回执的采用窗。
  {
    const reads = name => candidateOnly.calls.filter(call => call.name === name).length;
    const adopted = () => nodes(candidateOnly.tree).find(node => node.type === 'adoption').props.onAdopted({ ok: true, result: 'committed', receipt_ref: 'e'.repeat(32), data: {} });
    adopted(); await candidateOnly.render();
    assert.equal(reads('adoptions'), 3, '采用记录打开着：采用确收后重读一次');
    assert.equal(reads('workspace'), 2, '采用确收不重读整页');
    assert.equal(nodes(candidateOnly.tree).find(node => node.type === 'adoption').props.candidateRef, third, '采用入口仍对应当前候选，刚拿到回执的采用窗不被关掉');
    nodes(candidateOnly.tree).find(row => row.props.id === 'rc-detail-tab-tasks').props.onClick(); await candidateOnly.render();
    adopted(); await candidateOnly.render();
    assert.equal(reads('adoptions'), 3, '采用记录收起时采用确收不读');
    nodes(candidateOnly.tree).find(row => row.props.id === 'rc-detail-tab-history').props.onClick(); await candidateOnly.render();
    assert.equal(reads('adoptions'), 4, '收起期间采用确收过，下次打开采用记录读新的');
  }
  console.log(JSON.stringify({ r18_candidate: { first_workspace: 1, discovered_catalog: 1, history_reopen: 0, refreshed_workspace: 1, refreshed_history: 1 } }));
  // 主结果未就绪时不启动候选子读取；就绪后按当前候选读取。
  {
    let release; const gate = new Promise(resolve => { release = resolve; });
    const pendingMain = await candidateWorkspace({ candidate_ref: third }, value, () => gate);
    assert.equal(pendingMain.calls.filter(call => call.name === 'workspace').length, 1);
    assert.equal(pendingMain.calls.filter(call => call.name === 'analysis').length, 0, '主结果未就绪时不启动候选分析子读取');
    release(value); await pendingMain.render();
    const analysisCalls = pendingMain.calls.filter(call => call.name === 'analysis');
    assert.equal(analysisCalls.length, 1, '主结果就绪后才读取候选分析');
    assert.equal(analysisCalls[0].args[0], third, '子读取按当前候选读取');
  }
  // 候选甘特页的采用入口：主读取确认当前候选可查看之前不渲染采用入口；展示值仍在的换范围读取期间保留入口但 candidateRef 为 null。
  {
    const gates = [], held = await candidateWorkspace({ candidate_ref: third }, value, () => new Promise(resolve => gates.push(resolve)));
    const adoption = () => nodes(held.tree).find(node => node.type === 'adoption');
    assert.equal(adoption(), undefined, '首读进行中未拿到展示值时不渲染采用入口');
    gates.shift()(value); await held.render();
    assert.equal(adoption().props.candidateRef, third, '主读取确认可查看后采用入口对应当前候选');
    nodes(held.tree).find(node => node.type === 'button' && text(node) === '读取范围').props.onClick(); await held.render();
    nodes(held.tree).find(node => node.props['aria-label'] === '候选读取开始').props.onChange({ target: { value: '2026-10-01 00:00:00' } }); await held.render();
    nodes(held.tree).find(node => node.props['aria-label'] === '候选读取结束').props.onChange({ target: { value: '2026-10-02 00:00:00' } }); await held.render();
    nodes(held.tree).find(node => node.type === 'form' && node.props.className === 'rc-range').props.onSubmit({ preventDefault() {} }); await held.render();
    assert.equal(gates.length, 1, '换读取范围发起新读取');
    assert(nodes(held.tree).some(node => node.type === 'candidate-gantt'), '换范围的读取进行中继续显示上一次结果');
    assert.equal(adoption().props.candidateRef, null, '换范围的读取进行中不交出可预检的候选');
    gates.shift()(value); await held.render();
    assert.equal(adoption().props.candidateRef, third, '新范围读回后采用入口恢复对应当前候选');
    const failed = await candidateWorkspace({ candidate_ref: third }, value, () => { throw capacityError; });
    assert.equal(nodes(failed.tree).find(node => node.type === 'adoption'), undefined, '主读取失败时不渲染采用入口');
  }
  const base = { run_ref: runRef, candidate_ref: third, operation_ref: operationRef, selected_row_ref: otherRowRef };
  const candidate = await candidateWorkspace(base, value);
  assert.equal(candidate.chosen.row_ref, rowRef, 'rowRef 指向其他工序时按 operation_ref 定位目标工序');
  assert(!candidate.captions.at(-1).range, '共享页头保持唯一候选身份，时间范围由甘特读取工具负责');
  // 页头读取范围与折叠说明（标题、时间边界、导出句）都读当前展示结果的 time_scope。
  const rangeTexts = tree => { const heading = nodes(tree).find(node => node.type === 'span' && node.props.title && text(node).includes('查看范围')), notes = nodes(tree).find(node => node.type === 'details' && text(node).includes('时间边界'));
    return { heading: text(heading).replace(/\s+/g, ''), title: heading.props.title, summary: text(notes.children[0]).trim(), notes: text(notes).replace(/\s+/g, '') }; };
  const candidateRange = rangeTexts(candidate.tree);
  assert(candidateRange.heading.startsWith('查看范围：全部时间') && candidateRange.title === '全部保存时间' && candidateRange.summary === '范围与导出说明' && candidateRange.notes.includes('时间边界：全部保存时间。') && candidateRange.notes.includes('导出当前读取范围的全部安排与未安排记录。'), '候选不带起止读全部保存记录：返回 null/null 写全部时间，保留导出说明');
  const gantt = nodes(candidate.tree).find(node => node.type === 'candidate-gantt'), detailToggle = nodes(expand(gantt.props.toolbarActions)).find(node => node.type === 'button'), reads = candidate.calls.length;
  assert.equal(detailToggle.props['aria-expanded'], true); detailToggle.props.onClick(); await candidate.render();
  assert(!nodes(candidate.tree).some(node => node.type === 'candidate-detail')); assert.equal(candidate.calls.length, reads, '甘特工具栏详情开关只切换展示，不重读或改变工序定位');
  assert.strictEqual(nodes(candidate.tree).find(node => node.type === 'candidate-gantt').props.selected, candidate.chosen);
  nodes(candidate.tree).find(node => node.type === 'candidate-gantt').props.onSelect(value.data.tasks[2]); await candidate.render();
  assert(!nodes(candidate.tree).some(node => node.type === 'candidate-detail'), '普通甘特选择保持收起详情');
  const taskRow = nodes(candidate.tree).find(node => node.props['data-row-ref'] === secondSegmentRef);
  nodes(taskRow).find(node => node.type === 'button' && node.props.icon === 'search').props.onClick(); await candidate.render();
  const reopened = nodes(candidate.tree).find(node => node.type === 'candidate-detail'); assert.strictEqual(reopened.props.task, value.data.tasks[2], '现有任务表详情按钮选中原工序并展开');
  const reopenedGantt = nodes(candidate.tree).find(node => node.type === 'candidate-gantt'), openToggle = nodes(expand(reopenedGantt.props.toolbarActions)).find(node => node.type === 'button');
  assert.equal(openToggle.props['aria-expanded'], true); openToggle.props.onClick(); await candidate.render();
  assert(!nodes(candidate.tree).some(node => node.type === 'candidate-detail')); assert.strictEqual(nodes(candidate.tree).find(node => node.type === 'candidate-gantt').props.selected, value.data.tasks[2]);
  assert.equal(candidate.calls.length, reads, '明确展开与再收起详情保留所选工序且不重复读取');
  const returnContext = { run_ref: runRef, candidate_ref: third, comparison_mode: 'admission_official', comparison_tab: 'operations',
    detail_queries: { 'difference-chain': { batch_ref: batchRef, resource_ref: resourceRef, page: 2, size: 50, snapshot_ref: snapshot } }, range_start, range_end };
  // 正式读取不带起止时按受理时保存的排产日期范围筛选，响应带回这个窗口（不会是 null/null）；带起止时带回请求的窗口。
  const formalRead = (_run, q) => { const next = clone(value); Object.assign(next.data.time_scope, q.range_start ? { range_start: q.range_start, range_end: q.range_end } : { range_start, range_end }); return next; };
  const formal = await candidateWorkspace({ ...base, selected_row_ref: secondSegmentRef, reference_view: true, comparison_mode: 'admission_official', plan_ref: planRef,
    range_start: '2026-10-02T00:00:00', range_end: '2026-10-03T00:00:00', return_to: { view: 'analysis', context: returnContext } }, value, formalRead);
  assert.equal(formal.chosen.row_ref, secondSegmentRef, 'rowRef 属于目标工序时保留指定正式 segment');
  assert.equal(formal.calls.filter(call => call.name === 'referenceWorkspace').length, 1);
  assert.equal(formal.calls.filter(call => ['catalog', 'workspace', 'analysis', 'adoptions'].includes(call.name)).length, 0, '正式甘特读取受理时 reference-workspace');
  assert(!nodes(formal.tree).some(node => ['adoption', 'trial', 'catalog'].includes(node.type)), '受理时正式甘特保持只读入口');
  nodes(formal.tree).find(node => node.type === 'button' && text(node) === '返回方案对比').props.onClick();
  assert.deepEqual(clone(formal.links.at(-1).context), returnContext, '返回比较完整保留页签、指标、筛选、页码和时间窗');
  // 带显式窗进入后重置：请求省略起止，页头与折叠说明显示响应带回的本次受理窗，正式侧没有导出句。
  nodes(formal.tree).find(node => node.type === 'button' && text(node) === '读取范围').props.onClick(); await formal.render();
  nodes(formal.tree).find(node => node.type === 'button' && text(node) === '恢复本次排产范围').props.onClick(); await formal.render();
  const formalReads = formal.calls.filter(call => call.name === 'referenceWorkspace'), admission = Format.rangeWithTitle(range_start, range_end), formalRange = rangeTexts(formal.tree);
  assert.equal(formalReads.length, 2); assert(!('range_start' in formalReads[1].args[1]) && !('range_end' in formalReads[1].args[1]), '正式侧重置的读取省略起止');
  assert(formalRange.heading.startsWith('查看范围：' + admission.text.replace(/\s+/g, '')) && formalRange.title === admission.title + '（不含结束时刻）', '正式侧页头显示返回的受理窗，不写全部时间');
  assert(formalRange.summary === '读取范围说明' && formalRange.notes.includes(('时间边界：' + admission.title + '（不含结束时刻）。').replace(/\s+/g, '')) && !formalRange.notes.includes('导出'), '正式侧折叠说明显示同一受理窗，没有导出句');
  // 定位不到范围外的工序：提示调整读取范围并保留待定位目标，按钮打开已有范围表单。
  nodes(formal.tree).find(node => node.type === 'button' && text(node) === '读取范围').props.onClick(); await formal.render();
  nodes(formal.tree).find(node => node.type === 'candidate-detail').props.onRelated('9'.repeat(48)); await formal.render();
  assert(nodes(formal.tree).some(node => node.type === 'error-box' && node.props.error && node.props.error.message === '当前读取范围内未找到这道工序，请调整读取范围后定位。'), '正式侧定位不到时提示调整读取范围');
  assert(!nodes(formal.tree).some(node => node.type === 'form'), '定位提示出现前范围表单已收起');
  nodes(formal.tree).find(node => node.type === 'button' && text(node) === '调整读取范围').props.onClick(); await formal.render();
  assert(nodes(formal.tree).some(node => node.type === 'form' && node.props.className === 'rc-range'), '正式侧保留待定位目标，调整读取范围打开已有范围表单');
  const missing = clone(value); missing.data.tasks = []; missing.data.task_count = 0; missing.data.unplanned_operations = [{ operation_ref: operationRef, batch_ref: batchRef, batch_label: 'B-001', part_label: '零件', sequence: 1, process_label: '车削', piece_id: null, data_gaps: [], row_ref: null, occupied_machine_refs: [], occupied_operator_refs: [], occupied_segments: [], reason: { message: '保存记录中的未安排工序' } }]; missing.data.unplanned_operation_count = 1;
  const unplanned = await candidateWorkspace({ ...base, selected_row_ref: rowRef }, missing);
  assert.equal(unplanned.chosen.operation_ref, operationRef, '旧 rowRef 失效时可按 operation_ref 定位未安排工序');
  assert.equal(nodes(unplanned.tree).find(node => node.props.id === 'rc-detail-tab-unplanned').props['aria-selected'], true);
  const rowOnly = await candidateWorkspace({ run_ref: runRef, candidate_ref: third, selected_row_ref: secondSegmentRef }, value);
  assert.equal(rowOnly.chosen.row_ref, secondSegmentRef, '原 rowRef 单独钻取继续定位具体安排');
  // 资源明细钻取到多段实绩的一段：实占段序号跟着所选安排行恢复并交给甘特，页面记忆带上它；改选整道工序时去掉。
  const segmentPick = await candidateWorkspace({ run_ref: runRef, candidate_ref: third, selected_row_ref: secondSegmentRef, selected_segment_index: 1 }, value);
  const segmentGantt = () => nodes(segmentPick.tree).find(node => node.type === 'candidate-gantt');
  assert.equal(segmentPick.chosen.row_ref, secondSegmentRef); assert.equal(segmentGantt().props.selectedSegment, 1, '实占段序号随所选安排行恢复');
  assert.equal(segmentPick.recalled.at(-1).selected_segment_index, 1);
  assert.equal(nodes(segmentPick.tree).find(node => node.type === 'candidate-detail').props.segmentIndex, 1, '详情面板拿到同一实占段序号，显示所选段而非整道工序');
  segmentGantt().props.onSelect(value.data.tasks[2], null); await segmentPick.render();
  assert.equal(segmentGantt().props.selectedSegment, null); assert(!('selected_segment_index' in segmentPick.recalled.at(-1)), '整道工序选中不留实占段序号');
  const sourceFixture = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/decision_candidate_baseline.json'), 'utf8')), sourceSaved = clone(sourceFixture);
  const source = expand(h(candidate.baselineSource, { workspace: sourceFixture.workspace }));
  assert.equal(source.children.filter(row => row && row.type === 'span').length, 2, '新旧来源各保留一句');
  assert(text(source.children[0]).includes(sourceFixture.workspace.candidate.label));
  assert(source.children[0].props.title.includes(sourceFixture.workspace.generation.algorithm.mode_label), '原算法方式保留在title');
  assert(!/\d{2}:\d{2}:\d{2}/.test(text(source.children[1])) && /\d{2}:\d{2}:\d{2}/.test(source.children[1].props.title), '原安排默认分钟，完整秒值仍可悬停查看');
  assert.deepEqual(clone(sourceFixture), sourceSaved);
}
// The single production mount (RunDecisionComparison.Workspace) always passes these props.
const detailPaneDefaults = { selectedBatchRef: null, onSelectBatch() {}, chainQuery: {}, onChainQuery() {}, onDrill() {}, onChooseReference() {}, enabled: true };
async function paneContracts() {
  {
    // The pane reads RunDecisionAPI.decisionDetails itself; this ownership check answers it on the module object (its HTTP path is in transportContracts).
    const state = hooks(), waiting = [];
    const paneCtx1 = createSandbox({
      react: state.React,
      stubs: {
        'RunDecisionAPI.js': { ...API, decisionDetails: (run, q, section) => new Promise(resolve => waiting.push({ q: clone(q), section, resolve })) },
        'resource-contract.js': {},
      },
    });
    const paneMod1 = runFiles(paneCtx1, ['shared/session/query.js', 'RunDecisionDetails.jsx']);
    const props = { result: clone(summaryPayload), section: 'differences', query: {}, onQuery: value => { props.query = value; }, ...detailPaneDefaults };
    let tree;
    const render = async () => { for (let i = 0; i < 3; i++) { tree = state.render(() => paneMod1('RunDecisionDetails.jsx').Pane(props)); state.flush(); await turns(); } };
    await render();
    assert(!text(tree).includes('工序安排一致') && text(tree).replace(/\s+/g, '').includes('正在读取方案差异批次'), '摘要没有重指标时等待批次明细，缺值不补零');
    const equal = detailsFixture('batches', waiting[0].q); equal.data.items = []; equal.data.page.total = 0;
    equal.data.summary.operation_changes.changed_operation_count = { ...metric, value: 0, known_subtotal: 0 };
    waiting[0].resolve(equal); await render();
    assert(text(tree).includes('工序安排一致。') && !text(tree).includes('未结案'), '安排一致取全范围批次明细共同metric，没有结案退出时不提结案');
    nodes(tree).find(row => row.type === 'button' && row.props.icon === 'refresh-cw').props.onClick(); await render();
    assert(!text(tree).includes('工序安排一致'), '刷新明细清除旧的安排一致判断');
    props.result.data.scope.selected_candidate_ref = first; await render();
    assert(text(tree).includes('正在查看同一个方案') && waiting.length === 2, '相同方案判断继续使用永久候选身份');
    // 排产时没有正式计划：调整工序未知（operation_change_metrics_from_sql 的 no_admission_baseline），明细显示这一真实原因。
    props.result = { ...clone(summaryPayload), data: { ...clone(summaryPayload.data), scope: comparisonScope({ comparison_mode: 'admission_official' }) } }; await render();
    assert.equal(waiting.length, 3, '换成正式计划对照重新读取明细');
    const unknown = detailsFixture('batches', waiting[2].q), absentReason = { code: 'no_admission_baseline', message: '排产时没有正式计划可供对比。' };
    unknown.data.items = []; unknown.data.page.total = 0;
    for (const key of ['changed_operation_count', 'machine_change_count']) unknown.data.summary.operation_changes[key] = { ...metric, member_unit: 'operation', value: null, state: 'unavailable',
      known_subtotal: null, known_count: 0, unknown_count: 3, total_count: 3, reason: absentReason };
    waiting[2].resolve(unknown); await render();
    assert(text(tree).includes(absentReason.message) && !text(tree).includes('工序安排一致'), '未知变化显示明细真实原因');
  }
  {
    // 结案退出 + 在排工序零调整：提示只说未结案工序一致；从交期页带入旧选中 B2 及 B2 资源筛选时，查看全部批次清掉旧 selected_batch_ref 与旧 resource_ref，自动选中结案批次 B1 并展开真实工序链，子表切到移除安排/排产状态变化不收起。
    const state = hooks(), reads = [], b2Ref = 'd'.repeat(48), b2ResourceRef = '6'.repeat(48), operatorRef = '7'.repeat(48);
    const delivery = (planned, closed, count = 1) => ({ operation_count: count, scheduled_operation_count: closed ? 0 : count, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, completion_state: 'complete',
      planned_finish: planned, partial_planned_finish: null, risk: 'on_time', delay_hours: 0, delivery_source: closed ? 'closed_out_actual' : 'planned' });
    const closedOp = { operation_ref: operationRef, batch_ref: batchRef, batch_label: 'B1', part_label: '件一', sequence: 1, process_label: '车削', piece_id: null, quantity: 3,
      before: { row_ref: rowRef, start: '2026-10-01T08:00:00', end: '2026-10-01T10:00:00', machine: { ref: resourceRef, label: '设备 1' }, operator: { ref: operatorRef, label: '人员 1' }, supplier: null, source: 'internal', locked: false, occupied_segments: [], data_gaps: [] }, after: null,
      before_state: { status: 'arranged', reason: null }, after_state: { status: 'closed_out', reason: { code: 'closed_out_batch', message: '整批已在排产起日前完工结案，采用后退出新正式计划。' } },
      start_delta_hours: null, end_delta_hours: null, status_changed: true, machine_changed: null, operator_changed: null, supplier_changed: null, source_changed: null,
      changed_fields: ['status', 'start', 'end', 'machine', 'operator', 'source'], change_kinds: ['removed', 'status_changed'],
      constraints: { execution_state: 'complete', data_quality: 'complete', protected_at_admission: true, selected_locked: null, reference_locked: false, known_completed_quantity: 3, remaining_quantity: 0, first_actual_start: '2026-09-30T08:00:00', confirmed_finish: '2026-09-30T10:00:00', reasons: [{ code: 'actuals_preserved', message: '已开工工序保留原安排。' }] }, data_gaps: [] };
    const usesResource = (op, ref) => [op.before, op.after].some(side => side && (
      (side.machine && side.machine.ref === ref) || (side.operator && side.operator.ref === ref)
      || side.occupied_segments.some(seg => (seg.machine && seg.machine.ref === ref) || (seg.operator && seg.operator.ref === ref))
    ));
    const answer = (q, section) => {
      const value = detailsFixture(section, q);
      if (section === 'operations') {
        const baseItem = value.data.items[0];
        const effort = { ...clone(baseItem.effort), remaining_quantity: 0 };
        const officialStandard = { ...clone(baseItem.effort), remaining_quantity: 3, evidence_source: { kind: 'run', run_ref: 'e'.repeat(48), candidate_ref: 'f'.repeat(48), plan_ref: planRef, version: 7 } };
        const runtime_effort = {
          before: { ...clone(baseItem.runtime_effort.before), remaining_quantity: 0, standard: officialStandard },
          after: { ...clone(baseItem.runtime_effort.after), remaining_quantity: 0, setup_state: 'already_completed', requirement_role: 'completed', allocation_state: 'completed', evidence_source: { kind: 'run', run_ref: runRef }, standard: clone(effort) },
        };
        value.data.filter_options.resources = [
          { ref: resourceRef, label: '设备 1', kind: 'machine' },
          { ref: operatorRef, label: '人员 1', kind: 'operator' },
          { ref: b2ResourceRef, label: '设备 2', kind: 'machine' },
        ];
        const matches = q.batch_ref === batchRef && (q.change_kind === 'all' || closedOp.change_kinds.includes(q.change_kind)) && (!q.resource_ref || usesResource(closedOp, q.resource_ref));
        value.data.items = matches ? [{ ...clone(closedOp), effort, runtime_effort, drill: { selected: null, reference: baseItem.drill.reference } }] : [];
      } else {
        value.data.summary.operation_changes.changed_operation_count = { ...metric, value: 0, known_subtotal: 0, member_unit: 'operation' };
        Object.assign(value.data.summary.after, { batch_count: 2, closed_out_batch_count: 1 });
        const { operation_ref: _selOp, ...selectedDrill } = value.data.items[0].drill.selected;
        const { operation_ref: _refOp, ...referenceDrill } = value.data.items[0].drill.reference;
        const batchDrill = ref => ({ selected: { ...selectedDrill, batch_ref: ref }, reference: { ...referenceDrill, batch_ref: ref } });
        // 全部批次里排第 1 行的是在排的超期批次（零调整），按期结案退出的批次排第 2 行：自动选中必须落在结案批次上，不能盲取第 1 行。
        const allBatches = [
          { batch_ref: b2Ref, batch_id: 'B2', part_no: 'P2', part_label: '件二', quantity: 3, priority: 'normal', due_date: '2026-09-20', due_state: 'specified', due_issue: null,
            before: { ...delivery('2026-09-25T10:00:00', false, 2), risk: 'overdue', delay_hours: 120 }, after: { ...delivery('2026-09-25T10:00:00', false, 2), risk: 'overdue', delay_hours: 120 }, finish_delta_hours: 0, delay_delta_hours: 0, change_kinds: ['unchanged'], attention_kinds: ['overdue'],
            operation_change_count: 0, operation_unknown_count: 0, operation_changes_state: 'complete', drill: batchDrill(b2Ref) },
          { batch_ref: batchRef, batch_id: 'B1', part_no: 'P1', part_label: '件一', quantity: 3, priority: 'normal', due_date: '2026-10-05', due_state: 'specified', due_issue: null,
            before: delivery('2026-10-01T10:00:00', false, 1), after: delivery('2026-09-30T10:00:00', true, 1), finish_delta_hours: null, delay_delta_hours: null, change_kinds: ['unknown'], attention_kinds: [],
            operation_change_count: 0, operation_unknown_count: 0, operation_changes_state: 'complete', drill: batchDrill(batchRef) }];
        value.data.filter_options.batches = [{ ref: b2Ref, label: 'B2' }, { ref: batchRef, label: 'B1' }];
        value.data.selected_batch = q.selected_batch_ref ? allBatches.find(row => row.batch_ref === q.selected_batch_ref) || null : null;
        value.data.items = q.change_kind === 'changed' ? [] : allBatches;
      }
      const page = q.page || 1, size = q.size || 20, total = value.data.items.length;
      value.data.page = { number: page, size, total, pages: Math.max(1, Math.ceil(total / size)), has_more: (page - 1) * size + size < total };
      return value;
    };
    const ctx = createSandbox({
      react: state.React,
      stubs: {
        'resource-contract.js': {},
        'RunDecisionExport.jsx': { Export: 'decision-export' },
        'RunDecisionAPI.js': { ...API, decisionDetails: async (run, q, section) => { reads.push({ q: clone(q), section }); return answer(q, section); } },
      },
    });
    const detailsMod = runFiles(ctx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'shared/session/query.js', 'BatchContract.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunOperationEffort.jsx', 'RunDecisionDetails.jsx'])('RunDecisionDetails.jsx');
    const result = clone(summaryPayload); result.data.scope = comparisonScope({ comparison_mode: 'admission_official' }); result.data.baseline = clone(officialBaseline);
    const props = { result, section: 'differences', query: {}, onQuery: value => { props.query = value; }, ...detailPaneDefaults,
      selectedBatchRef: b2Ref, chainQuery: { batch_ref: b2Ref, change_kind: 'changed', resource_ref: b2ResourceRef },
      onSelectBatch: ref => {
        if (ref !== props.selectedBatchRef && props.query.snapshot_ref !== undefined) {
          const { snapshot_ref: _drop, ...rest } = props.query;
          props.query = rest;
        }
        props.selectedBatchRef = ref;
      }, onChainQuery: value => { props.chainQuery = value; } };
    let tree;
    const render = async () => { for (let i = 0; i < 4; i++) { tree = state.render(() => expand(detailsMod.Pane(props))); state.flush(); await turns(); } };
    const chain = () => nodes(tree).find(node => node.props['aria-label'] === '选中批次的工序安排差异');
    const batchReads = () => reads.filter(row => row.section === 'batches');
    const operationReads = () => reads.filter(row => row.section === 'operations');
    await render();
    assert(text(tree).includes('未结案工序安排一致（已结案退出 1 批）。'), '结案退出时不把移除的结案工序说成全部安排一致');
    assert.equal(batchReads().at(-1).q.selected_batch_ref, b2Ref, '从交期页带入的旧选中批次以 selected_batch_ref 锚传给后端');
    assert(text(tree).replace(/\s+/g, '').includes('当前查看：B2'), '旧选中批次通过 selected_batch 锚保留展示');
    const batchReadsBeforeAll = batchReads().length;
    nodes(tree).find(node => node.type === 'button' && text(node) === '查看全部批次').props.onClick(); await render();
    assert(!('selected_batch_ref' in props.query), '查看全部批次不把 selected_batch_ref 写回筛选 query');
    assert.equal(props.chainQuery.resource_ref, undefined, '查看全部批次同步清除旧资源筛选');
    assert.equal(batchReads()[batchReadsBeforeAll].q.selected_batch_ref, undefined, '点击查看全部批次后的请求不再夹带旧 selected_batch_ref');
    assert.equal(props.selectedBatchRef, batchRef, '查看全部批次后自动选中结案批次');
    assert(chain() && text(chain()).replace(/\s+/g, '').includes('B1·工序安排差异'), '自动选中的结案批次立刻展开工序链');
    assert.equal(operationReads().at(-1).q.batch_ref, batchRef);
    assert.equal(operationReads().at(-1).q.resource_ref, undefined, '自动选中的结案批次工序链不再携带旧资源筛选');
    assert.equal(operationReads().at(-1).q.change_kind, 'all', '零调整时工序链默认读全部工序');
    assert(nodes(chain()).some(node => node.props['data-decision-operation'] === operationRef), '清除旧资源筛选后真实拉出 B1 结案工序');
    const closedText = visibleText(chain()), fullClosedText = text(chain()).replace(/\s+/g, ' ');
    assert(closedText.includes('已结案退出') && closedText.includes('移除安排') && closedText.includes('排产状态变化'), closedText);
    assert(closedText.replace(/\s+/g, '').includes('设备：设备1·人员：人员1'), closedText);
    assert(fullClosedText.includes('当前保存的需求') && fullClosedText.includes('已报完工工序') && fullClosedText.includes('固定对照需求') && fullClosedText.includes('本次新排') && fullClosedText.includes('准备 0.5 小时') && fullClosedText.includes('加工 1.5 小时') && fullClosedText.includes('归档工序标准记录') && fullClosedText.includes('实际开工') && !fullClosedText.includes('准备 0 小时'), fullClosedText);
    const closedRowNode = nodes(chain()).find(node => node.props['data-decision-operation'] === operationRef);
    const closedSelectedBtn = nodes(closedRowNode).find(node => node.type === 'button' && text(node).trim() === '查看当前甘特');
    const closedRefBtn = nodes(closedRowNode).find(node => node.type === 'button' && text(node).trim() === '查看对照甘特');
    assert.equal(closedSelectedBtn.props.disabled, true, '已结案工序 drill.selected 为空时禁用查看当前甘特');
    assert.equal(closedSelectedBtn.props.title, '当前方案不含该已结案工序');
    assert.equal(closedRefBtn.props.disabled, false, '正式基准下已结案工序仍可查看对照甘特');
    for (const kind of ['removed', 'status_changed']) {
      nodes(chain()).find(node => node.type === 'select' && node.props['aria-label'] === '选中批次工序变化类型').props.onChange({ target: { value: kind } }); await render();
      assert(chain(), '切到' + kind + '时工序链不收起');
      assert.equal(operationReads().at(-1).q.change_kind, kind);
      assert(nodes(chain()).some(node => node.props['data-decision-operation'] === operationRef), '结案工序在' + kind + '明细里出现');
    }
    const allSelects = () => nodes(tree).filter(node => node.type === 'select');
    assert(allSelects().length >= 6 && allSelects().every(node => node.props.disabled === false), '就绪时批次与工序链筛选下拉框均可用');
    props.stale = true; await render();
    assert(allSelects().length >= 6 && allSelects().every(node => node.props.disabled === true), '切换基准过渡展示（stale=true）期间禁用批次与工序链全部筛选排序下拉框');
    props.stale = false; await render();
    assert(allSelects().every(node => node.props.disabled === false), '退出过渡展示后筛选排序下拉框恢复可用');
  }
  const calls = [], state = hooks();
  const paneCtx2 = createSandbox({
    react: state.React,
    stubs: {
      'resource-contract.js': {},
      'RunDecisionAPI.js': { ...API, decisionDetails: async (run, q, section) => { calls.push(clone(q)); if (calls.length === 1) throw new Error('读取失败'); return detailsFixture(section, q); } },
    },
  });
  const paneMod2 = runFiles(paneCtx2, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'shared/session/query.js', 'BatchContract.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunOperationEffort.jsx', 'RunDecisionDetails.jsx']);
  const detailsMod = paneMod2('RunDecisionDetails.jsx');
  const props = { result: payload, section: 'delivery', query: {}, onQuery: next => { props.query = next; }, ...detailPaneDefaults };
  let tree;
  async function render() {
    for (let i = 0; i < 3; i++) { tree = state.render(() => detailsMod.Pane(props)); state.flush(); await turns(); }
  }
  await render();
  assert.equal(calls.length, 1); assert(nodes(tree).some(node => node.type === 'error-box' && node.props.error));
  assert.equal(calls[0].delivery_filter, 'attention'); assert.equal(calls[0].change_kind, 'all'); assert.equal(calls[0].sort, 'current_priority');
  nodes(tree).find(node => node.type === 'button' && node.props.icon === 'refresh-cw').props.onClick(); await render();
  assert.equal(calls.length, 2, '第 1 页无 snapshot 的首读失败，刷新必须重新发送请求');
  assert(!nodes(tree).some(node => node.type === 'error-box' && node.props.error));
  props.query = { ...API.detailScope(runRef, query, 'batches'), batch_ref: batchRef, page: 1 };
  props.result = { ...clone(payload), data: { ...clone(data), scope: comparisonScope({ comparison_mode: 'admission_official' }), baseline: clone(officialBaseline) } };
  await render();
  assert.equal(calls.at(-1).comparison_mode, 'admission_official');
  assert.equal(calls.at(-1).reference_candidate_ref, undefined, '恢复的候选明细参数转正式比较后清除旧候选基准');
  assert.equal(calls.at(-1).batch_ref, batchRef, '比较模式变化仍保留批次筛选');
  props.section = 'differences'; props.query = {}; props.selectedBatchRef = batchRef; await render();
  assert.equal(calls.at(-1).delivery_filter, 'all'); assert.equal(calls.at(-1).change_kind, 'changed'); assert.equal(calls.at(-1).selected_batch_ref, batchRef, '差异页通过独立锚保留同一批次，列表筛选与锚分别回显');
  const deferred = detailsFixture('batches').data, finish = '2026-10-01T13:45:12.250';
  Object.assign(deferred.items[0], { batch_id: 'B-001', quantity: 1, priority: 'normal', due_date: '2026-10-05', due_state: 'specified', due_issue: null });
  deferred.items[0].before = { operation_count: 2, scheduled_operation_count: 1, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 1, completion_state: 'deferred', planned_finish: null, partial_planned_finish: finish, risk: 'unknown', delay_hours: null };
  deferred.items[0].after = clone(deferred.items[0].before);
  Object.assign(deferred.items[0], { finish_delta_hours: null, delay_delta_hours: null, operation_change_count: 1, operation_unknown_count: 0, operation_changes_state: 'complete', attention_kinds: ['deferred'] });
  const selected = [], master = expand(h(detailsMod.BatchList, { data: deferred, difference: true, selectedRef: batchRef, onSelect: ref => selected.push(ref) }));
  const masterText = visibleText(master).replace(/\s+/g, ' ');
  assert(masterText.includes('1 道工序有变化') && masterText.includes('批次末端 差值待确认'), '双侧待料无整批完工时末端差值待确认并保留中间工序变化');
  assert(!masterText.includes('道工序差值待确认') && !masterText.includes('预计按期'), '已计入变化的工序不重复记作未知，待料缺项保留真实未知交付');
  nodes(master).find(row => row.type === 'button').props.onClick(); assert.equal(selected.at(-1), batchRef);
  const opSample = detailsFixture('operations', { comparison_mode: 'admission_official' }).data.items[0], chainOperatorRef = '7'.repeat(48);
  const singleEffort = { ...clone(opSample.effort), target_quantity: 1, remaining_quantity: 1, standard_total_hours: 1 };
  const singleSideEffort = side => ({ ...clone(side), target_quantity: 1, execution_target_quantity: 1, remaining_quantity: 1, processing_standard_hours: 0.5, required_standard_hours: 1, standard: clone(singleEffort) });
  const arrangement = (start, end) => ({ row_ref: rowRef, start, end, machine: { ref: resourceRef, label: '设备 1' }, operator: { ref: chainOperatorRef, label: '人员 1' }, supplier: null, source: 'internal', locked: false, occupied_segments: [], data_gaps: [] });
  const known = { operation_ref: operationRef, batch_ref: batchRef, batch_label: 'B-001', part_label: '零件', sequence: 1, process_label: '车削', piece_id: null, quantity: 1,
    before: arrangement('2026-10-01T11:06:00', '2026-10-01T13:00:00'),
    after: arrangement('2026-10-01T11:10:48', '2026-10-01T13:00:00'),
    before_state: { status: 'arranged', reason: null }, after_state: { status: 'arranged', reason: null }, start_delta_hours: 0.08, end_delta_hours: 0, status_changed: false, machine_changed: false, operator_changed: false, supplier_changed: false, source_changed: false, changed_fields: ['start'], change_kinds: ['moved'],
    runtime_effort: { before: singleSideEffort(opSample.runtime_effort.before), after: singleSideEffort(opSample.runtime_effort.after) }, effort: clone(singleEffort), constraints: { execution_state: 'unreported', data_quality: 'complete', protected_at_admission: false, selected_locked: false, reference_locked: false, known_completed_quantity: 0, remaining_quantity: 1, first_actual_start: null, confirmed_finish: null, reasons: [] }, data_gaps: [], drill: deferred.items[0].drill };
  const deferredSideEffort = side => ({ ...clone(side), target_quantity: null, quantity_basis: 'unknown', execution_target_quantity: 1, remaining_quantity: 1, allocation_state: 'deferred', requirement_role: 'not_scheduled', setup_state: 'unknown', setup_standard_hours: null, processing_standard_hours: null, required_standard_hours: null, state: 'unavailable', data_gaps: [{ code: 'runtime_requirement_not_constructed', field: 'runtime_requirement', message: '工序未进入本次排槽需求构造，实际标准需求未知。' }], standard: clone(singleEffort) });
  const unknown = { ...clone(known), operation_ref: missingOperationRef, sequence: 2, before: null, after: null, before_state: { status: 'deferred', reason: { code: 'material_deferred', message: '排产时因缺料保留为待料未排。' } }, after_state: { status: 'deferred', reason: { code: 'input_operation_skipped', message: '缺料未安排：该工序物料未齐套。' } }, start_delta_hours: null, end_delta_hours: null, status_changed: false, machine_changed: null, operator_changed: null, supplier_changed: null, source_changed: null, changed_fields: [], change_kinds: ['unchanged'], runtime_effort: { before: deferredSideEffort(opSample.runtime_effort.before), after: deferredSideEffort(opSample.runtime_effort.after) } };
  const chainData = { ...deferred, scope: comparisonScope({ comparison_mode: 'admission_official' }), baseline: clone(officialBaseline), items: [known, unknown] }, savedChain = clone(chainData), chain = expand(h(detailsMod.OperationChain, { data: chainData, difference: true }));
  assert.equal(nodes(chain).filter(row => row.props['data-decision-operation']).length, 2, '完整工序链保留已安排与待料工序');
  assert(!text(chain).includes('查看未安排工序'), '工序行不渲染批次级查看未安排工序入口');
  const batchDrill = { ...deferred.items[0].drill.selected }; delete batchDrill.operation_ref;
  const drillTargets = [], drillState = hooks(), drillCtx = createSandbox({
    react: drillState.React,
    stubs: {
      'resource-contract.js': {},
      'RunDecisionAPI.js': { ...API, decisionDetails: async () => detailsFixture('operations') },
    },
  });
  const drillDetailsMod = runFiles(drillCtx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'shared/session/query.js', 'BatchContract.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunOperationEffort.jsx', 'RunDecisionDetails.jsx'])('RunDecisionDetails.jsx');
  const renderBatchChain = batch => drillState.render(() => expand(h(drillDetailsMod.BatchChain, { result: payload, batch, difference: false, query: {}, onQuery() {}, onDrill: target => drillTargets.push(target), headingRef: { current: null }, enabled: false })));
  const deferredBatch = { ...clone(deferred.items[0]), drill: { ...clone(deferred.items[0].drill), selected: batchDrill } };
  nodes(renderBatchChain(deferredBatch)).find(row => row.type === 'button' && text(row) === '查看未安排工序').props.onClick();
  assert.deepEqual(clone(drillTargets[0]), { ...batchDrill, candidate_tab: 'unplanned' }, '待料未排批次钻取携带 candidate_tab=unplanned');
  assert.equal('detail_tab' in drillTargets[0], false, '未安排工序钻取不含错误的 detail_tab');
  const ordinaryBatch = { ...clone(deferredBatch), after: { ...clone(deferredBatch.after), ordinary_unscheduled_operation_count: 1, deferred_operation_count: 0 } };
  nodes(renderBatchChain(ordinaryBatch)).find(row => row.type === 'button' && text(row) === '查看未安排工序').props.onClick();
  assert.deepEqual(clone(drillTargets[1]), { ...batchDrill, candidate_tab: 'unplanned' }, '普通未排批次钻取携带 candidate_tab=unplanned');
  assert.equal('detail_tab' in drillTargets[1], false);
  const completeBatch = { ...clone(deferredBatch), after: { ...clone(deferredBatch.after), ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0 } };
  assert(!nodes(renderBatchChain(completeBatch)).some(row => row.type === 'button' && text(row) === '查看未安排工序'), '工序已排齐的批次不显示查看未安排工序按钮');
  const batchUnplanned = referenceFixture(); batchUnplanned.data.unplanned_operations = [{ operation_ref: operationRef, batch_ref: batchRef, batch_label: 'B-001', part_label: '零件', sequence: 1, process_label: '车削', piece_id: null, data_gaps: [], row_ref: null, occupied_machine_refs: [], occupied_operator_refs: [], occupied_segments: [], reason: { message: '保存记录中的未安排工序' } }]; batchUnplanned.data.unplanned_operation_count = 1;
  const drilledWorkspace = await candidateWorkspace(drillTargets[0], batchUnplanned);
  assert.equal(nodes(drilledWorkspace.tree).find(node => node.props.id === 'rc-detail-tab-unplanned').props['aria-selected'], true, '接收端候选工作区消费 candidate_tab=unplanned 切到未安排工序页签');
  const summaryTree = expand(h(detailsMod.Summary, { data: deferred }));
  assert(text(summaryTree).replace(/\s+/g, ' ').includes('双方都已排齐 · 1 批'), '共同已排齐批次使用标量计数展示');
  assert(nodes(chain).some(row => row.props.title && row.props.title.includes('11:10:48')), '变化安排保留真实秒值');
  const knownRow = nodes(chain).find(row => row.props['data-decision-operation'] === operationRef);
  assert(visibleText(knownRow).includes('时间移动') && !visibleText(knownRow).includes('差值待确认'), '两侧都已排的工序展示时间移动，资源变化已知');
  const unknownRow = nodes(chain).find(row => row.props['data-decision-operation'] === missingOperationRef);
  const unknownVisible = visibleText(unknownRow).replace(/\s+/g, ' ');
  assert(unknownVisible.includes('待料未排') && unknownVisible.includes('持平') && unknownVisible.includes('开始 差值待确认') && unknownVisible.includes('结束 差值待确认') && unknownVisible.includes('排产时因缺料保留为待料未排。') && unknownVisible.includes('缺料未安排：该工序物料未齐套。'), '双侧均待料未排保留状态持平、未知时间差与真实原因');
  assert.deepEqual(clone(chainData), savedChain, '时间轴和阅读布局保留保存DTO原值');
  const absentChainData = clone(chainData);
  absentChainData.scope.reference = { kind: 'admission_official', baseline_ref: null };
  absentChainData.scope.reference_state = 'absent';
  absentChainData.baseline = { ...clone(officialBaseline), baseline_ref: null, plan_ref: null, version: null, state: 'absent', source_candidate_ref: null, source_run_ref: null };
  absentChainData.items = [{ ...clone(known), before: null, before_state: { status: 'unavailable', reason: { code: 'arrangement_source_unavailable', message: '该来源没有产出可查看的任务安排。' } }, status_changed: null, machine_changed: null, operator_changed: null, supplier_changed: null, source_changed: null, changed_fields: [], change_kinds: ['unknown'], start_delta_hours: null, end_delta_hours: null, drill: { selected: known.drill.selected, reference: null } }];
  const absentChain = expand(h(detailsMod.OperationChain, { data: absentChainData, difference: true }));
  const absentTimeline = nodes(absentChain).find(node => node.props.className === 'rd-chain-timeline');
  assert(absentTimeline.props['aria-label'].includes('固定对照：比较基准缺失') && !absentTimeline.props['aria-label'].includes('固定对照：未安排'), '无比较基准时时间轴读屏文案统一为比较基准缺失');
}
function completionFixture(q = {}, state = 'complete') {
  // The batch list belongs to the current candidate itself (selected_candidate_ref); there is no second anchor.
  q = API.completionScope(runRef, { ...query, ...q });
  const refs = Array.from({ length: 21 }, (_, index) => (index + 100).toString(16).padStart(48, '0'));
  const savedMetric = { ...metric, value: 0, known_subtotal: 0 };
  const metrics = Object.fromEntries(prepKeys.map(key => [key, clone(savedMetric)]));
  const remaining = state === 'ordinary' ? 1 : 0;
  const drill = remaining ? { run_ref: runRef, candidate_ref: q.selected_candidate_ref, selected_candidate_ref: q.selected_candidate_ref, reference_candidate_ref: first, comparison_mode: 'candidates', resource_view: q.resource_view, range_start, range_end, comparison_tab: 'preparation', detail_query: { work_scope: 'remaining' } } : null;
  let items = refs.map((batch_ref, index) => {
    const closedOut = state === 'closed_out' && index === 0;
    const unfinished = state !== 'complete' && state !== 'closed_out' && index === 0, count = unfinished && state === 'ordinary' ? 1 : 0;
    return { batch_ref, batch_label: 'B-' + String(index + 1).padStart(3, '0'), part_no: 'P-001', part_label: null, quantity: 1,
      completion_state: unfinished && state === 'unknown' ? 'unknown' : unfinished ? 'incomplete' : 'complete', schedule_complete: !unfinished,
      delivery_source: closedOut ? 'closed_out_actual' : 'planned',
      scheduled_operation_count: closedOut ? 0 : 1, unplanned_operation_count: count, deferred_operation_count: 0,
      remaining_work: { operation_count: count, metrics: clone(metrics) }, issues: unfinished ? [state === 'unknown' ? 'operations_missing' : 'operations_unscheduled'] : [],
      remaining_drill: count ? { ...clone(drill), detail_query: { work_scope: 'remaining', batch_ref } } : null };
  });
  const closedOut = items.filter(row => row.delivery_source === 'closed_out_actual');
  const incomplete = items.filter(row => row.schedule_complete !== true), complete = items.filter(row => row.schedule_complete === true && row.delivery_source !== 'closed_out_actual'), ordinary = items.filter(row => row.completion_state === 'incomplete'), unknown = items.filter(row => row.completion_state === 'unknown');
  const summary = { ...clone(completionScope), state: incomplete.length ? state === 'unknown' ? 'unavailable' : 'partial' : 'complete', source_available: true,
    complete_batch_count: complete.length, closed_out_batch_count: closedOut.length, incomplete_batch_count: incomplete.length, ordinary_incomplete_batch_count: ordinary.length, deferred_batch_count: 0, unknown_batch_count: unknown.length,
    unplanned_operation_count: remaining, deferred_operation_count: 0,
    remaining_work: { operation_count: remaining, unplanned_operation_count: remaining, deferred_operation_count: 0, metrics: clone(metrics) }, drill };
  items = items.filter(row => q.completion_filter === 'all' || q.completion_filter === 'complete' && row.schedule_complete === true && row.delivery_source !== 'closed_out_actual' || q.completion_filter === 'closed_out' && row.delivery_source === 'closed_out_actual' || q.completion_filter === 'unfinished' && row.schedule_complete !== true || q.completion_filter === 'ordinary' && row.completion_state === 'incomplete' || q.completion_filter === 'unknown' && row.completion_state === 'unknown');
  if (q.order === 'desc') items.reverse();
  const total = items.length;
  return { ...clone(payload), data: { run_ref: runRef, scope: { ...clone(data.scope), selected_candidate_ref: q.selected_candidate_ref, batch_count: refs.length }, baseline: clone(data.baseline),
    candidate: { candidate_ref: q.selected_candidate_ref, label: '完成集合成员' },
    source: { role: 'completion_anchor', grain: 'full_admission_per_candidate_batch', candidate_ref: q.selected_candidate_ref, available: true, reason: null },
    filters: { section: 'completion-batches', completion_filter: q.completion_filter, sort: q.sort, order: q.order },
    summary, items: items.slice((q.page - 1) * q.size, q.page * q.size), page: { number: q.page, size: q.size, total, pages: Math.max(1, Math.ceil(total / q.size)), has_more: q.page * q.size < total }, metric_version: 'decision-preparation-v4' } };
}
async function completionContracts() {
  const q = { ...query, selected_candidate_ref: recommended, completion_filter: 'complete' }, read = value => readCompletionBatches(value, runRef, q);
  const one = completionFixture(q), two = completionFixture({ ...q, page: 2, snapshot_ref: snapshot }), all = completionFixture({ ...q, size: 50 });
  assert.deepEqual(await read(one), clone(one.data));
  assert.deepEqual(await readCompletionBatches(two, runRef, { ...q, page: 2, snapshot_ref: snapshot }), clone(two.data));
  assert.deepEqual(await readCompletionBatches(all, runRef, { ...q, size: 50 }), clone(all.data));
  assert.throws(() => API.completionScope(runRef, { range_start, range_end }), /请选择要查看批次安排的方案/, '批次清单必须显式选择当前方案');
  const remainingQuery = { ...q, completion_filter: 'ordinary' }, remaining = completionFixture(remainingQuery, 'ordinary');
  assert.deepEqual(await readCompletionBatches(remaining, runRef, remainingQuery), clone(remaining.data));
  const unknownQuery = { ...q, completion_filter: 'unknown' }, unknown = completionFixture(unknownQuery, 'unknown');
  const unknownRead = await readCompletionBatches(unknown, runRef, unknownQuery);
  assert.deepEqual(unknownRead, clone(unknown.data));
  const closedOutQuery = { ...q, completion_filter: 'closed_out' }, closedOutPayload = completionFixture(closedOutQuery, 'closed_out');
  const closedOutRead = await readCompletionBatches(closedOutPayload, runRef, closedOutQuery);
  assert.deepEqual(closedOutRead, clone(closedOutPayload.data));
  // Coverage 与 Recommendation 同口径展示应排批次分母与已结案退出批次数。
  const closedOutCandidate = clone(candidates[0]);
  closedOutCandidate.coverage.delivery = { complete_batch_count: 1, closed_out_batch_count: 1, batch_count: 2, deferred_batch_count: 0 };
  const coverageText = text(expand(h(D.Coverage, { candidate: closedOutCandidate }))).replace(/\s+/g, ' ');
  assert(coverageText.includes('工序已排齐 1 / 1 批') && coverageText.includes('已结案退出 1 批'), coverageText);
  const closedOutScope = { ...clone(completionScope), complete_batch_count: 1, closed_out_batch_count: 1, incomplete_batch_count: 0, deferred_batch_count: 0, unplanned_operation_count: 0, deferred_operation_count: 0 };
  assert.equal(Terms.completion_summary(closedOutScope), '1 批工序已排齐；1 批已结案退出');
  const evidenceText = text(expand(h(RecommendationMod.CompletionEvidence, { scope: closedOutScope, data, candidateRef: recommended, onSupport: () => {} }))).replace(/\s+/g, ' ');
  assert(evidenceText.includes('已结案退出 1 批'), evidenceText);
  // The pane reads RunDecisionAPI.completionBatches itself; this ownership check answers it on the module object.
  const state = hooks(), calls = [], links = [];
  const compCtx = createSandbox({
    react: state.React,
    stubs: {
      'RunDecisionAPI.js': { ...API, completionBatches: (run, value, signal) => { calls.push({ value: clone(value), signal }); return Promise.resolve(completionFixture(value, value.completion_filter === 'ordinary' ? 'ordinary' : value.completion_filter === 'closed_out' ? 'closed_out' : 'complete')); } },
    },
  });
  const compMod = runFiles(compCtx, ['shared/session/query.js', 'RunDecisionCompletion.jsx']);
  const props = { result: clone(payload), query: { completion_filter: 'complete' }, enabled: true,
    onQuery: value => { props.query = value; }, onSupport: value => links.push(value) };
  let tree;
  async function render() { for (let i = 0; i < 3; i++) { tree = state.render(() => expand(compMod('RunDecisionCompletion.jsx').Pane(props))); state.flush(); await turns(); } }
  await render();
  assert.equal(calls[0].value.selected_candidate_ref, third, '工序安排锚点由共同当前方案派生'); assert(!('completion_candidate_ref' in calls[0].value), '批次清单请求不带第二条候选选择');
  assert(!nodes(tree).some(row => row.type === 'button' && row.props.icon === 'search'), '零剩余工序不生成活动剩余需求跳转');
  assert(!nodes(tree).some(row => row.type === 'details' && row.props.className === 'rd-completion-demand'), '零剩余工序不生成默认需求入口');
  assert(nodes(tree).some(row => row.props['data-completion-metric']), '零剩余的原metric仍保留在原生数量资料中');
  nodes(tree).find(row => row.type === 'pager').props.onPage(2); await render();
  assert.equal(calls.at(-1).value.page, 2); assert.equal(calls.at(-1).value.snapshot_ref, snapshot);
  props.result.data.scope.selected_candidate_ref = first; bindRecommendationScope(props.result); props.query = { ...props.query, page: 1 }; delete props.query.snapshot_ref; await render();
  assert.equal(calls.at(-1).value.page, 1); assert.equal(calls.at(-1).value.snapshot_ref, undefined); assert.equal(calls.at(-1).value.selected_candidate_ref, first);
  assert.equal(props.query.completion_candidate_ref, undefined, '工序安排叶不保存第二条候选选择');
  nodes(tree).find(row => row.type === 'select' && row.props.value === 'complete').props.onChange({ target: { value: 'closed_out' } }); await render();
  assert.equal(calls.at(-1).value.completion_filter, 'closed_out');
  const closedOutRow = nodes(tree).find(row => row.type === 'tr' && row.props['data-completion-batch']);
  const closedOutRowText = visibleText(closedOutRow).replace(/\s+/g, ' ');
  assert(closedOutRowText.includes('已结案退出') && closedOutRowText.includes('本次不排（已完工退出）') && !closedOutRowText.includes('已排 0 道') && !closedOutRowText.includes('工序已排齐'), closedOutRowText);
  assert(text(tree).replace(/\s+/g, ' ').includes('已结案退出 1 批'), '工序安排摘要展示已结案退出批次数');
  nodes(tree).find(row => row.type === 'select' && row.props.value === 'closed_out').props.onChange({ target: { value: 'ordinary' } }); await render();
  nodes(tree).find(row => row.type === 'button' && row.props.icon === 'search' && typeof row.props.onClick === 'function').props.onClick();
  assert.equal(links.at(-1).candidate_ref, first); assert.equal(links.at(-1).drill.detail_query.work_scope, 'remaining');
  props.enabled = false; await render();
  assert(!tree, '停用后不渲染比较内容'); assert(calls.at(-1).signal.aborted, '折叠集合取消挂起的同源读取');
  const closed = expand(h(comparisonWorkspace({ decisionSummary: () => payload }), { ...workspaceDefaults, initialContext: { run_ref: runRef, candidate_ref: third } }));
  assert(!nodes(closed).some(row => row.props['data-completion-anchor']), '总览集合默认折叠，首屏不读取集合明细');
}
async function processPaneContracts() {
  const closed = expand(h(comparisonWorkspace({ decisionSummary: () => payload }), { ...workspaceDefaults, initialContext: original }));
  assert(!nodes(closed).some(node => node.props['data-process-anchor']), '默认交期页不读取过程reader');
  const leaf = { open: true, process_candidate_ref: first, record_kind: 'progress', sort: 'event_index', order: 'desc', page: 2, size: 20, snapshot_ref: snapshot };
  const context = { ...original, comparison_tab: 'process', detail_queries: { process: leaf, 'difference-chain': { page: 3, snapshot_ref: 't'.repeat(32) } } }, targets = [];
  const mainState = hooks(), mainQueries = [], mainReads = { ...API };
  const mainCtx = createSandbox({
    react: mainState.React,
    stubs: {
      'RunDecisionProcess.jsx': { Pane: 'process-pane' },
      'RunDecisionAPI.js': mainReads,
      'RunDecisionCompletion.jsx': { Pane: 'completion-pane' },
    },
  });
  const mainMod = runFiles(mainCtx, ['RunDecisionComparison.jsx']);
  const mainComp = mainMod('RunDecisionComparison.jsx');
  const mainProps = { initialContext: context, runHistoryReturn, onNavigate: (page, value) => targets.push({ page, value }), renderAdoption: (ref, metadata) => h('adoption', { candidateRef: ref, ...metadata }), renderTrial: () => null };
  Object.assign(mainReads, { decisionSummary: (run, value) => {
    mainQueries.push(clone(value)); const next = clone(payload); next.data.scope.selected_candidate_ref = value.selected_candidate_ref || third;
    if (value.comparison_mode === 'admission_official') { next.data.scope = comparisonScope(value); next.data.baseline = clone(officialBaseline); }
    else { next.data.scope.reference.candidate_ref = value.reference_candidate_ref || first; next.data.baseline.candidate_ref = next.data.scope.reference.candidate_ref; next.data.baseline.label = next.data.candidates.find(row => row.candidate_ref === next.data.scope.reference.candidate_ref).label; }
    return bindRecommendationScope(next);
  } });
  mainReads.decision = (run, value) => mainReads.decisionSummary(run, value);
  let main, mainRaw;
  const renderMain = () => { mainRaw = mainState.render(() => mainComp.Workspace(mainProps)); main = expand(mainRaw); mainState.flush(); };
  renderMain();
  // Changing the viewed candidate keeps the process source anchor and record filters, and releases the old page snapshot.
  const normalizedLeaf = { open: true, process_candidate_ref: first, record_kind: 'progress', sort: 'event_index', order: 'desc', page: 1, size: 20 };
  nodes(nodes(main).find(node => node.props['data-decision-candidate'] === first)).find(node => node.props.className === 'rd-candidate-choice').props.onClick(); renderMain();
  assert.equal(mainQueries.at(-1).selected_candidate_ref, first); assert.equal(mainQueries.at(-1).reference_candidate_ref, first);
  assert.equal(nodes(main).find(node => node.type === 'adoption').props.candidateRef, first, '在过程页切换查看方案进入共同工作区，采用对象随之更新');
  assert.equal(nodes(main).find(node => node.type === 'adoption').props.candidateDisplay.label, data.candidates[0].label);
  assert.equal(nodes(main).find(node => node.props.className === 'rd-recommend-cause').children[0], data.selection_basis.explanation.headline, '切换共同查看方案保留保存的推荐原因');
  const savedContext = clone(remembered.at(-1)); nodes(main).find(node => node.type === 'button' && text(node) === '看甘特').props.onClick();
  assert.equal(targets.at(-1).page, 'gantt'); assert.equal(targets.at(-1).value.candidate_ref, first);
  assert.equal(targets.at(-1).value.return_to.context.candidate_ref, first); assert.equal(targets.at(-1).value.return_to.context.reference_candidate_ref, first);
  assert.deepEqual(clone(targets.at(-1).value.return_to.context), savedContext, '过程甘特返回同一共同方案、固定对照、窗口及记录筛选');
  assert.deepEqual(clone(targets.at(-1).value.return_to.context.detail_queries.process), normalizedLeaf);
  nodes(main).find(node => node.props['aria-label'] === '候选比较基准').props.onChange({ target: { value: 'admission_official' } }); renderMain();
  assert.equal(mainQueries.at(-1).comparison_mode, 'admission_official'); assert.equal(mainQueries.at(-1).reference_candidate_ref, undefined); assert.equal(mainQueries.at(-1).selected_candidate_ref, first, '同一对照入口切正式基准时保留共同查看对象');
  nodes(main).find(node => node.props['aria-label'] === '候选比较基准').props.onChange({ target: { value: first } }); renderMain();
  assert.equal(mainQueries.at(-1).comparison_mode, 'candidates'); assert.equal(mainQueries.at(-1).reference_candidate_ref, first);
  nodes(main).find(node => node.props.className === 'rd-official rd-data-source').props.onToggle({ currentTarget: { open: true } }); renderMain();
  nodes(mainRaw).find(node => node.type === mainComp.CandidateFacts).props.onCompletion(data.candidates[2], 'deferred'); renderMain();
  const completion = nodes(main).find(node => node.type === 'completion-pane');
  assert.equal(completion.props.result.data.scope.selected_candidate_ref, third); assert.equal(completion.props.query.completion_filter, 'deferred'); assert.equal(completion.props.query.completion_candidate_ref, undefined);
  assert.equal(nodes(main).find(node => node.type === 'adoption').props.candidateRef, third, '打开目标工序安排同步共同当前方案与采用对象');
  const returned = await candidateWorkspace(targets.at(-1).value, referenceFixture());
  nodes(returned.tree).find(node => node.type === 'button' && text(node) === '返回方案对比').props.onClick();
  assert.deepEqual(clone(returned.links.at(-1).context), savedContext, '真实候选甘特返回入口沿用原过程叶，不切到保存推荐');
}
async function processTransportContracts() {
  // The captured unified process answer travels through the real RunDecisionAPI.process and APSWorkbenchTransport.
  const processRaw = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/unified_process_http.json'), 'utf8'));
  const native = processRaw.decision_summary, nativeRun = native.run.run_ref, nativeCandidate = native.scope.selected_candidate_ref;
  const envelope = value => ({ ok: true, schema_version: 1, data: value, warnings: [], meta: { request_ref: '1'.repeat(32), source: 'production', time_basis: 'factory_local', snapshot_ref: snapshot, as_of: '2026-10-15T02:00:00' } });
  const calls = network.calls, responses = [], process = processRaw.process_by_objective.min_tardiness;
  routes[DECISION + '/**'] = () => responses.shift();
  const q = API.processScope(nativeRun, { selected_candidate_ref: nativeCandidate, objective: 'min_tardiness', snapshot_ref: snapshot });
  responses.push(envelope(process)); const read = await API.process(nativeRun, q);
  assert.deepEqual(clone(read.data), process, '真实共同优化过程经过传输层信封校验与快照绑定');
  const params = calls.at(-1).url.searchParams;
  assert.equal(calls.at(-1).url.pathname, '/api/workbench/v1/scheduling/runs/' + nativeRun + '/decision/process');
  assert.equal(params.get('snapshot_ref'), snapshot); assert.equal(params.get('objective'), 'min_tardiness'); assert.equal(params.get('page'), '1');
  assert.equal(params.get('selected_candidate_ref'), nativeCandidate); assert.equal(params.get('process_candidate_ref'), nativeCandidate, '过程来源默认取当前查看方案');
  for (const format of ['csv', 'xlsx']) {
    responses.push(file(format === 'xlsx' ? Uint8Array.from([0x50, 0x4b, 0x03, 0x04, 0x00]) : '﻿saved process',
      format === 'csv' ? 'text/csv' : 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
      { 'Content-Disposition': "attachment; filename*=UTF-8''" + encodeURIComponent('排产方案对比.' + format), 'X-Workbench-Run-Ref': nativeRun, 'X-Workbench-Snapshot-Ref': snapshot, 'X-Workbench-Row-Count': '69' }));
    const exported = await API.decisionExport(nativeRun, { ...q, record_kind: 'progress', sort: 'event_index', order: 'desc', page: 2, size: 50 }, snapshot, format, undefined, 'process');
    assert.equal(exported.filename, '排产方案对比.' + format); assert.equal(exported.row_count, 69);
    const sent = calls.at(-1).url.searchParams;
    assert.equal(sent.get('filter_section'), 'process'); assert.equal(sent.get('process_candidate_ref'), nativeCandidate); assert.equal(sent.get('record_kind'), 'progress'); assert.equal(sent.get('sort'), 'event_index');
    assert.equal(sent.get('objective'), 'min_tardiness'); assert.equal(sent.get('selected_candidate_ref'), nativeCandidate); assert.equal(sent.get('snapshot_ref'), snapshot);
    assert.equal(sent.has('page'), false); assert.equal(sent.has('size'), false, '过程导出覆盖所选方向全部保存页');
  }
}
async function transportContracts() {
  const calls = network.calls, start = calls.length, request = index => calls[start + index], responses = [];
  routes[DECISION + '/**'] = () => responses.shift();
  // Backend export (core/services/workbench/run/decision_export.py): attachment with its own filename, magic bytes and three business headers.
  const exportFile = (format, rowCount, snapshotRef = snapshot) => file(format === 'xlsx' ? Uint8Array.from([0x50, 0x4b, 0x03, 0x04, 0x00]) : '﻿fixture',
    format === 'xlsx' ? 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' : 'text/csv',
    { 'Content-Disposition': "attachment; filename*=UTF-8''" + encodeURIComponent('排产方案对比.' + format), 'X-Workbench-Run-Ref': runRef, 'X-Workbench-Snapshot-Ref': snapshotRef, 'X-Workbench-Row-Count': rowCount });
  const batchQuery = { ...query, batch_ref: batchRef, change_kind: 'later', sort: 'batch_id', order: 'asc', snapshot_ref: snapshot };
  for (const page of [1, 2]) { const admittedBatch = API.detailScope(runRef, { ...batchQuery, page }, 'batches'); responses.push(detailsFixture('batches', admittedBatch)); await API.decisionDetails(runRef, admittedBatch, 'batches'); }
  assert.equal(request(0).url.pathname, '/api/workbench/v1/scheduling/runs/' + runRef + '/decision/batches');
  assert.equal(request(1).url.searchParams.get('snapshot_ref'), request(0).url.searchParams.get('snapshot_ref'), '翻页沿用同一明细筛选快照');
  assert.equal(request(1).url.searchParams.get('page'), '2'); assert.equal(request(1).url.searchParams.get('batch_ref'), batchRef);
  const exportQuery = { ...batchQuery, page: 2, size: 50, filter_section: 'batches' };
  responses.push(exportFile('xlsx', '21')); const detailExport = await API.decisionExport(runRef, exportQuery, snapshot, 'xlsx', undefined, 'all');
  assert.equal(detailExport.filename, '排产方案对比.xlsx'); assert.equal(detailExport.row_count, 21, '导出文件名与行数取后端附件和业务头');
  const exported = calls.at(-1).url.searchParams;
  assert.equal(exported.get('snapshot_ref'), snapshot); assert.equal(exported.get('filter_section'), 'batches'); assert.equal(exported.get('batch_ref'), batchRef);
  assert.equal(exported.has('page'), false); assert.equal(exported.has('size'), false, '明细导出读取当前筛选全部页');
  const formalQuery = { comparison_mode: 'admission_official', selected_candidate_ref: third, batch_ref: batchRef, range_start, range_end };
  responses.push(referenceFixture(formalQuery)); await API.referenceWorkspace(runRef, formalQuery);
  assert.equal(calls.at(-1).url.pathname, '/api/workbench/v1/scheduling/runs/' + runRef + '/decision/reference-workspace');
  assert.equal(calls.at(-1).url.searchParams.get('selected_candidate_ref'), third); assert.equal(calls.at(-1).url.searchParams.get('batch_ref'), batchRef);
  responses.push(summaryPayload); const summary = await API.decisionSummary(runRef, query);
  assert.equal(calls.at(-1).url.pathname, '/api/workbench/v1/scheduling/runs/' + runRef + '/decision/summary');
  assert.equal(calls.at(-1).url.searchParams.get('range_start'), range_start); assert.equal(calls.at(-1).url.searchParams.get('range_end'), range_end);
  const reads = calls.length;
  responses.push(exportFile('csv', '21', summary.meta.snapshot_ref));
  assert.equal((await API.decisionExport(runRef, query, summary.meta.snapshot_ref, 'csv')).filename, '排产方案对比.csv');
  assert.equal(calls.length, reads + 1, '摘要令牌直接导出，前置完整概览零请求');
  assert.equal(calls.at(-1).url.pathname, '/api/workbench/v1/scheduling/runs/' + runRef + '/decision/export');
  assert.equal(calls.at(-1).url.searchParams.get('snapshot_ref'), summary.meta.snapshot_ref);
  const savedResources = { resource_kind: 'operator', grain: 'day', pressure_threshold: 0.8, page: 2, heatmap_page: 2,
    snapshot_ref: 'r'.repeat(32), heatmap_mode: 'after', day_resource_ref: '0'.repeat(48), day_page: 2 };
  const combined = resourceWorkspaceFixture(summaryPayload, savedResources), controller = new AbortController();
  responses.push(combined); const resourceWorkspace = await API.resourceWorkspace(runRef, { ...query, snapshot_ref: snapshot }, savedResources, controller.signal);
  assert.deepEqual(clone(resourceWorkspace), clone(combined));
  const resourceRequest = calls.at(-1), params = resourceRequest.url.searchParams;
  assert.equal(resourceRequest.url.pathname, '/api/workbench/v1/scheduling/runs/' + runRef + '/decision/resource-workspace');
  assert.equal(params.get('snapshot_ref'), snapshot); assert.equal(params.get('resource_snapshot_ref'), savedResources.snapshot_ref, '摘要和旧资源 token 在各自字段传递');
  assert.equal(params.get('resource_kind'), 'operator'); assert.equal(params.get('pressure_threshold'), '0.8'); assert.equal(params.get('page'), '2'); assert.equal(params.get('heatmap_page'), '2');
  for (const key of ['heatmap_mode', 'day_resource_ref', 'day_page']) assert.equal(params.has(key), false, '呈现状态不带入服务查询：' + key);
  assert.equal(resourceRequest.method, 'GET'); assert.equal(resourceRequest.init.cache, 'no-store'); assert.equal(resourceRequest.init.credentials, 'same-origin');
  assert.equal(resourceRequest.signal.aborted, false);
  // An embedded failure is left to the resource tab, which parses it at the single failure point (APSWorkbenchTransport.envelopeFailure).
  const embedded = clone(combined.data.resource_result), parsed = Transport.envelopeFailure(embedded, embedded.status);
  assert.deepEqual([parsed.code, parsed.status], ['snapshot_stale', 409]);
  embedded.error.fields = [{}]; assert.equal(Transport.envelopeFailure(embedded, embedded.status).code, 'invalid_response', '内嵌失败的字段错误形态不合法时按无效响应处理');
  // The embedded resource read lives only in data; the old top-level placement is an envelope the transport rejects.
  responses.push({ ...summaryPayload, resource_query: combined.data.resource_query, resource_result: combined.data.resource_result });
  await assert.rejects(() => API.resourceWorkspace(runRef, query, savedResources), error => error.code === 'invalid_response', '信封顶层多出资源字段时整份拒绝');
}
async function unifiedGenerationContracts() {
  const raw = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/unified_generation_http.json'), 'utf8'));
  const savedRun = raw.candidate_catalog.run_ref, savedCandidate = raw.candidate_workspace.candidate.candidate_ref;
  const names = ['resource-contract.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'RunGenerationContract.js', 'PointContract.js',
    'GanttGraph.js', 'RunCandidateAPI.js', 'RunJobAPI.js', 'RunAdoptionAPI.js',
    'RunCandidateControls.jsx', 'RunDecisionExport.jsx', 'RunDecisionRecommendation.jsx', 'RunDecisionComparison.jsx'];
  const outputs = compile({
    sources: names.map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })) }).outputs;
  const ugCtx = createSandbox();
  browser(ugCtx, network); loadTransport(ugCtx);
  const ugMod = runFiles(ugCtx, names);
  const ugCandidateAPI = ugMod('RunCandidateAPI.js').default;
  const ugCandidateControls = ugMod('RunCandidateControls.jsx').default;
  const ugComparison = ugMod('RunDecisionComparison.jsx').default;
  const ugRecommendation = ugMod('RunDecisionRecommendation.jsx').default;
  // The capture saved public data bodies. This harness supplies the opaque transport metadata.
  const envelope = value => ({ ok: true, schema_version: 1, data: value, warnings: [], meta: { request_ref: '1'.repeat(32),
    source: 'production', time_basis: 'factory_local', snapshot_ref: snapshot, as_of: '2026-10-15T02:00:00' } });
  const catalog = envelope(raw.candidate_catalog), workspace = envelope(raw.candidate_workspace);
  let catalogAnswer = catalog, workspaceAnswer = workspace;
  routes['GET /api/workbench/v1/scheduling/runs/*/candidates'] = () => catalogAnswer;
  routes['GET /api/workbench/v1/scheduling/candidates/*/workspace'] = () => workspaceAnswer;
  assert.deepEqual((await ugCandidateAPI.catalog(savedRun, {})).data, raw.candidate_catalog);
  assert.deepEqual((await ugCandidateAPI.workspace(savedCandidate, {})).data, raw.candidate_workspace);
  const algorithm = raw.candidate_workspace.generation.algorithm;
  assert.deepEqual(algorithm.target_objectives, ['min_overdue', 'min_tardiness', 'min_changeover'], '真实 canonical JSON 往返保留保存的主目标优先顺序');
  const { evaluations: _evaluations, ...algorithmSummary } = algorithm;
  assert.deepEqual(algorithmSummary, raw.adopted_plan_workspace.provenance.algorithm, '真实候选和正式采用计划沿同一份共同算法元数据摘要');
  const metadataTree = expand(h(ugCandidateControls.GenerationMetadata, { value: algorithm, runRef: savedRun }));
  assert.equal(nodes(metadataTree).find(node => node.props['data-first-found-elapsed-ms'] !== undefined).props['data-first-found-elapsed-ms'], algorithm.first_found_elapsed_ms);
  assert(text(metadataTree).includes('共同优化') && text(metadataTree).includes('代表方向'));
  const identity = envelope({ candidate_ref: savedCandidate, run_ref: savedRun, label: raw.candidate_workspace.candidate.label, status: 'completed' });
  // The lightweight identity read goes through the real RunCandidateAPI.identity and APSWorkbenchTransport.
  const identityAnswers = [identity], start = network.calls.length, owner = new AbortController();
  routes['GET /api/workbench/v1/scheduling/candidates/*/identity'] = () => identityAnswers.shift();
  assert.deepEqual(clone(await ugCandidateAPI.identity(savedCandidate, owner.signal)), identity);
  const calls = network.calls.slice(start);
  assert.equal(calls.length, 1); assert(calls[0].path.endsWith('/candidates/' + savedCandidate + '/identity') && !calls[0].path.includes('/workspace'));
  assert.equal(calls[0].init.cache, 'no-store'); assert.equal(calls[0].init.credentials, 'same-origin');
  await assert.rejects(() => ugCandidateAPI.identity('invalid-ref'));
  // Component ownership: the Workspace's identity lookup and summary read are answered on its own API module objects.
  const state = hooks(), lookups = [], summaries = [];
  const uiCtx = createSandbox({
    react: state.React,
    stubs: {
      'shared/session/query.js': defaultQueryStub,
      'RunCandidateAPI.js': { ...ugCandidateAPI, identity: (reference, signal) => { lookups.push({ reference, signal }); return identity; },
        workspace: () => { throw new Error('比较入口的运行编号查找只调用轻量 identity'); } },
      'RunDecisionAPI.js': { ...API, decisionSummary: (reference, query) => { summaries.push({ reference, query }); return null; } },
    },
  });
  vm.runInContext(outputs.find(output => output.path === 'RunDecisionComparison.jsx').code, uiCtx, { filename: 'RunDecisionComparison.jsx' });
  const uiWorkspace = uiCtx.__wbRuntime.getModule('RunDecisionComparison.jsx').Workspace;
  const props = { ...workspaceDefaults, initialContext: { candidate_ref: savedCandidate } };
  state.render(() => uiWorkspace(props)); state.flush(); state.render(() => uiWorkspace(props));
  assert.equal(lookups.length, 1); assert.equal(summaries[0].reference, savedRun, '仅候选编号打开比较页由轻量身份结果取得 run_ref');
  const processRaw = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/unified_process_http.json'), 'utf8'));
  const native = processRaw.decision_summary, nativeRun = native.run.run_ref, nativeCandidate = native.scope.selected_candidate_ref;
  assert.deepEqual(await readDecisionSummary(envelope(native), nativeRun, { selected_candidate_ref: nativeCandidate }), clone(native));
  for (const [objective, process] of Object.entries(processRaw.process_by_objective)) {
    assert.deepEqual(await readProcess(envelope(process), nativeRun, { selected_candidate_ref: nativeCandidate, objective }), clone(process));
    assert.deepEqual(Object.keys(process.summary).sort(), ['elapsed_ms', 'first_complete_elapsed_ms', 'first_improvement_elapsed_ms', 'last_improvement_elapsed_ms'].sort());
    assert.equal(process.summary.last_improvement_elapsed_ms, null, '真实快速生成未改善，按保存事实显示');
  }
  assert.deepEqual(await readProcess(envelope(processRaw.process_by_objective.min_tardiness), nativeRun, {}), clone(processRaw.process_by_objective.min_tardiness));
  assert.throws(() => API.processScope(nativeRun, { objective: 'unknown_objective' }), /优化方向/);
  assert.throws(() => API.processScope(nativeRun, { process_candidate_ref: 'bad' }), /方案/);
  const controlledRaw = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/unified_process_controlled.json'), 'utf8'));
  assert.equal(controlledRaw.provenance.actual_http, false); assert.equal(controlledRaw.provenance.solver_calls, 0);
  const improved = controlledRaw.improvement, improvementQuery = { ...improved.filters,
    selected_candidate_ref: improved.scope.selected_candidate_ref, reference_candidate_ref: improved.scope.reference.candidate_ref };
  delete improvementQuery.section;
  const acceptedImprovement = await readProcess(envelope(improved), improved.run_ref, improvementQuery);
  assert.deepEqual(acceptedImprovement, clone(improved), '真实metrics→SharedSearch→build_shared_process→projection经传输层原样读取');
  assert.deepEqual(improved.progress.points.map(point => [point.elapsed_ms, point.flags]), [[10, ['first_valid', 'first_expected_complete']], [15, ['strict_improvement']], [100, ['final']]]);
  const curveState = hooks(), curveCtx = createSandbox({ react: curveState.React });
  const curveMod = runFiles(curveCtx, ['RunDecisionProcessChart.jsx']);
  const curveProps = { progress: acceptedImprovement.progress, objective: acceptedImprovement.selected_objective, scopes: acceptedImprovement.scopes,
    elapsedMs: acceptedImprovement.summary.elapsed_ms, lastImprovementElapsedMs: acceptedImprovement.summary.last_improvement_elapsed_ms };
  let curveTree; const renderCurve = () => { curveTree = curveState.render(() => expand(curveMod('RunDecisionProcessChart.jsx').Chart(curveProps))); };
  renderCurve(); assert.equal(nodes(curveTree).find(node => node.props['data-process-last-improvement-ms'] !== undefined).props['data-process-last-improvement-ms'], 15);
  assert.deepEqual(nodes(curveTree).filter(node => node.type === 'option').map(node => text(node).replace(/\s+/g, '')),
    ['算法超期批次（批次）', '算法加权拖期（小时）', '算法总拖期（小时）', '已排跨度（小时）', '算法工种切换（次）'], '观察指标的名称与单位直接取保存的评分字段');
  const improvementButton = nodes(curveTree).find(node => node.type === 'button' && text(node).includes('改善阶段'));
  assert.equal(improvementButton.props.disabled, false); assert(text(improvementButton).includes('15 毫秒'));
  assert(nodes(curveTree).some(node => node.type === 'circle' && node.props['data-progress-flags'] === 'strict_improvement'), '真实15ms改善点标签显示');
  improvementButton.props.onClick(); renderCurve(); assert.equal(curveTree.props['data-process-window'], 'improvements');
  assert.equal(nodes(curveTree).filter(node => node.type === 'circle' && node.props['data-progress-flags'] === 'final').length, 0, '改善阶段采用15ms真实截止，100ms final留在全过程');
  const noGain = processRaw.process_by_objective.min_overdue;
  Object.assign(curveProps, { progress: noGain.progress, objective: noGain.selected_objective, scopes: noGain.scopes, elapsedMs: noGain.summary.elapsed_ms,
    lastImprovementElapsedMs: noGain.summary.last_improvement_elapsed_ms });
  renderCurve(); assert.equal(curveTree.props['data-process-window'], 'full'); assert(!nodes(curveTree).some(node => node.props['data-process-last-improvement-ms'] !== undefined));
  assert.equal(nodes(curveTree).find(node => node.type === 'button' && text(node).includes('改善阶段')).props.disabled, true, '真实native无改善采用null事实');
  const sampled = controlledRaw.sampled_improvement, sampledQuery = { ...sampled.filters,
    selected_candidate_ref: sampled.scope.selected_candidate_ref, reference_candidate_ref: sampled.scope.reference.candidate_ref };
  delete sampledQuery.section;
  const acceptedSampled = await readProcess(envelope(sampled), sampled.run_ref, sampledQuery);
  assert.deepEqual(acceptedSampled, clone(sampled)); assert.equal(controlledRaw.sampled_provenance.actual_http, false);
  assert.equal(controlledRaw.sampled_provenance.decoder_calls, 0); assert(!sampled.progress.points.some(point => point.flags.includes('strict_improvement')), '实际sampler将999ms改善点和1000ms final放入同桶，保留final');
  assert.deepEqual(sampled.progress.points.map(point => point.elapsed_ms), [10, 1000]); assert.equal(sampled.summary.first_improvement_elapsed_ms, 999); assert.equal(sampled.summary.last_improvement_elapsed_ms, 999);
  Object.assign(curveProps, { progress: acceptedSampled.progress, objective: acceptedSampled.selected_objective, scopes: acceptedSampled.scopes,
    elapsedMs: acceptedSampled.summary.elapsed_ms, lastImprovementElapsedMs: acceptedSampled.summary.last_improvement_elapsed_ms });
  renderCurve(); assert.equal(nodes(curveTree).find(node => node.props['data-process-last-improvement-ms'] !== undefined).props['data-process-last-improvement-ms'], 999);
  const sampledWindow = nodes(curveTree).find(node => node.type === 'button' && text(node).includes('改善阶段'));
  assert.equal(sampledWindow.props.disabled, false); assert(text(sampledWindow).includes('999 毫秒'), '抽样省略末改善点仍显示真实保存时刻');
  sampledWindow.props.onClick(); renderCurve(); assert.equal(curveTree.props['data-process-window'], 'improvements');
  assert.equal(nodes(curveTree).filter(node => node.type === 'circle' && node.props['data-progress-flags'] === 'final').length, 0);
  const withoutInitial = { ...acceptedSampled.progress, points: acceptedSampled.progress.points.map(point => ({ ...point, flags: point.flags.filter(flag => flag !== 'first_valid') })) };
  Object.assign(curveProps, { progress: withoutInitial, objective: acceptedSampled.selected_objective, scopes: acceptedSampled.scopes,
    elapsedMs: acceptedSampled.summary.elapsed_ms, lastImprovementElapsedMs: acceptedSampled.summary.last_improvement_elapsed_ms });
  renderCurve();
  nodes(curveTree).find(node => node.type === 'select' && node.props['aria-label'] === '计算过程观察指标').props.onChange({ target: { value: 'makespan_hours' } });
  renderCurve();
  assert.equal(curveTree.props['data-process-metric'], 'makespan_hours', '缺少first_valid锚点时切换次要指标不抛错');
  // These card-count variants exercise presentation only; they reuse the captured business facts.
  for (const count of [1, 2, 3]) {
    const shown = clone(native); shown.candidates = Array.from({ length: count }, (_, index) => ({ ...clone(native.candidates[0]),
      candidate_ref: String(index + 80).padStart(48, '0'), representative_objectives: index === 0 ? ['min_overdue', 'min_tardiness'] : ['min_changeover'] }));
    const cards = expand(h(ugComparison.CandidateTable, { data: shown, selectedRef: shown.candidates[0].candidate_ref, referenceRef: nativeCandidate, onSelect: () => {} }));
    assert.equal(cards.props['data-unified-candidates'], count); assert.equal(nodes(cards).filter(node => node.props['data-decision-candidate']).length, count);
    assert(text(cards).includes('交期优先 · 拖期更轻') && text(cards).includes('推荐'), '合并代表方向与保存的推荐标记共同显示');
  }
  const partial = clone(native); partial.candidates[0].representative_objectives = []; partial.candidates[0].label = '算法选中的部分结果';
  const partialCards = expand(h(ugComparison.CandidateTable, { data: partial, onSelect: () => {} }));
  assert.equal(text(nodes(partialCards).find(node => node.props.className === 'rd-candidate-choice-heading').children[0]), '算法选中的部分结果', '未知评分的合法空代表方向保留保存名称');
  const weighted = clone(native); weighted.selection_basis.primary_objective = 'min_weighted_tardiness';
  Object.assign(weighted.candidates[0].metrics.weighted_tardiness_hours, { value: null, known_subtotal: 7, known_count: 2, unknown_count: 1, total_count: 3, state: 'partial' });
  const weightedCards = expand(h(ugComparison.CandidateTable, { data: weighted, onSelect: () => {} }));
  const weightedMetric = nodes(weightedCards).find(node => node.props['data-card-metric'] === 'weighted_tardiness_hours');
  assert(weightedMetric && text(weightedMetric).includes('已知加权拖期') && text(weightedMetric).includes('7'));
  const weightedText = text(weightedMetric).replace(/\s+/g, ' ');
  assert(weightedText.includes('计算时保存的批次优先级') && weightedText.includes('2 / 3') && weightedText.includes('1 批待确认'), '加权主要指标展示已知小计、保存优先级依据和覆盖范围');
  const evidence = expand(h(ugRecommendation.SelectionEvidence, { basis: native.selection_basis, data: native }));
  assert(text(evidence).includes('主目标') && !text(evidence).includes('健康比较原方案'), '新版推荐展示真实业务规则');
  assert(nodes(evidence).some(node => node.type === 'reference' && (node.props.value === native.selection_basis.selected_candidate_ref || node.props.entries && Object.values(node.props.entries).includes(native.selection_basis.selected_candidate_ref))), '推荐详情保留永久编号');
  const compareState = hooks(), compareQueries = [], returns = [], display = clone(native), fullDisplay = clone(processRaw.decision_overview);
  assert.deepEqual(await readDecision(envelope(processRaw.decision_overview), nativeRun, { selected_candidate_ref: nativeCandidate }), clone(processRaw.decision_overview));
  for (const container of [display, fullDisplay]) container.candidates.push(...[first, third].map((reference, index) => ({ ...clone(container.candidates[0]), candidate_ref: reference,
    label: ['拖期更轻代表方案', '切换更少代表方案'][index], selection_role: [], representative_objectives: [['min_tardiness'], ['min_changeover']][index] })));
  const compareReads = { ...API };
  const compareCtx = createSandbox({
    react: compareState.React,
    stubs: {
      'RunDecisionAPI.js': compareReads,
      'RunDecisionProcess.jsx': { Pane: 'process-pane' },
      'RunDecisionResources.jsx': { Pane: 'resource-pane' },
      'RunDecisionDetails.jsx': { Pane: 'detail-pane' },
      'RunDecisionCompletion.jsx': { Pane: 'completion-pane' },
      'shared/session/query.js': defaultQueryStub,
    },
  });
  vm.runInContext(outputs.find(output => output.path === 'RunDecisionComparison.jsx').code, compareCtx, { filename: 'RunDecisionComparison.jsx' });
  const compareComp = compareCtx.__wbRuntime.getModule('RunDecisionComparison.jsx');
  const readDisplay = (reference, q, full = false) => { compareQueries.push(clone(q)); const value = clone(full ? fullDisplay : display);
    value.scope.selected_candidate_ref = q.selected_candidate_ref || nativeCandidate;
    value.scope.resource_view = q.resource_view; value.scope.comparison_mode = q.comparison_mode;
    value.scope.reference.candidate_ref = q.reference_candidate_ref || nativeCandidate; return envelope(value); };
  const compareProps = { initialContext: { run_ref: nativeRun, candidate_ref: nativeCandidate, reference_candidate_ref: nativeCandidate, comparison_tab: 'process',
      detail_queries: { process: { objective: 'min_changeover', process_candidate_ref: first, page: 2, size: 20, snapshot_ref: snapshot } } },
    onNavigate: (page, context) => returns.push({ page, context }), renderAdoption: reference => h('adoption', { candidateRef: reference }), renderTrial: () => null, runHistoryReturn: workspaceDefaults.runHistoryReturn };
  Object.assign(compareReads, { decisionSummary: readDisplay, resourceWorkspace: (reference, q, saved) => resourceWorkspaceFixture(readDisplay(reference, q), saved), decision: (reference, q) => readDisplay(reference, q, true) });
  let compareTree, compareRaw;
  const renderCompare = () => { compareRaw = compareState.render(() => compareComp.Workspace(compareProps)); compareTree = expand(compareRaw); compareState.flush(); };
  const processLeaf = () => nodes(compareTree).find(node => node.type === 'process-pane').props;
  renderCompare(); assert.equal(processLeaf().query.process_candidate_ref, first); assert.equal(processLeaf().query.objective, 'min_changeover'); assert.equal(processLeaf().query.page, 2, '新版甘特返回保留独立过程来源页');
  processLeaf().onQuery({ ...processLeaf().query, objective: 'min_tardiness', page: 1 }); renderCompare();
  assert.equal(compareQueries.at(-1).selected_candidate_ref, nativeCandidate); assert.equal(compareQueries.at(-1).reference_candidate_ref, nativeCandidate);
  nodes(nodes(compareTree).find(node => node.props['data-decision-candidate'] === third)).find(node => node.props.className === 'rd-candidate-choice').props.onClick(); renderCompare();
  assert.equal(compareQueries.at(-1).selected_candidate_ref, third); assert.equal(processLeaf().query.process_candidate_ref, first); assert.equal(processLeaf().query.objective, 'min_tardiness');
  nodes(compareTree).find(node => node.props['aria-label'] === '候选比较基准').props.onChange({ target: { value: first } }); renderCompare();
  nodes(compareTree).find(node => node.props.id === 'rd-tab-resources').props.onClick(); renderCompare();
  nodes(compareTree).find(node => node.type === 'resource-pane').props.onView('full_candidate'); renderCompare();
  assert.equal(compareQueries.at(-1).selected_candidate_ref, third); assert.equal(compareQueries.at(-1).reference_candidate_ref, first); assert.equal(processLeaf().query.objective, 'min_tardiness');
  nodes(compareTree).find(node => node.type === 'button' && text(node) === '看甘特').props.onClick();
  assert.equal(returns.at(-1).context.candidate_ref, third); assert.equal(returns.at(-1).context.return_to.context.detail_queries.process.process_candidate_ref, first);
  assert.equal(returns.at(-1).context.return_to.context.detail_queries.process.objective, 'min_tardiness'); assert.equal(nodes(compareTree).find(node => node.type === 'adoption').props.candidateRef, third, '采用对象继续绑定当前查看方案');
  nodes(compareTree).find(node => node.props.className === 'rd-official rd-data-source').props.onToggle({ currentTarget: { open: true } }); renderCompare();
  nodes(compareRaw).find(node => node.type === compareComp.CandidateFacts).props.onProcess(display.candidates[0]); renderCompare();
  assert.equal(compareQueries.at(-1).selected_candidate_ref, third); assert.equal(processLeaf().query.process_candidate_ref, nativeCandidate, '候选保存依据定位来源保持查看和采用对象');
  const processState = hooks(), processCalls = [];
  const paneCtx = createSandbox({
    react: processState.React,
    stubs: {
      'RunDecisionAPI.js': { ...API, process: (reference, q) => { processCalls.push(clone(q)); return envelope(processRaw.process_by_objective[q.objective || native.selection_basis.primary_objective]); } },
      'shared/session/query.js': defaultQueryStub,
    },
  });
  const paneMod = runFiles(paneCtx, ['RunDecisionProcessChart.jsx', 'RunDecisionProcess.jsx']);
  const paneProps = { result: envelope(native), query: {}, enabled: true, onQuery: value => { paneProps.query = value; } };
  let paneTree; const renderProcess = () => { paneTree = processState.render(() => expand(paneMod('RunDecisionProcess.jsx').Pane(paneProps))); processState.flush(); };
  renderProcess(); nodes(paneTree).find(node => node.props['aria-label'] === '优化方向').props.onChange({ target: { value: 'min_changeover' } }); renderProcess();
  assert.equal(processCalls.at(-1).objective, 'min_changeover'); assert.equal(processCalls.at(-1).selected_candidate_ref, nativeCandidate); assert.equal(processCalls.at(-1).process_candidate_ref, nativeCandidate);
  assert.equal(nodes(paneTree).filter(node => node.props['data-unified-count']).length, 6, '共同真实计数只显示一次');
  for (const [key, label] of [['skipped_requests', '跳过执行次数'], ['request_count', '不同计算请求']]) {
    const countRow = nodes(paneTree).find(node => node.props['data-unified-count'] === key);
    assert.equal(text(nodes(countRow).find(node => node.type === 'dt')), label);
    assert.equal(text(nodes(countRow).find(node => node.type === 'dd')), String(processRaw.process_by_objective.min_changeover.counts[key]), '统计名称同步保留保存值');
  }
  assert(text(paneTree).includes('本次预算内未探索此方向') && nodes(paneTree).filter(node => node.type === 'circle' && node.props['data-progress-event-index'] !== undefined).length > 0, '真实未探索方向仍有共同初始评价点');
  {
    const asyncState = hooks(), pendingReads = [];
    asyncState.React.createElement = (type, props, ...children) => ({
      type,
      key: props && props.key !== undefined ? props.key : null,
      props: props || {},
      children: children.flat(Infinity)
    });
    const listeners = { focusin: new Set(), pointerdown: new Set() };
    const doc = {
      body: { type: 'body', props: {} },
      documentElement: { type: 'html', props: {} },
      activeElement: null,
      addEventListener(type, fn) { listeners[type].add(fn); },
      removeEventListener(type, fn) { listeners[type].delete(fn); },
      dispatch(type, target) { for (const fn of [...listeners[type]]) fn({ type, target }); }
    };
    doc.body.ownerDocument = doc; doc.documentElement.ownerDocument = doc;
    const walkDom = el => !el || typeof el !== 'object' ? [] : [el, ...(el.children || []).flatMap(walkDom)];
    let prevRoot = null;
    const syncDom = (vnode, parent = null, slotKey = 'root') => {
      if (vnode === null || vnode === undefined || typeof vnode === 'boolean') return null;
      if (typeof vnode !== 'object') return vnode;
      const activeWasInside = !parent && prevRoot ? prevRoot.contains(doc.activeElement) : false;
      const cache = parent ? parent._slots : (syncDom._rootSlots || (syncDom._rootSlots = new Map()));
      let el = cache.get(slotKey);
      if (!el || el.type !== vnode.type) {
        el = { type: vnode.type, props: {}, children: [], ownerDocument: doc, _slots: new Map(),
          getAttribute(name) { return this.props[name] === undefined ? null : String(this.props[name]); },
          contains(target) { return walkDom(this).includes(target); },
          closest(selector) {
            if (selector !== '[data-process-candidate]') throw new Error('Unsupported closest selector: ' + selector);
            for (let cur = this; cur; cur = cur.parent) if (cur.props && cur.props['data-process-candidate']) return cur;
            return null;
          },
          querySelector(selector) {
            if (selector === ':scope > summary') return this.children.find(child => child && child.type === 'summary') || null;
            const labelMatch = /^\[aria-label="([^"]+)"\]:not\(:disabled\)$/.exec(selector);
            if (labelMatch) return walkDom(this).find(node => node.props && node.props['aria-label'] === labelMatch[1] && !node.disabled) || null;
            const candidateMatch = /^\[data-process-candidate="([^"]+)"\] button:not\(:disabled\)$/.exec(selector);
            if (candidateMatch) {
              const row = walkDom(this).find(node => node.props && node.props['data-process-candidate'] === candidateMatch[1]);
              return row ? walkDom(row).find(node => node.type === 'button' && !node.disabled) || null : null;
            }
            throw new Error('Unsupported querySelector: ' + selector);
          },
          focus() { if (this.disabled) return; doc.activeElement = this; doc.dispatch('focusin', this); }
        };
        if (vnode.type === 'details') el.open = Boolean(vnode.props.open);
      }
      el.parent = parent; el.props = vnode.props;
      const nextDisabled = Boolean(vnode.props.disabled);
      if (nextDisabled && doc.activeElement === el) doc.activeElement = doc.body;
      el.disabled = nextDisabled;
      if (vnode.props.ref && typeof vnode.props.ref === 'object') vnode.props.ref.current = el;
      const nextSlots = new Map(), nextChildren = [];
      vnode.children.forEach((child, index) => {
        if (child === null || child === undefined || typeof child === 'boolean') return;
        if (typeof child !== 'object') { nextChildren.push(child); return; }
        const childKey = child.key !== null && child.key !== undefined ? 'key:' + child.key : 'idx:' + index;
        const mounted = syncDom(child, el, childKey);
        nextSlots.set(childKey, mounted);
        nextChildren.push(mounted);
      });
      el.children = nextChildren;
      el._slots = nextSlots;
      if (!parent) {
        syncDom._rootSlots = new Map([[slotKey, el]]);
        if (activeWasInside && !el.contains(doc.activeElement)) doc.activeElement = doc.body;
        prevRoot = el;
      }
      return el;
    };
    const Pager = ({ label, page = 1, pages, disabled, onPage }) => asyncState.React.createElement('nav', { className: 'wb-pager', 'aria-label': label + '分页', page, pages, disabled },
      asyncState.React.createElement('button', { type: 'button', 'aria-label': label + '上一页', disabled: Boolean(disabled || page <= 1), onClick: () => onPage(page - 1) }, '上一页'),
      asyncState.React.createElement('button', { type: 'button', 'aria-label': label + '下一页', disabled: Boolean(disabled || !pages || page >= pages), onClick: () => onPage(page + 1) }, '下一页'));
    const asyncCtx = createSandbox({
      react: asyncState.React,
      stubs: {
        'ResourceControls.jsx': { ...baseStubs['ResourceControls.jsx'], Pager },
        'RunDecisionAPI.js': { ...API, process: (_ref, q, signal) => new Promise((resolve, reject) => pendingReads.push({ q: clone(q), signal, resolve, reject })) },
      },
    });
    const asyncMod = runFiles(asyncCtx, ['shared/session/query.js', 'RunDecisionProcessChart.jsx', 'RunDecisionProcess.jsx']);
    const makeProcessPage = async q => {
      const objectiveName = q.objective || 'min_overdue';
      const base = clone(processRaw.process_by_objective[objectiveName]);
      const pageNumber = q.page || 1, size = q.size || 20, total = 45;
      const firstCandidate = base.candidates[0];
      base.candidates = [firstCandidate, { ...firstCandidate, candidate_ref: first, label: '切换更少方案' }];
      const anchorRef = q.process_candidate_ref || nativeCandidate;
      base.candidate = base.candidates.find(row => row.candidate_ref === anchorRef);
      base.source_event = base.candidate.search_evidence_ref.source_event_id ? base.source_event : null;
      base.budget.objectives[objectiveName].action_count = total;
      base.bridges = [{ search_objective: 'min_tardiness', phase: 'bridge', before_entry_id: 1, after_entry_id: 2, elapsed_ms: 5, started_elapsed_ms: 10, finished_elapsed_ms: 15, same_arrangement: false, decoder_executed: true, reference_kind: 'parent_order', source_event_id: 1 }];
      const itemCount = Math.min(size, Math.max(0, total - (pageNumber - 1) * size));
      const templateAction = base.items[0];
      base.items = Array.from({ length: itemCount }, (_, idx) => ({ ...templateAction, action_id: (pageNumber - 1) * size + idx + 1 }));
      base.filters = { section: 'process', process_candidate_ref: anchorRef, objective: objectiveName, record_kind: q.record_kind || 'attempts', sort: q.sort || 'rank', order: q.order || 'asc' };
      base.page = { number: pageNumber, size, total, pages: Math.max(1, Math.ceil(total / size)), has_more: pageNumber * size < total };
      const res = envelope(base); await readProcess(res, nativeRun, q); return res;
    };
    const asyncProps = { result: envelope(native), query: { objective: 'min_overdue' }, enabled: true, onQuery: value => { asyncProps.query = value; } };
    let rootDom;
    const renderOnce = () => { rootDom = syncDom(asyncState.render(() => expand(asyncMod('RunDecisionProcess.jsx').Pane(asyncProps)))); asyncState.flush(); return rootDom; };
    const settleAsync = async () => { for (let i = 0; i < 3; i++) { renderOnce(); await turns(); } return rootDom; };
    const findSourceShell = () => walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-facts' && text(node.querySelector(':scope > summary')) === '当前候选来源与方向记录');
    await settleAsync();
    assert.equal(pendingReads.length, 1);
    pendingReads[0].resolve(await makeProcessPage(pendingReads[0].q));
    await settleAsync();
    const recordsShell = walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-records');
    const toolsShell = walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-record-tools');
    const objectiveSelect = walkDom(rootDom).find(node => node.props && node.props['aria-label'] === '优化方向');
    const pagerShell = walkDom(rootDom).find(node => node.props && node.props.className === 'wb-pager');
    const catalogShell = walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-catalog');
    const stagesShell = walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-stages');
    const sourceShell = findSourceShell();
    const findCoverageShell = () => walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-facts' && text(node.querySelector(':scope > summary')) === '进展记录说明');
    const findOriginShell = () => walkDom(sourceShell).find(node => node !== sourceShell && node.props && node.props.className === 'rd-process-facts' && text(node.querySelector(':scope > summary')) === '实际生成与派工');
    const findBridgesShell = () => walkDom(sourceShell).find(node => node !== sourceShell && node.props && node.props.className === 'rd-process-facts' && text(node.querySelector(':scope > summary')).startsWith('参考排法接续'));
    const coverageShell = findCoverageShell(), originShell = findOriginShell(), bridgesShell = findBridgesShell();
    const nextBtn = walkDom(rootDom).find(node => node.props && node.props['aria-label'] === '优化过程记录下一页');
    const prevBtn = walkDom(rootDom).find(node => node.props && node.props['aria-label'] === '优化过程记录上一页');
    assert(recordsShell && toolsShell && objectiveSelect && pagerShell && catalogShell && stagesShell && sourceShell && coverageShell && originShell && bridgesShell && nextBtn && prevBtn);
    assert.equal(recordsShell.open, false); assert.equal(catalogShell.open, false); assert.equal(stagesShell.open, false); assert.equal(sourceShell.open, false);
    assert.equal(coverageShell.open, false); assert.equal(originShell.open, false); assert.equal(bridgesShell.open, false);
    recordsShell.open = true; catalogShell.open = true; stagesShell.open = true; sourceShell.open = true;
    coverageShell.open = true; originShell.open = true; bridgesShell.open = true;
    assert.equal(walkDom(rootDom).some(node => node.props && node.props['data-process-action'] === 1), true);
    nextBtn.focus(); assert.strictEqual(doc.activeElement, nextBtn);
    nextBtn.props.onClick();
    renderOnce();
    assert.strictEqual(walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-records'), recordsShell, '翻页加载期间计算明细外壳保持挂载');
    assert.strictEqual(walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-record-tools'), toolsShell, '翻页加载期间记录筛选工具栏保持挂载');
    assert.strictEqual(walkDom(rootDom).find(node => node.props && node.props['aria-label'] === '优化方向'), objectiveSelect, '翻页加载期间优化方向选择器保持挂载');
    assert.strictEqual(walkDom(rootDom).find(node => node.props && node.props.className === 'wb-pager'), pagerShell, '翻页加载期间分页器保持挂载');
    assert.strictEqual(walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-catalog'), catalogShell, '翻页加载期间候选来源定位外壳保持挂载');
    assert.strictEqual(walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-stages'), stagesShell, '翻页加载期间当前方向阶段外壳保持挂载');
    assert.strictEqual(findSourceShell(), sourceShell, '翻页加载期间当前候选来源与方向记录外壳保持挂载');
    assert.strictEqual(findCoverageShell(), coverageShell, '翻页加载期间进展记录说明外壳保持挂载');
    assert.strictEqual(findOriginShell(), originShell, '翻页加载期间实际生成与派工外壳保持挂载');
    assert.strictEqual(findBridgesShell(), bridgesShell, '翻页加载期间参考排法接续外壳保持挂载');
    assert.equal(recordsShell.open, true); assert.equal(catalogShell.open, true); assert.equal(stagesShell.open, true); assert.equal(sourceShell.open, true);
    assert.equal(coverageShell.open, true); assert.equal(originShell.open, true); assert.equal(bridgesShell.open, true);
    assert(text(stagesShell).includes('正在等待当前方向阶段。'));
    assert(text(sourceShell).includes('正在等待候选来源与方向记录。'));
    assert(text(coverageShell).includes('正在等待进展记录说明。'));
    assert(text(originShell).includes('正在等待实际生成与派工。'));
    assert(text(bridgesShell).includes('正在等待参考排法接续。'));
    assert.equal(walkDom(rootDom).some(node => node.props && node.props['data-process-action'] !== undefined), false, '翻页加载期间清空旧页记录行');
    assert.equal(objectiveSelect.props.disabled, true);
    assert.equal(text(objectiveSelect).trim(), '正在读取保存的优化过程。');
    assert(!text(objectiveSelect).includes('切换更少'), '优化方向加载占位不混用候选卡片简称');
    assert.equal(pagerShell.props.page, 2); assert.equal(pagerShell.props.pages, undefined); assert.equal(pagerShell.props.disabled, true);
    assert.strictEqual(doc.activeElement, doc.body, '下一页按钮在加载期禁用后焦点落回body');
    await settleAsync();
    assert.equal(pendingReads.length, 2);
    pendingReads[1].resolve(await makeProcessPage(pendingReads[1].q));
    await settleAsync();
    assert.strictEqual(walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-records'), recordsShell);
    assert.strictEqual(walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-catalog'), catalogShell);
    assert.strictEqual(walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-stages'), stagesShell);
    assert.strictEqual(findSourceShell(), sourceShell);
    assert.strictEqual(findCoverageShell(), coverageShell);
    assert.strictEqual(findOriginShell(), originShell);
    assert.strictEqual(findBridgesShell(), bridgesShell);
    assert.equal(recordsShell.open, true); assert.equal(catalogShell.open, true); assert.equal(stagesShell.open, true); assert.equal(sourceShell.open, true);
    assert.equal(coverageShell.open, true); assert.equal(originShell.open, true); assert.equal(bridgesShell.open, true);
    assert.equal(text(bridgesShell.querySelector(':scope > summary')).replace(/\s+/g, ' '), '参考排法接续 · 1 项');
    assert.equal(walkDom(bridgesShell).some(node => node.props && node.props.className === 'wb-table rd-process-bridge-table'), true);
    const bridgeReference = walkDom(bridgesShell).find(node => node.props && node.props.entries && '参考方式' in node.props.entries);
    assert.equal(bridgeReference.props.entries['参考方式'], '沿用已有排法顺序', '参考方式取词表的中文叫法，不外显原码');
    assert.equal(walkDom(rootDom).some(node => node.props && node.props['data-process-action'] === 21), true);
    assert.equal(nextBtn.disabled, false);
    assert.strictEqual(doc.activeElement, nextBtn, '中间页加载完成后焦点自动恢复到下一页按钮');
    nextBtn.props.onClick();
    await settleAsync();
    assert.equal(pendingReads.length, 3);
    assert.strictEqual(doc.activeElement, doc.body);
    pendingReads[2].resolve(await makeProcessPage(pendingReads[2].q));
    await settleAsync();
    assert.equal(walkDom(rootDom).some(node => node.props && node.props['data-process-action'] === 41), true);
    assert.equal(nextBtn.disabled, true); assert.equal(prevBtn.disabled, false);
    assert.strictEqual(doc.activeElement, prevBtn, '末页下一页禁用时焦点自动回退到上一页按钮');
    prevBtn.props.onClick();
    await settleAsync();
    assert.equal(pendingReads.length, 4);
    pendingReads[3].resolve(await makeProcessPage(pendingReads[3].q));
    await settleAsync();
    assert.equal(walkDom(rootDom).some(node => node.props && node.props['data-process-action'] === 21), true);
    assert.strictEqual(doc.activeElement, prevBtn, '从末页退回第2页后焦点保持在上一页按钮');
    prevBtn.props.onClick();
    await settleAsync();
    assert.equal(pendingReads.length, 5);
    pendingReads[4].resolve(await makeProcessPage(pendingReads[4].q));
    await settleAsync();
    assert.equal(walkDom(rootDom).some(node => node.props && node.props['data-process-action'] === 1), true);
    assert.equal(prevBtn.disabled, true); assert.equal(nextBtn.disabled, false);
    assert.strictEqual(doc.activeElement, nextBtn, '首页上一页禁用时焦点自动回退到下一页按钮');
    nextBtn.props.onClick();
    await settleAsync();
    assert.equal(pendingReads.length, 6);
    const recordsSummary = recordsShell.querySelector(':scope > summary');
    recordsSummary.focus(); assert.strictEqual(doc.activeElement, recordsSummary, '用户在加载期间主动移焦');
    doc.activeElement = doc.body;
    pendingReads[5].resolve(await makeProcessPage(pendingReads[5].q));
    await settleAsync();
    assert.strictEqual(doc.activeElement, doc.body, '加载期主动移焦已取消pendingFocus，数据返回后不抢回分页按钮');
    prevBtn.focus(); assert.strictEqual(doc.activeElement, prevBtn);
    prevBtn.props.onClick();
    await settleAsync();
    assert.equal(pendingReads.length, 7);
    recordsShell.open = false;
    pendingReads[6].resolve(await makeProcessPage(pendingReads[6].q));
    await settleAsync();
    assert.strictEqual(doc.activeElement, doc.body, '计算明细折叠时不向内部按钮恢复焦点');
    recordsShell.open = true;
    const oldAnchorRow = walkDom(rootDom).find(node => node.props && node.props['data-process-candidate'] === first);
    const oldAnchorBtn = walkDom(oldAnchorRow).find(node => node.type === 'button');
    oldAnchorBtn.focus(); assert.strictEqual(doc.activeElement, oldAnchorBtn);
    oldAnchorBtn.props.onClick();
    await settleAsync();
    assert.equal(pendingReads.length, 8);
    assert.equal(rootDom.contains(oldAnchorBtn), false, '加载期间候选来源表格卸载');
    assert.strictEqual(doc.activeElement, doc.body);
    pendingReads[7].resolve(await makeProcessPage(pendingReads[7].q));
    await settleAsync();
    const newAnchorRow = walkDom(rootDom).find(node => node.props && node.props['data-process-candidate'] === first);
    const newAnchorBtn = walkDom(newAnchorRow).find(node => node.type === 'button');
    assert.notStrictEqual(newAnchorBtn, oldAnchorBtn);
    assert.equal(rootDom.contains(oldAnchorBtn), false);
    assert.equal(rootDom.contains(newAnchorBtn), true);
    assert.strictEqual(doc.activeElement, newAnchorBtn, '原定位来源按钮卸载重挂后按data-process-candidate恢复焦点到新按钮');
    const sortSelect = walkDom(rootDom).find(node => node.props && node.props['aria-label'] === '优化过程排序');
    sortSelect.focus(); assert.strictEqual(doc.activeElement, sortSelect);
    sortSelect.props.onChange({ target: { value: 'elapsed_ms' } });
    await settleAsync();
    assert.equal(pendingReads.length, 9);
    assert.strictEqual(doc.activeElement, doc.body);
    const readError = new Error('读取优化过程失败');
    pendingReads[8].reject(readError);
    await settleAsync();
    assert.strictEqual(walkDom(rootDom).find(node => node.type === 'error-box').props.error, readError, '读取失败展示错误框');
    assert.equal(text(objectiveSelect).trim(), '优化过程暂未完成读取。');
    assert.equal(sortSelect.disabled, false);
    assert.strictEqual(doc.activeElement, sortSelect, '读取失败后自动将焦点恢复到触发筛选的排序下拉框');
    const orderSelect = walkDom(rootDom).find(node => node.props && node.props['aria-label'] === '优化过程顺序');
    orderSelect.focus(); assert.strictEqual(doc.activeElement, orderSelect);
    orderSelect.props.onChange({ target: { value: 'desc' } });
    await settleAsync();
    assert.equal(pendingReads.length, 10);
    assert.strictEqual(doc.activeElement, doc.body);
    const cancelBtn = walkDom(rootDom).find(node => node.type === 'button' && text(node).trim() === '取消读取');
    assert(cancelBtn);
    doc.dispatch('pointerdown', cancelBtn);
    cancelBtn.focus();
    assert.strictEqual(doc.activeElement, cancelBtn);
    cancelBtn.props.onClick();
    await settleAsync();
    assert.equal(pendingReads[9].signal.aborted, true, '点击取消读取中止在途请求');
    assert(text(rootDom).includes('过程读取已取消，点击刷新继续。'));
    assert.equal(text(objectiveSelect).trim(), '过程读取已取消，点击刷新继续。');
    assert.equal(orderSelect.disabled, false);
    assert.strictEqual(doc.activeElement, doc.body, '用户主动点击取消读取会清除pendingFocus，取消后焦点不抢回顺序下拉框');
    assert.equal(recordsShell.open, true); assert.equal(catalogShell.open, true); assert.equal(stagesShell.open, true); assert.equal(sourceShell.open, true);
    assert.equal(coverageShell.open, true); assert.equal(originShell.open, true); assert.equal(bridgesShell.open, true);
    orderSelect.focus();
    orderSelect.props.onChange({ target: { value: 'asc' } });
    await settleAsync();
    assert.equal(pendingReads.length, 11);
    pendingReads[10].resolve(await makeProcessPage(pendingReads[10].q));
    await settleAsync();
    assert.strictEqual(doc.activeElement, orderSelect, '从暂停态重新触发筛选加载完成后焦点恢复到顺序下拉框');
    assert.strictEqual(findCoverageShell(), coverageShell);
    assert.strictEqual(findOriginShell(), originShell);
    assert.strictEqual(findBridgesShell(), bridgesShell);
    assert.equal(coverageShell.open, true); assert.equal(originShell.open, true); assert.equal(bridgesShell.open, true);
    assert.equal(text(bridgesShell.querySelector(':scope > summary')).replace(/\s+/g, ' '), '参考排法接续 · 1 项');
    assert.equal(walkDom(bridgesShell).some(node => node.props && node.props.className === 'wb-table rd-process-bridge-table'), true);
  }
  const exportState = hooks(), exportCtx = createSandbox({ react: exportState.React });
  vm.runInContext(outputs.find(output => output.path === 'RunDecisionExport.jsx').code, exportCtx, { filename: 'RunDecisionExport.jsx' });
  const exportComp = exportCtx.__wbRuntime.getModule('RunDecisionExport.jsx');
  let exportTree; const renderExport = () => { exportTree = exportState.render(() => expand(exportComp.Export({
    result: envelope(noGain), initialSection: 'process', filterQuery: {} }))); };
  renderExport(); nodes(exportTree).find(node => node.type === 'button' && node.props.icon === 'download').props.onClick(); renderExport();
  assert(text(exportTree).includes('当前方向曲线'));
  nodes(exportTree).find(node => node.props['aria-label'] === '方案对比导出内容').props.onChange({ target: { value: 'all' } }); renderExport();
  assert(text(exportTree).includes('本轮全部优化目标') && !text(exportTree).includes('当前方向曲线'), '整份导出的说明准确包含全部目标，单张过程说明对应当前方向');
  console.log(JSON.stringify({ u4_actual_public_generation: { candidate_catalog: true, candidate_workspace: true, adopted_plan_workspace: true,
    target_objectives: algorithm.target_objectives, algorithm_metadata_equal: true, identity_reads: calls.length, decision_summary: true, process_directions: 3,
    real_improvement_ms: improved.summary.last_improvement_elapsed_ms, sampled_improvement_ms: sampled.summary.last_improvement_elapsed_ms } }));
}
async function adoptionContextContracts() {
  const state = hooks();
  const context = createSandbox({
    react: state.React,
    stubs: {
      'WorkbenchHandlerMemory.js': { read: () => ({ value: '经办人' }), write() {}, useHint: () => '' },
    },
  });
  browser(context, network); loadTransport(context);
  const adoptMod = runFiles(context, ['RunAdoptionAPI.js', 'RunAdoptionControls.jsx', 'RunAdoptionAction.jsx']);
  const A = adoptMod('RunAdoptionAPI.js').default;
  assert.deepEqual(clone(A.input({ reason: '  ' + '原'.repeat(1000) + '  ', declared_operator: '  ' + '人'.repeat(100) + '  ' })),
    { confirm: true, reason: '原'.repeat(1000), declared_operator: '人'.repeat(100) });
  // 字数上限归后端（422 带字段路径）；前端只管两项必填并固定 confirm: true。
  assert.deepEqual(clone(A.input({ reason: '原'.repeat(1001), declared_operator: '人' })), { confirm: true, reason: '原'.repeat(1001), declared_operator: '人' });
  assert.throws(() => A.input({ reason: '  ', declared_operator: '人' }), /请填写采用原因和经办人/);
  state.unmount();
}
async function dashboardReadContracts() {
  // Dashboard reads go through the real DashboardContract / DashboardAnalysisAPI and an APSWorkbenchTransport bound to this context's timers.
  const state = hooks(), timers = new Map(), dashboardRoutes = {}, requests = routeFetch(dashboardRoutes);
  let timerId = 0;
  const context = createSandbox({
    react: state.React,
    globals: {
      setTimeout(fn, delay) { const id = ++timerId; timers.set(id, { fn, delay }); return id; },
      clearTimeout(id) { timers.delete(id); },
    },
  });
  browser(context, requests); loadTransport(context);
  const dashMod = runFiles(context, ['shared/session/query.js', 'DashboardContract.js', 'DashboardAnalysisAPI.js']);
  const C = dashMod('DashboardContract.js').default, Q = dashMod('DashboardAnalysisAPI.js');
  const Session = dashMod('shared/session/query.js').default;
  const LIST = 'GET /api/workbench/v1/dashboard', ANALYSIS = 'GET /api/workbench/v1/dashboard/analysis';
  for (const analysis of [false, true]) {
    dashboardRoutes[analysis ? ANALYSIS : LIST] = () => new Promise(() => {});
    const read = signal => analysis ? Q.read(null, signal, { section: 'delivery', page: 1, size: 20 }) : C.list(C.scope({}), signal);
    const waiting = read();
    assert.equal(timers.size, 1); const timer = [...timers.values()][0]; assert.equal(timer.delay, 60000);
    timer.fn();
    await assert.rejects(waiting, error => error.code === 'timeout' && error.message === '值班台读取超时（超过 60 秒），请重试或缩小筛选范围。');
    assert.equal(timers.size, 0);
    const controller = new AbortController(), cancelled = read(controller.signal); controller.abort();
    await assert.rejects(cancelled, error => error.name === 'AbortError' && error.code !== 'timeout', 'An external abort is not misreported as a timeout');
    assert.equal(timers.size, 0);
    dashboardRoutes[analysis ? ANALYSIS : LIST] = () => { throw new Error('offline'); };
    await assert.rejects(read(), error => error.status === null && error.message !== 'offline', '断网按传输层的读取失败报告，不外泄底层错误');
    delete dashboardRoutes[analysis ? ANALYSIS : LIST];
  }
  const refusal = failure('snapshot_stale', '快照已变化。');
  dashboardRoutes[LIST] = () => json(refusal, 409);
  await assert.rejects(C.list(C.scope({})), error => error.code === 'snapshot_stale' && error.status === 409, 'Business rejection identity survives the timeout catch');
  const lane = requests.calls.at(-1).headers['X-Workbench-Read-Lane'];
  assert.match(lane, /^dashboard-list:[A-Za-z0-9-]+$/);
  await assert.rejects(C.list(C.scope({})));
  assert.equal(requests.calls.at(-1).headers['X-Workbench-Read-Lane'], lane, 'The page lane stays the same for every list read');
  await assert.rejects(C.list(C.scope({}), undefined, first, null), error => error.code === 'snapshot_stale' && error.status === 409);
  assert.equal(requests.calls.at(-1).headers['X-Workbench-Read-Lane'], undefined, 'Explicit null lane opts out of the page list lane');
  dashboardRoutes['GET /api/workbench/v1/dashboard/items/*'] = () => json(refusal, 409);
  await assert.rejects(C.detail(first, C.scope({}), undefined), error => error.code === 'snapshot_stale' && error.status === 409);
  assert.equal(requests.calls.at(-1).headers['X-Workbench-Read-Lane'], undefined, 'Detail and history reads never replace the list lane');
  dashboardRoutes['POST /api/workbench/v1/dashboard/items/*/*'] = () => json(refusal, 409);
  await assert.rejects(C.command({ item_ref: first, action: 'transition', request_key: 'dashboard-' + first, input: {} }, 'token'), error => error.code === 'snapshot_stale' && error.status === 409);
  assert.equal(requests.calls.at(-1).headers['X-Workbench-Read-Lane'], undefined);
  assert.equal(requests.calls.at(-1).headers['Content-Type'], 'application/json');
  const superseded = failure('request_superseded', 'replaced');
  dashboardRoutes[LIST] = () => json(superseded, 499);
  await assert.rejects(C.list(C.scope({})), error => error.name === 'AbortError' && error.code !== 'snapshot_stale');
  let resolveOld, version = 0;
  dashboardRoutes[LIST] = () => new Promise(resolve => { resolveOld = resolve; });
  const render = () => state.render(() => Session.useQuery(signal => version === 0 ? C.list(C.scope({}), signal) : Promise.resolve('latest'), [version]));
  render(); state.flush(); await turns(); version = 1; render(); state.flush(); await turns();
  resolveOld(json(superseded, 499)); await turns();
  const current = render(); assert.equal(current.result, 'latest'); assert.equal(current.error, null, 'A superseded old read cannot overwrite the current query');
  state.unmount(); assert.equal(timers.size, 0);
  // DashboardHandling.reloadItem 通过真实 DashboardContract + transport 发起列表与详情读取，不携带主列表 X-Workbench-Read-Lane，避免与主列表互相 499 误杀。
  const handlingState = hooks(), handlingRoutes = {}, handlingRequests = routeFetch(handlingRoutes);
  const handlingCtx = createSandbox({
    react: handlingState.React,
    stubs: {
      'DashboardPanels.jsx': { Facts: () => null, Risk: () => null, Status: () => null },
      'ResourceControls.jsx': {
        Button: props => handlingState.React.createElement('button', props, props.children),
        Modal: props => handlingState.React.createElement('div', props, props.footer, props.children),
        ErrorBox: () => null,
      },
      'WorkbenchGuards.js': { useDirtyGuard: () => 'dh-guard', confirmLeave: async () => true },
      'WorkbenchTerms.js': { outcomes: { done: String } },
      'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
    },
  });
  browser(handlingCtx, handlingRequests); loadTransport(handlingCtx);
  const handlingMod = runFiles(handlingCtx, ['DashboardContract.js', 'DashboardAnalysisAPI.js', 'shared/session/write-basis.js', 'DashboardHandling.jsx']);
  const HC = handlingMod('DashboardContract.js').default;
  const DashboardHandling = handlingMod('DashboardHandling.jsx').DashboardHandling;
  const HandlingBasis = handlingMod('shared/session/write-basis.js');
  const handlingScope = HC.scope({ category: 'delivery' });
  const expectedScope = { kind: 'dashboard', ...handlingScope }; delete expectedScope.page;
  const handlingItem = {
    item_ref: first, subject: '交期风险-单测',
    handling: { status: 'new', owner: '', deadline: '', action: '', remark: '', completed_at: '', completion_evidence: '', evidence_reference_text: '' },
    allowed_transitions: ['new', 'following'], risk: {},
    write_context: { write_token: 'w'.repeat(32), capabilities: { transition: true } },
  };
  const handlingMeta = { request_ref: 'a'.repeat(32), source: 'production', time_basis: 'factory_local', snapshot_ref: snapshot, as_of: range_start };
  handlingRoutes[LIST] = () => json({
    ok: true, schema_version: 1, meta: handlingMeta, warnings: [],
    data: {
      scope: expectedScope, as_of: range_start, page: { number: 1, size: 20, total: 1, pages: 1 },
      items: [], checked_item: { item_ref: first, in_scope: true }, plan: null, analysis: null, analysis_error: '暂不可用',
    },
  });
  handlingRoutes['GET /api/workbench/v1/dashboard/items/*'] = () => json({
    ok: true, schema_version: 1, meta: handlingMeta, warnings: [],
    data: { scope: expectedScope, as_of: range_start, item: { ...handlingItem, handling: { ...handlingItem.handling, status: 'following' } } },
  });
  const handlingCmd = { saved: null, busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, ledger: HandlingBasis.createBasisLedger(), clearRejection() {}, abandon() {}, runRefresh: fn => fn(), submit: async () => {} };
  const handlingRead = { data: { item: handlingItem } };
  const handlingTree = handlingState.render(() => expand(DashboardHandling({
    basis: HandlingBasis.useWriteBasis(handlingCmd.ledger, handlingRead), scope: { category: 'delivery', snapshot_ref: 'x'.repeat(32) }, command: handlingCmd, onClose() {}, onFinish() {},
  })));
  handlingState.flush();
  const reloadBtn = nodes(handlingTree).find(node => node.type === 'button' && text(node).includes('刷新最新条目'));
  assert(reloadBtn, 'DashboardHandling renders 刷新最新条目 button');
  await reloadBtn.props.onClick();
  await turns();
  assert.equal(handlingRequests.calls.length, 2, 'reloadItem performs list check then detail read');
  assert.equal(handlingRequests.calls[0].url.pathname, '/api/workbench/v1/dashboard');
  assert.equal(handlingRequests.calls[0].url.searchParams.get('check_item_ref'), first);
  assert.equal(handlingRequests.calls[0].headers['X-Workbench-Read-Lane'], undefined, 'DashboardHandling.reloadItem list read must not carry page list X-Workbench-Read-Lane');
  assert.equal(handlingRequests.calls[1].url.pathname, '/api/workbench/v1/dashboard/items/' + first);
  assert.equal(handlingRequests.calls[1].headers['X-Workbench-Read-Lane'], undefined, 'DashboardHandling.reloadItem detail read must not carry X-Workbench-Read-Lane');
  handlingState.unmount();
}
// 方案对比页的读取挂起窗口：展示值（read.shown）保留上一次结果，免得整页闪空；看甘特、试调、新的采用预检、明细导出、定位甘特与推荐依据跳转只认当前读取的结果。
// 工作区走生产 useQuery、真实 RunDecisionAPI / RunAdoptionAPI / RunDecisionDetails 与 transport（只替换网络应答），试调与采用入口取 SchedulingWorkspace 交给候选页的那两个，
// 组件树由 tests/_support/hook_host.cjs 按位置 + key 展开，与浏览器一致。
function comparisonHarness() {
  const { createTreeHost, walk } = require('../_support/hook_host.cjs');
  const treeText = node => node == null || typeof node === 'boolean' ? '' : Array.isArray(node) ? node.map(treeText).join('') : typeof node !== 'object' ? String(node) : treeText(node.children);
  const listeners = new Map(), storage = memoryStorage(), routes = {}, network = routeFetch(routes);
  const page = { addEventListener() {}, removeEventListener() {}, activeElement: null };
  const ctx = vm.createContext({ console, URL, URLSearchParams, Map, Set, WeakMap, WeakSet, Date, setTimeout, clearTimeout, queueMicrotask, AbortController, DOMException });
  Object.assign(ctx, { window: ctx, self: ctx, localStorage: storage,
    document: { body: { style: {} }, documentElement: { style: {}, setAttribute() {} }, activeElement: null, addEventListener() {}, removeEventListener() {} },
    addEventListener(type, fn) { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(fn); },
    removeEventListener(type, fn) { if (listeners.has(type)) listeners.get(type).delete(fn); },
    dispatchEvent(event) { for (const fn of Array.from(listeners.get(event.type) || [])) fn(event); return true; },
    __wbStubs: { 'RunCandidateWorkspace.jsx': 'candidate-workspace', 'RunAdoptionControls.jsx': { Dialog: 'adoption-dialog' },
      'WorkbenchPageContext.jsx': { useSnapshot() {} }, 'WorkbenchCaption.jsx': { useCaption() {} }, 'WorkbenchHandlerMemory.js': { read: () => ({ value: '经办人' }), write() {}, useHint: () => '' } } });
  browser(ctx, network);
  ctx.CustomEvent = class { constructor(type, options) { this.type = type; this.detail = options.detail; } };
  const reactPath = path.join(root, 'static/workbench/vendor/react-18.3.1.production.min.js');
  vm.runInContext(fs.readFileSync(reactPath, 'utf8'), ctx, { filename: reactPath });
  const tree = createTreeHost(ctx.React, { refNode: () => ({ ownerDocument: page, parentElement: { contains: () => false }, querySelector: () => null, querySelectorAll: () => [], focus() {}, matches: () => false, contains: () => false }) });
  ctx.React = { ...ctx.React, ...tree.hooks };
  const mod = runFiles(ctx, ['SchedulingWorkspace.jsx', 'RunDecisionComparison.jsx', 'RunAdoptionAPI.js']);
  // 网络：方案对比摘要每次读取都挂起，由测试按次应答；明细、采用预检与采用照实记录。
  const net = { summaries: [], details: [], previews: [], adopts: [], hold: new Set(), held: [], adopt: () => assert.fail('本场景不提交采用') };
  routes['GET /api/workbench/v1/scheduling/runs/*/decision/summary'] = call => new Promise(resolve => net.summaries.push({ query: call.query, resolve }));
  // 明细读取按后端契约答整数 page/size；带票翻页回同一张票，否则每次签发新票（ticket），供核对续票只取自当前结果。
  // net.hold 里的分区挂起应答，由测试按次放行（net.held），用来停在「父级结果已到、明细自己的读取还在途」的窗口。
  // 选中批次的工序链答空页：本场景只看明细自己的导出、定位、分页与读取身份，工序行的渲染另有 paneContracts 覆盖。
  for (const section of ['batches', 'operations', 'completion-batches']) routes['GET /api/workbench/v1/scheduling/runs/*/decision/' + section] = call => {
    const query = { ...call.query, page: Number(call.query.page), size: Number(call.query.size) };
    const value = section === 'completion-batches' ? completionFixture(query, 'ordinary') : detailsFixture(section, query), ticket = query.snapshot_ref || ('leaf-' + net.details.length).padEnd(32, '0');
    value.meta.snapshot_ref = ticket; net.details.push({ section, query, ticket });
    if (section === 'operations') { value.data.items = []; value.data.page.total = 0; value.data.page.pages = 1; }
    return net.hold.has(section) ? new Promise(resolve => net.held.push(() => resolve(value))) : value;
  };
  routes['POST /api/workbench/v1/scheduling/candidates/*/adopt-preview'] = call => {
    const candidateRef = call.path.split('/').at(-2); net.previews.push(candidateRef);
    return { ok: true, schema_version: 1, warnings: [], meta: { request_ref: '1'.repeat(32), source: 'production', time_basis: 'factory_local', snapshot_ref: null, as_of: '2026-10-20T09:00:00' },
      data: { candidate_ref: candidateRef, run_ref: runRef, baseline: { plan_ref: planRef, version: 7 }, task_count: 3,
        validation: { status: 'valid', can_adopt: true, issues: [] }, write_context: { write_token: 'w'.repeat(32), expires_at: '2026-10-20T10:00:00', capabilities: { 'scheduling.candidate.adopt': true }, blocked_reasons: [] } } };
  };
  routes['POST /api/workbench/v1/scheduling/candidates/*/adopt'] = call => { net.adopts.push(call.path.split('/').at(-2)); return net.adopt(call); };
  const answer = index => {
    const q = net.summaries[index].query, value = clone(summaryPayload);
    value.data.scope = { ...comparisonScope(q), resource_refs: { machine: [], operator: [] }, batch_count: 1, operation_count: 1 };
    value.data.baseline.candidate_ref = value.data.scope.reference.candidate_ref; value.meta.snapshot_ref = String(index).padStart(32, '0');
    net.summaries[index].resolve(bindRecommendationScope(value));
  };
  const links = [];
  function open(context) {
    const entry = mod('SchedulingWorkspace.jsx').PlanCenterWorkspace({ view: 'analysis', variant: 'candidate', initialContext: context, onNavigate: (view, value) => links.push({ view, context: value }) });
    assert.equal(entry.type, 'candidate-workspace');
    const mounted = tree.mount(mod('RunDecisionComparison.jsx').Workspace, entry.props);
    const all = () => walk(mounted.tree), labelOf = node => treeText(node).replace(/\s+/g, '');
    const buttons = label => all().filter(node => node.type === 'button' && labelOf(node) === label);
    const adoptionRoot = () => all().find(node => node.props && node.props['data-run-adoption-action'] === 'true');
    return { mounted, all, labelOf, buttons, button: label => buttons(label)[0], adoptionRoot,
      card: ref => walk(all().find(node => node.props && node.props['data-decision-candidate'] === ref)).find(node => node.type === 'button'),
      adoption: () => walk(adoptionRoot()), adoptionButton: () => walk(adoptionRoot()).find(node => node.type === 'button'),
      dialog: () => all().find(node => node.type === 'adoption-dialog'), text: node => treeText(node),
      supports: () => walk(all().find(node => node.props && node.props['aria-label'] === '推荐方案与推荐理由')).filter(node => node.type === 'button' && !node.props['aria-label'].startsWith('查看推荐方案')),
      click: node => node.props.onClick({ currentTarget: {}, preventDefault() {} }) };
  }
  return { net, answer, links, open, label: ref => candidates.find(row => row.candidate_ref === ref).label };
}
const actionContext = { run_ref: runRef, candidate_ref: third, comparison_mode: 'candidates', reference_candidate_ref: recommended, range_start, range_end };
const locateLabels = ['查看当前甘特', '查看对照甘特'], detailExports = ['导出批次对照', '导出工序变化'];
async function actionIdentityContracts() {
  const { net, answer, links, open, label } = comparisonHarness();
  const page = open(actionContext), { mounted, button, buttons, card, adoptionButton, dialog, click } = page;
  await mounted.settle(); assert.equal(net.summaries.length, 1);
  assert.equal(page.adoptionRoot(), undefined, '首读挂起时不显示采用入口');
  answer(0); await mounted.settle();
  assert.equal(button('看甘特').props.disabled, false); assert.equal(button('试调').props.disabled, false);
  assert.equal(adoptionButton().props['aria-label'], '采用前核对 ' + label(third), '就绪后采用入口对应当前查看的候选');
  assert(net.details.some(row => row.section === 'batches') && net.details.some(row => row.section === 'operations') && net.details.every(row => row.query.selected_candidate_ref === third));
  for (const name of [...locateLabels, ...detailExports]) assert(buttons(name).length && buttons(name).every(node => !node.props.disabled), name + '在结果就绪时可用');

  // 从 d 换到 b：新结果到达前展示值仍是 d，动作都不落到 d 上。
  const detailReads = net.details.length, linkCount = links.length;
  click(card(first)); await mounted.settle();
  assert.equal(net.summaries.length, 2); assert.equal(net.summaries[1].query.selected_candidate_ref, first);
  assert(page.text(page.all().find(node => node.props && node.props.className === 'rd-selected-name')).includes(label(third)), '挂起期间页面继续显示上一个候选，不闪空');
  assert.equal(button('看甘特').props.disabled, true, '挂起期间不能用旧候选看甘特');
  assert.equal(button('试调').props.disabled, true, '挂起期间不能用旧候选新增试调');
  assert.equal(adoptionButton().props.disabled, true, '挂起期间没有当前候选，不能发起新的采用预检');
  assert.equal(adoptionButton().props['aria-label'], '采用前核对', '挂起期间采用入口不再挂旧候选的名字');
  click(adoptionButton()); await mounted.settle();
  assert.deepEqual(net.previews, [], '即使点到采用入口也不会对旧候选发起预检');
  for (const name of locateLabels) assert(buttons(name).length && buttons(name).every(node => node.props.disabled), '挂起期间明细里的' + name + '不可点，不会跳到旧候选的甘特');
  for (const name of detailExports) assert(buttons(name).length && buttons(name).every(node => node.props.disabled), '挂起期间明细不能' + name + '旧候选');
  assert.equal(net.details.length, detailReads, '挂起期间明细不按旧候选发起新读取');
  assert(page.supports().length > 0 && page.supports().every(node => node.props.disabled), '挂起期间推荐依据链接不可点，不会按旧候选跳转');
  assert.equal(links.length, linkCount);

  // b 的结果一到，动作立即对应 b。
  answer(1); await mounted.settle();
  assert(net.details.slice(detailReads).length > 0 && net.details.slice(detailReads).every(row => row.query.selected_candidate_ref === first), '新结果到达后明细按当前候选重新读取');
  for (const name of detailExports) assert(buttons(name).every(node => !node.props.disabled), name + '恢复可用');
  click(buttons('查看当前甘特')[0]);
  assert.equal(links.at(-1).view, 'gantt'); assert.equal(links.at(-1).context.candidate_ref, first, '明细定位落到当前候选的甘特');
  assert(page.supports().every(node => !node.props.disabled), '新结果到达后推荐依据链接恢复可点');
  click(page.supports()[0]); assert.equal(links.length, linkCount + 2, '推荐依据链接对当前结果照常跳转');
  click(button('看甘特'));
  assert.equal(links.at(-1).view, 'gantt'); assert.equal(links.at(-1).context.candidate_ref, first); assert.equal(links.at(-1).context.return_to.context.candidate_ref, first);
  click(button('试调'));
  assert.equal(links.at(-1).view, 'trial'); assert.deepEqual(clone(links.at(-1).context.base), { candidate_ref: first }, '试调以当前候选为原来源');
  assert.equal(adoptionButton().props['aria-label'], '采用前核对 ' + label(first));
  click(adoptionButton()); await mounted.settle();
  assert.deepEqual(net.previews, [first], '新的采用预检只对当前候选发起');
  assert.equal(dialog().props.preview.candidate_ref, first);
  dialog().props.onClose(); await mounted.settle();
  mounted.unmount();
  console.log(JSON.stringify({ decision_action_identity: { pending_window_actions: 0, previews: net.previews.length } }));
}
// d 的采用被拒时错误留在当前弹窗内；关闭并切换到 b 后错误与旧预检自动清零，只对 b 发起新预检。
async function rejectedIdentityContracts() {
  const { net, answer, open, label } = comparisonHarness();
  const page = open(actionContext), { mounted, card, adoptionButton, dialog, click } = page;
  net.adopt = () => json(failure('entity_not_found', '所选候选方案已不存在。'), 404);
  await mounted.settle(); answer(0); await mounted.settle();
  click(adoptionButton()); await mounted.settle();
  dialog().props.onChange({ reason: '核对后采用', declared_operator: '经办人' }); dialog().props.onConsent(true); await mounted.settle();
  await dialog().props.onConfirm(); await mounted.settle();
  assert.deepEqual(net.previews, [third]); assert.deepEqual(net.adopts, [third]);
  assert.equal(dialog().props.error.code, 'entity_not_found');
  assert.equal(dialog().props.canStart, true, '被拒后仍可在当前候选弹窗重新预检');
  dialog().props.onClose(); await mounted.settle();
  click(card(first)); await mounted.settle();
  assert.equal(adoptionButton().props.disabled, true, '换候选读取挂起期间采用按钮禁用');
  answer(1); await mounted.settle();
  assert.equal(page.labelOf(adoptionButton()), '采用前核对'); assert.equal(adoptionButton().props['aria-label'], '采用前核对 ' + label(first));
  click(adoptionButton()); await mounted.settle();
  assert.deepEqual(net.previews, [third, first], '切换到新候选后只对当前候选发起新预检');
  assert.equal(dialog().props.error, null);
  mounted.unmount();
}
// 叶面板只按当前身份的结果交出定位、导出、翻页和续票：换时间窗、换筛选、换候选期间，
// 父级过渡展示（stale）或叶面板自己的新读取在途（交期与未排不保留旧值；工序安排保留旧值防闪烁）时，看甘特与依据跳转、分页都不可点，翻页不串用旧票。
async function leafIdentityContracts() {
  const { net, answer, open, links } = comparisonHarness();
  const page = open(actionContext), { mounted, all, click, card } = page;
  const byLabel = label => all().find(node => node.props && node.props['aria-label'] === label);
  const reads = section => net.details.filter(row => row.section === section);
  const release = async () => { for (const resolve of net.held.splice(0)) resolve(); await mounted.settle(); };
  const locates = () => page.buttons('查看当前甘特'), next = () => byLabel('当前交期与未排下一页'), size = () => byLabel('影响明细每页条数');
  const assertBlocked = message => {
    assert(locates().length > 0 && locates().every(node => node.props.disabled), message + '：看甘特不可点');
    assert.equal(next().props.disabled, true, message + '：分页不可点'); assert.equal(size().props.disabled, true, message + '：每页条数不可改');
  };
  await mounted.settle(); answer(0); await mounted.settle();
  assert.equal(next().props.disabled, false); assert.equal(size().props.disabled, false); assert(locates().every(node => !node.props.disabled));
  // 换时间窗：父级过渡展示期间交期明细继续显示上一次结果，动作都不交出，也不按旧时间窗新读。
  const batchReads = reads('batches').length;
  click(all().find(node => node.props && node.props['data-resource-range-entry'] !== undefined)); await mounted.settle();
  byLabel('资源比较时间窗开始').props.onChange({ target: { value: '2026-10-02 00:00:00' } }); await mounted.settle();
  byLabel('资源比较时间窗结束').props.onChange({ target: { value: '2026-10-04 00:00:00' } }); await mounted.settle();
  all().find(node => node.type === 'form' && node.props.className === 'rc-range').props.onSubmit({ preventDefault() {} }); await mounted.settle();
  assert.equal(net.summaries.length, 2); assert.equal(net.summaries[1].query.range_start, '2026-10-02T00:00:00');
  assertBlocked('换时间窗的父级读取进行中'); assert.equal(reads('batches').length, batchReads, '父级过渡展示期间明细不按旧时间窗新读');
  // 新时间窗的摘要到了、交期明细自己的读取还在途：仍不交出动作。
  net.hold.add('batches'); answer(1); await mounted.settle();
  assert.equal(reads('batches').length, batchReads + 1); assert.equal(reads('batches').at(-1).query.range_start, '2026-10-02T00:00:00');
  assert.equal(next().props.disabled, true, '明细读取在途时分页不可点'); assert.equal(size().props.disabled, true);
  await release(); net.hold.delete('batches');
  assert.equal(next().props.disabled, false, '新时间窗明细读回后分页恢复');
  click(next()); await mounted.settle();
  const windowTicket = reads('batches').at(-2).ticket;
  assert.equal(reads('batches').at(-1).query.page, 2, '翻页请求整数第 2 页'); assert.equal(reads('batches').at(-1).query.snapshot_ref, windowTicket, '翻页续用新时间窗结果的票');
  click(locates()[0]); assert.equal(links.at(-1).view, 'gantt'); assert.equal(links.at(-1).context.range_start, '2026-10-02T00:00:00', '看甘特落到当前时间窗');
  // 换筛选：读取在途时分页不可点；读回后翻页只续用新结果的票。
  net.hold.add('batches'); byLabel('当前交期与未排筛选').props.onChange({ target: { value: 'all' } }); await mounted.settle();
  assert.equal(reads('batches').at(-1).query.delivery_filter, 'all'); assert.equal(reads('batches').at(-1).query.page, 1); assert.equal(reads('batches').at(-1).query.snapshot_ref, undefined, '换筛选不带旧票');
  assert.equal(next().props.disabled, true, '换筛选的读取在途时分页不可点');
  await release(); net.hold.delete('batches');
  click(next()); await mounted.settle();
  assert.equal(reads('batches').at(-1).query.snapshot_ref, reads('batches').at(-2).ticket, '换筛选后翻页续用新筛选结果的票'); assert.notEqual(reads('batches').at(-2).ticket, windowTicket);
  byLabel('当前交期与未排筛选').props.onChange({ target: { value: 'attention' } }); await mounted.settle();
  // 换候选：父级过渡展示期间上一次明细继续显示，看甘特、分页都不可点。
  const beforeSwitch = reads('batches').length;
  click(card(first)); await mounted.settle();
  assertBlocked('换候选的父级读取进行中'); assert.equal(reads('batches').length, beforeSwitch);
  answer(2); await mounted.settle(); assert(reads('batches').at(-1).query.selected_candidate_ref === first);
  // 工序安排（保留旧值防闪烁）：换筛选的读取在途时继续显示上一次结果，依据跳转、分页都不可点；读回后续票只取新结果。
  click(byLabel('工序安排') || all().find(node => node.props && node.props.id === 'rd-tab-completion')); await mounted.settle();
  const support = () => page.buttons('查看未安排工序'), completionNext = () => byLabel('工序安排批次下一页'), completionSize = () => byLabel('工序安排批次每页条数');
  assert(support().length > 0 && support().every(node => !node.props.disabled)); assert.equal(completionNext().props.disabled, false);
  net.hold.add('completion-batches'); byLabel('批次工序安排筛选').props.onChange({ target: { value: 'ordinary' } }); await mounted.settle();
  assert(support().length > 0, '换筛选的读取在途时继续显示上一次的批次');
  assert(support().every(node => node.props.disabled), '读取在途时依据跳转不可点'); assert.equal(completionNext().props.disabled, true, '读取在途时分页不可点'); assert.equal(completionSize().props.disabled, true);
  await release(); net.hold.delete('completion-batches');
  assert(support().every(node => !node.props.disabled)); const linkCount = links.length; click(support()[0]); assert.equal(links.length, linkCount + 1, '读回后依据跳转照常');
  // 换时间窗：父级摘要已到、工序安排自己的读取还在途时，继续显示上一次结果，但分页与依据跳转不交出。
  click(all().find(node => node.props && node.props['data-resource-range-entry'] !== undefined)); await mounted.settle();
  byLabel('资源比较时间窗结束').props.onChange({ target: { value: '2026-10-03 00:00:00' } }); await mounted.settle();
  all().find(node => node.type === 'form' && node.props.className === 'rc-range').props.onSubmit({ preventDefault() {} }); await mounted.settle();
  assert.equal(completionNext().props.disabled, true, '换时间窗的父级读取进行中工序安排分页不可点');
  net.hold.add('completion-batches'); answer(3); await mounted.settle();
  assert.equal(reads('completion-batches').at(-1).query.range_end, '2026-10-03T00:00:00');
  assert(support().length > 0 && support().every(node => node.props.disabled), '父级结果已到、工序安排读取在途时依据跳转不可点');
  assert.equal(completionNext().props.disabled, true, '父级结果已到、工序安排读取在途时分页不可点');
  await release(); net.hold.delete('completion-batches');
  click(completionNext()); await mounted.settle();
  assert.equal(reads('completion-batches').at(-1).query.snapshot_ref, reads('completion-batches').at(-2).ticket, '工序安排翻页续用新时间窗结果的票');
  mounted.unmount();
  console.log(JSON.stringify({ decision_leaf_identity: { batch_reads: reads('batches').length, completion_reads: reads('completion-batches').length, stale_tickets: 0 } }));
}
// 最小 DOM：够页面加载的 react-dom 挂载、更新、删除普通元素，并按浏览器规则维护焦点——聚焦文档里的元素时向 document 派发 focusin；
// 摘掉含焦点的子树时焦点回到 body，不发 focusin；已摘下的元素拿不到焦点。
function focusDocument() {
  const listeners = new Map(), listenersOf = type => listeners.get(type) || listeners.set(type, new Set()).get(type);
  const document = { nodeType: 9, nodeName: '#document', addEventListener: (type, listener) => listenersOf(type).add(listener), removeEventListener: (type, listener) => listenersOf(type).delete(listener) };
  class Node {
    constructor(nodeType, nodeName) { Object.assign(this, { nodeType, nodeName, ownerDocument: document, parentNode: null, childNodes: [] }); }
    get firstChild() { return this.childNodes[0] || null; }
    get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; }
    get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; }
    get isConnected() { return document.contains(this); }
    appendChild(child) { return this.insertBefore(child, null); }
    insertBefore(child, before) { if (child.parentNode) child.parentNode.removeChild(child); this.childNodes.splice(before ? this.childNodes.indexOf(before) : this.childNodes.length, 0, child); child.parentNode = this; return child; }
    removeChild(child) { this.childNodes.splice(this.childNodes.indexOf(child), 1); child.parentNode = null; if (child.contains(document.activeElement)) document.activeElement = document.body; return child; }
    contains(node) { for (let at = node; at; at = at.parentNode) if (at === this) return true; return false; }
    get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(child => child.textContent).join(''); }
    set textContent(value) { for (const child of this.childNodes.slice()) this.removeChild(child); if (value !== '') this.appendChild(document.createTextNode(value)); }
  }
  class Element extends Node {
    constructor(tag, namespaceURI = 'http://www.w3.org/1999/xhtml') {
      super(1, tag.toUpperCase());
      Object.assign(this, { tagName: tag.toUpperCase(), attributes: {}, style: {}, namespaceURI, _disabled: false });
    }
    get id() { return this.attributes.id || ''; }
    set id(value) { this.setAttribute('id', value); }
    get disabled() { return this._disabled; }
    set disabled(value) {
      this._disabled = Boolean(value);
      if (this._disabled) this.attributes.disabled = '';
      else delete this.attributes.disabled;
      if (this._disabled && this.contains(document.activeElement)) document.activeElement = document.body;
    }
    get options() { return this.childNodes.filter(child => child.nodeName === 'OPTION'); }
    setAttribute(name, value) {
      if (name === 'disabled') { this.disabled = true; return; }
      this.attributes[name] = String(value);
    }
    removeAttribute(name) {
      if (name === 'disabled') { this.disabled = false; return; }
      delete this.attributes[name];
    }
    getAttribute(name) { return name in this.attributes ? this.attributes[name] : null; }
    addEventListener() {} removeEventListener() {}
    focus() { if (!this.isConnected || this.disabled) return; document.activeElement = this; for (const listener of listenersOf('focusin')) listener({ type: 'focusin', target: this }); }
  }
  const all = node => [node, ...node.childNodes.flatMap(all)];
  Object.assign(document, {
    contains: node => Node.prototype.contains.call(document, node),
    pointerDown: target => { for (const listener of listenersOf('pointerdown')) listener({ type: 'pointerdown', target }); },
    createElement: tag => new Element(tag), createElementNS: (ns, tag) => new Element(tag, ns),
    createTextNode: value => Object.assign(new Node(3, '#text'), { nodeValue: String(value) }),
    getElementById: id => all(document.documentElement).find(node => node.attributes && node.attributes.id === id) || null,
    find: test => all(document.documentElement).find(node => node.attributes && test(node)),
  });
  document.documentElement = new Element('html'); document.documentElement.parentNode = document;
  document.body = document.documentElement.appendChild(new Element('body')); document.activeElement = document.body;
  return document;
}
// 换候选或比较基准后明细面板按新身份整块重建，读取失败时比较区随 data 整块卸载：焦点所在的元素若随之摘掉，比较区还在时交给当前明细页签，
// 比较区卸载了交给顶栏常驻的刷新按钮；键盘在刷新按钮上触发刷新期间 busy 置 disabled 让焦点暂落 body，读取结束恢复可点后归还给刷新按钮。
// 用 vendor 里页面加载的 React 18、react-dom 与真实共享 Button 挂载工作区，每次重绘同步提交（含 layout effect），提交后立即核对焦点。
async function focusReturnContracts() {
  const document = focusDocument(), idle = { loading: false, error: null, result: null, shown: null, reload() {} };
  let read = null;
  const ctx = vm.createContext({ document, navigator: { userAgent: 'node' }, setTimeout, clearTimeout, setImmediate, queueMicrotask, MessageChannel, performance, console,
    AbortController, DOMException, URLSearchParams, HTMLIFrameElement: class {},
    __wbStubs: { ...baseStubs, 'WorkbenchPageContext.jsx': { useSnapshot() {} }, 'RunDecisionRecommendation.jsx': { Panel: 'recommendation-panel' },
      // 读取身份由 keep 区分：只有方案对比摘要的读取带 keep，其余读取在本场景都不发起。
      'shared/session/query.js': { useQuery: (load, deps, { keep } = {}) => keep === undefined ? idle : read } } });
  ctx.window = ctx; ctx.self = ctx;
  for (const name of ['react-18.3.1.production.min.js', 'react-dom-18.3.1.production.min.js']) {
    const file = path.join(root, 'static/workbench/vendor', name);
    vm.runInContext(fs.readFileSync(file, 'utf8'), ctx, { filename: file });
  }
  const mod = runFiles(ctx, ['WorkbenchReferences.jsx', 'ResourceControls.jsx', 'RunCandidateControls.jsx', 'RunDecisionComparison.jsx']);
  const Workspace = mod('RunDecisionComparison.jsx').Workspace, { React: R, ReactDOM } = ctx;
  const summary = query => { const value = clone(summaryPayload); value.data.scope = { ...comparisonScope(query), resource_refs: { machine: [], operator: [] }, batch_count: 1, operation_count: 1 };
    value.data.baseline.candidate_ref = value.data.scope.reference.candidate_ref; return bindRecommendationScope(value); };
  const ready = value => ({ loading: false, error: null, result: value, shown: value, reload() {} }), pending = shown => ({ loading: true, error: null, result: null, shown, reload() {} });
  const failed = { loading: false, error: new Error('读取失败'), result: null, shown: null, reload() {} };
  const props = { ...workspaceDefaults, initialContext: actionContext }, page = ReactDOM.createRoot(document.body.appendChild(document.createElement('div')));
  const paint = () => ReactDOM.flushSync(() => page.render(R.createElement(Workspace, { ...props })));
  const handlers = node => node[Object.keys(node).find(key => key.startsWith('__reactProps$'))];
  const click = node => handlers(node).onClick({ currentTarget: node, target: node, preventDefault() {} });
  const act = fn => ReactDOM.flushSync(fn);
  const panel = name => document.find(node => node.attributes['data-decision-panel'] === name);
  const buttonIn = node => node.nodeName === 'BUTTON' ? node : node.childNodes.reduce((found, child) => found || buttonIn(child), null);
  const card = ref => buttonIn(document.find(node => node.attributes['data-decision-candidate'] === ref));
  const reference = () => document.find(node => node.attributes['aria-label'] === '候选比较基准');
  const rangeEntry = () => document.find(node => node.attributes['data-resource-range-entry'] !== undefined);
  const refresh = document.getElementById.bind(document, 'rd-refresh'), focused = () => document.activeElement.getAttribute('id');
  // 读取失败后在刷新按钮上触发重读：busy 置 disabled 期间焦点暂落 body，读回恢复可点后归还给刷新按钮。
  const retry = context => {
    act(() => click(refresh())); read = pending(null); paint();
    assert.equal(refresh().disabled, true, '重读进行中刷新按钮随 busy 置为 disabled');
    assert.ok(document.activeElement === document.body, '重读进行中焦点因按钮 disabled 暂落 body');
    read = ready(summary(context)); paint();
    assert.equal(refresh().disabled, false);
    assert.ok(document.getElementById('rd-tab-delivery') && panel('delivery'), '重读成功后比较区整块重新挂载');
    assert.equal(focused(), 'rd-refresh', '重读成功后焦点归还给刷新按钮，不被拉进新挂载的比较区');
  };
  read = ready(summary(actionContext)); paint();
  // 比较区已挂载时键盘在刷新按钮上触发刷新：busy 置 disabled 让焦点落回 body，读回后比较区仍在，焦点归还给刷新按钮（点击按钮内部图标子节点不误清 focusOwner）。
  refresh().focus(); assert.equal(focused(), 'rd-refresh');
  document.pointerDown(refresh().childNodes[0] || refresh());
  act(() => click(refresh())); read = pending(read.shown); paint();
  assert.equal(refresh().disabled, true, '刷新进行中刷新按钮随 busy 置为 disabled');
  assert.ok(document.activeElement === document.body, '刷新进行中焦点因按钮 disabled 落回 body');
  read = ready(summary(actionContext)); paint();
  assert.equal(refresh().disabled, false);
  assert.equal(focused(), 'rd-refresh', '比较区仍在时刷新完成把焦点归还给刷新按钮');
  // 刷新在途时用户主动点击工作区外部空白处或工作区内其他非聚焦区域：清空 focusOwner，读回后不把焦点抢回 #rd-refresh。
  for (const [label, targetOf] of [
    ['工作区外部空白处', () => document.body],
    ['工作区内非聚焦空白标题', () => document.find(node => node.attributes.class === 'rd-page-title')],
  ]) {
    refresh().focus(); assert.equal(focused(), 'rd-refresh');
    act(() => click(refresh())); read = pending(read.shown); paint();
    assert.ok(document.activeElement === document.body);
    document.pointerDown(targetOf());
    read = ready(summary(actionContext)); paint();
    assert.equal(refresh().disabled, false);
    assert.ok(document.activeElement === document.body, '刷新在途点击' + label + '后不把焦点强行抢回刷新按钮');
  }
  // 换候选：读取进行中继续显示旧面板，用户在旧面板里操作；新结果一到，旧面板卸载，焦点交给交期与未排页签。
  const before = panel('delivery'); act(() => click(card(first))); read = pending(read.shown); paint();
  assert.ok(panel('delivery') === before, '读取进行中继续显示旧面板');
  before.childNodes[0].focus(); read = ready(summary({ ...actionContext, selected_candidate_ref: first })); paint();
  assert.equal(before.isConnected, false, '新结果到达后旧面板按新 key 卸载'); assert.ok(panel('delivery') !== before);
  assert.equal(focused(), 'rd-tab-delivery', '旧面板卸载时焦点交给它所属的页签，不掉到页面开头');
  // 焦点在面板外（候选卡片）时换候选：面板照样重建，焦点留在原处。
  const outside = card(recommended); outside.focus(); const second = panel('delivery');
  act(() => click(outside)); read = pending(read.shown); paint();
  read = ready(summary({ ...actionContext, selected_candidate_ref: recommended })); paint();
  assert.equal(second.isConnected, false); assert.ok(document.activeElement === outside, '焦点不在旧面板里时不改动焦点');
  // 同为候选对照、只换对照方案 A → B：面板按新的比较基准重建，焦点交给方案差异页签；隐藏的交期面板同时重建，不争抢焦点。
  act(() => click(document.getElementById('rd-tab-differences'))); const sameMode = panel('differences'), sameModeDelivery = panel('delivery');
  act(() => handlers(reference()).onChange({ target: { value: first } })); read = pending(read.shown); paint();
  assert.ok(panel('differences') === sameMode, '读取进行中继续显示按原对照方案算的面板');
  sameMode.childNodes[0].focus(); read = ready(summary({ ...actionContext, selected_candidate_ref: recommended, reference_candidate_ref: first })); paint();
  assert.equal(sameMode.isConnected, false, '同一比较模式下换对照方案后旧面板按新 key 卸载'); assert.equal(sameModeDelivery.isConnected, false, '隐藏的交期面板同时重建');
  assert.equal(focused(), 'rd-tab-differences', '同模式换对照方案时焦点交给方案差异页签');
  // 换到正式计划对照：在方案差异页签里操作旧面板，新结果到达后焦点交给方案差异页签。
  const differences = panel('differences');
  act(() => handlers(reference()).onChange({ target: { value: 'admission_official' } })); read = pending(read.shown); paint();
  differences.childNodes[0].focus(); read = ready(summary({ ...actionContext, selected_candidate_ref: recommended, comparison_mode: 'admission_official' })); paint();
  assert.equal(differences.isConnected, false, '换比较模式后旧面板按新 key 卸载');
  assert.equal(focused(), 'rd-tab-differences', '换比较模式时焦点交给方案差异页签');
  // 读取失败：比较区整块卸载，焦点不论停在明细面板、明细页签、比较基准下拉框还是时间窗按钮，都交给顶栏常驻的刷新按钮。
  const failing = panel('differences'), tabs = document.getElementById('rd-tab-differences');
  act(() => click(card(first))); read = pending(read.shown); paint();
  failing.childNodes[0].focus(); read = failed; paint();
  assert.equal(failing.isConnected, false, '读取失败后比较区整块卸载'); assert.equal(tabs.isConnected, false, '页签随比较区一起卸载');
  assert.equal(focused(), 'rd-refresh', '焦点在明细面板时读取失败，交给刷新按钮，不掉到页面开头');
  assert.equal(document.activeElement.getAttribute('aria-label'), '刷新方案对比');
  retry({ ...actionContext, selected_candidate_ref: first, comparison_mode: 'admission_official' });
  // 换候选的读取进行中切到交期与未排页签，焦点停在页签上时读取失败。
  act(() => click(card(recommended))); read = pending(read.shown); paint();
  const tab = document.getElementById('rd-tab-delivery'); tab.focus(); act(() => click(tab)); paint();
  read = failed; paint();
  assert.equal(tab.isConnected, false); assert.equal(focused(), 'rd-refresh', '焦点停在明细页签时读取失败，交给刷新按钮');
  retry({ ...actionContext, selected_candidate_ref: recommended, comparison_mode: 'admission_official' });
  // 在比较基准下拉框里换对照方案，焦点停在下拉框上时读取失败。
  const select = reference(); select.focus(); act(() => handlers(select).onChange({ target: { value: first } })); read = pending(read.shown); paint();
  assert.ok(reference() === select && document.activeElement === select, '读取进行中下拉框和焦点都留在原处');
  read = failed; paint();
  assert.equal(select.isConnected, false); assert.equal(focused(), 'rd-refresh', '焦点停在比较基准下拉框时读取失败，交给刷新按钮');
  retry({ ...actionContext, selected_candidate_ref: recommended, reference_candidate_ref: first });
  // 换候选的读取进行中焦点回到顶部时间窗按钮上时读取失败。
  act(() => click(card(first))); read = pending(read.shown); paint();
  const windowEntry = rangeEntry(); windowEntry.focus(); read = failed; paint();
  assert.equal(windowEntry.isConnected, false); assert.equal(focused(), 'rd-refresh', '焦点停在时间窗按钮时读取失败，交给刷新按钮');
  act(() => page.unmount());
  console.log(JSON.stringify({ decision_focus_return: { candidate_switch: 'rd-tab-delivery', outside_focus_kept: true, same_mode_reference_switch: 'rd-tab-differences', mode_switch: 'rd-tab-differences',
    read_failure: { panel: 'rd-refresh', tab: 'rd-refresh', reference: 'rd-refresh', range_entry: 'rd-refresh' }, retry_kept: 'rd-refresh' } }));
}
// 候选分析页的批次交付对照：排产时没有正式计划，原正式计划一格按 baseline.available 写“比较基准缺失”，候选一侧照常显示。
function candidateAnalysisContracts() {
  const analysis = runFiles(createSandbox(), ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'RunCandidateAnalysis.jsx'])('RunCandidateAnalysis.jsx');
  const before = { completion_state: 'unknown', planned_finish: null, partial_planned_finish: null, scheduled_operation_count: null, unscheduled_operation_count: null,
    ordinary_unscheduled_operation_count: null, deferred_operation_count: null, risk: 'unknown', delay_hours: null, due_date: '2026-10-12', due_state: 'specified', due_issue: null, delivery_source: 'planned' };
  const after = { ...before, completion_state: 'complete', planned_finish: '2026-10-11T10:00:00', scheduled_operation_count: 2, unscheduled_operation_count: 0,
    ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, risk: 'on_time', delay_hours: 0, last_operations: [] };
  const metric = { closed_out_batch_count: 0, completed_actual_batch_count: 0 };
  const row = { batch_ref: '7'.repeat(48), batch_id: 'B7', part_label: '轴', before, after, delay_delta_hours: null };
  const data = { baseline: { available: false }, metrics: { overdue_count: metric }, before_metrics: { overdue_count: metric }, batches: [row] };
  const cells = nodes(expand(h(analysis.Batches, { data, onBatch() {}, onLast() {} }))).find(node => node.props['data-analysis-batch'] === row.batch_ref)
    .children.map(cell => text(cell).replace(/\s+/g, ' ').trim());
  assert.equal(cells[2], '比较基准缺失', cells.join(' | '));
  assert(cells[3].includes('工序已排齐'), cells.join(' | '));
}
async function main() {
  comparisonHeaderContracts(schedulingNavigationContracts());
  candidateAnalysisContracts();
  await detailContracts(); await referenceContracts(); await recommendationContracts(); await transportContracts(); await workspaceContracts(); await paneContracts(); await completionContracts();
  await processPaneContracts(); await processTransportContracts(); await unifiedGenerationContracts();
  await adoptionContextContracts(); await dashboardReadContracts(); await actionIdentityContracts(); await rejectedIdentityContracts(); await leafIdentityContracts();
  await focusReturnContracts();
  // M6: 无候选运行切到 admission_official（「排产时的正式计划」）时，保留切回同次候选的选项、优化过程不发必 404 请求，导出契约真实命中并无阻碍。
  {
    const zeroPayload = clone(payload);
    zeroPayload.data.candidates = [];
    zeroPayload.data.scope.comparison_mode = 'admission_official';
    zeroPayload.data.scope.selected_candidate_ref = null;
    zeroPayload.data.scope.reference = { kind: 'admission_official', baseline_ref: planRef };
    zeroPayload.data.scope.reference_state = 'available';
    zeroPayload.data.baseline = clone(officialBaseline);
    zeroPayload.data.recommendation = {
      ...zeroPayload.data.recommendation,
      candidate_ref: null, viewed_candidate_ref: null, state: 'unavailable',
      completion_scope: null,
      current_comparison: {
        state: 'unavailable', candidate_ref: null, viewed_candidate_ref: null,
        reference: { kind: 'admission_official', baseline_ref: planRef },
        benefits: [], costs: [], all_differences: [], common_completed_delivery: null,
      },
    };
    zeroPayload.data.selection_basis = {
      ...zeroPayload.data.selection_basis,
      selected_candidate_ref: null,
      selected_score: null,
      objective_winners: Object.fromEntries(objectives.map(name => [name, null])),
      objective_winner_reasons: Object.fromEntries(objectives.map(name => [name, '本次排产未保存任何候选方案。'])),
    };
    zeroPayload.data.difference_summary = { scope: 'full_admission', items: [] };

    const zeroSummaryQueries = [];
    const zeroState = hooks();
    const ZeroWorkspace = comparisonWindow({
      decisionSummary: (_run, q) => {
        zeroSummaryQueries.push(clone(q));
        return q.comparison_mode === 'candidates'
          ? {
            ...zeroPayload,
            data: {
              ...zeroPayload.data,
              scope: { ...zeroPayload.data.scope, comparison_mode: 'candidates', reference: { kind: 'candidate', candidate_ref: null }, reference_state: 'unavailable' },
            },
          }
          : zeroPayload;
      },
    }, {}, zeroState.React).Workspace;
    const renderZero = () => expand(zeroState.render(() => h(ZeroWorkspace, { ...workspaceDefaults, initialContext: { run_ref: runRef, comparison_mode: 'admission_official' } })));
    let zeroTree = renderZero(); zeroState.flush(); zeroTree = renderZero();
    const refSelect = nodes(zeroTree).find(node => node.type === 'select' && node.props['aria-label'] === '候选比较基准');
    assert.equal(refSelect.props.value, 'admission_official', 'M6: zero-candidate run keeps admission_official selected');
    const candidateOption = nodes(refSelect).find(node => node.type === 'option' && node.props.value === 'candidates');
    assert(candidateOption && text(candidateOption).trim() === '同次候选', 'M6: zero-candidate admission_official retains switch-back option to candidates');
    refSelect.props.onChange({ target: { value: 'candidates' } });
    zeroTree = renderZero(); zeroState.flush(); zeroTree = renderZero();
    assert.equal(zeroSummaryQueries.at(-1).comparison_mode, 'candidates', 'M6: selecting 同次候选 switches comparison_mode back to candidates');
    const expBtn = nodes(zeroTree).find(node => node.type === 'button' && text(node).includes('导出方案对比'));
    assert(expBtn && !expBtn.props.disabled, 'M6: overview export button enabled on zero-candidate run');
    zeroState.unmount();

    // RunDecisionProcess.Pane must not fire a guaranteed-404 process read when overview.candidates is empty.
    const processCalls = [];
    const procState = hooks();
    const procCtx = createSandbox({
      react: procState.React,
      stubs: {
        'RunDecisionAPI.js': { ...API, process: async (...args) => { processCalls.push(args); throw new Error('must not call process on 0 candidates'); } },
      },
    });
    const procMod = runFiles(procCtx, ['RunDecisionProcessChart.jsx', 'RunDecisionProcess.jsx']);
    const procTree = expand(procState.render(() => h(procMod('RunDecisionProcess.jsx').Pane, { result: zeroPayload, stale: false, query: {}, onQuery: () => {}, enabled: true })));
    procState.flush();
    assert.equal(processCalls.length, 0, 'M6: RunDecisionProcess.Pane skips network request when overview.candidates is empty');
    assert(text(procTree).includes('本次排产没有保存候选方案'), 'M6: RunDecisionProcess.Pane renders empty-state notice');
    procState.unmount();

    const exportCalls = [];
    const prevRoutes = { ...routes };
    for (const key of Object.keys(routes)) delete routes[key];
    routes[DECISION + '/export'] = call => {
      exportCalls.push(call);
      return file(Uint8Array.from([0x50, 0x4b, 0x03, 0x04, 0x00]), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', {
        'Content-Disposition': "attachment; filename*=UTF-8''" + encodeURIComponent('推荐说明.xlsx'),
        'X-Workbench-Run-Ref': runRef,
        'X-Workbench-Snapshot-Ref': snapshot,
        'X-Workbench-Row-Count': '3',
      });
    };
    try {
      const savedExport = await API.decisionExport(runRef, { comparison_mode: 'admission_official', resource_view: 'selected_batches', selected_candidate_ref: null, range_start, range_end }, snapshot, 'xlsx', undefined, 'recommendation');
      assert.equal(savedExport.row_count, 3, 'M6: zero-candidate admission_official recommendation export succeeds');
    } finally {
      for (const key of Object.keys(routes)) delete routes[key];
      Object.assign(routes, prevRoutes);
    }
    assert.equal(exportCalls.length, 1, 'M6: recommendation export route actually invoked once');
    assert.equal(exportCalls[0].query.comparison_mode, 'admission_official');
    assert.equal(exportCalls[0].query.section, 'recommendation');
  }
  console.log('decision comparison contract: unified candidates/formal scope, business-objective recommendation/completion, unified process read/export, single-leaf paging/export, verified curve segments, cancellation and original-viewer gantt return passed');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
