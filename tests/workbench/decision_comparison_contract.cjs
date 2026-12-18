'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const { routeFetch, browser, loadTransport, envelope, json, file, failure } = require('./route_fetch.cjs');
const { memoryStorage } = require('../_support/memory_storage.cjs');
const root = path.resolve(__dirname, '../..'), app = path.join(root, 'frontend/workbench/app');
const runRef = 'a'.repeat(48), first = 'b'.repeat(48), recommended = 'c'.repeat(48), third = 'd'.repeat(48);
const snapshot = 's'.repeat(32), range_start = '2026-10-01T00:00:00', range_end = '2026-10-05T00:00:00';
const coreMetricKeys = ['expected_operation_count', 'scheduled_operation_count', 'unplanned_operation_count', 'deferred_operation_count', 'overdue_count', 'total_tardiness_hours', 'makespan_hours', 'weighted_tardiness_hours', 'elapsed_seconds', 'changeover_count', 'machine_used_count', 'operator_used_count', 'machine_busy_hours_total', 'operator_busy_hours_total', 'machine_util_avg', 'operator_util_avg'];
// Transport contracts send requests through the real RunDecisionAPI and APSWorkbenchTransport; only the network answer comes from these routes.
const routes = {}, network = routeFetch(routes), DECISION = 'GET /api/workbench/v1/scheduling/runs/*/decision';
const h = (type, props, ...children) => ({ type, props: props || {}, children: children.flat(Infinity).filter(value => value !== null && value !== false && value !== undefined) });
const writes = [], navigation = [], remembered = [];
const React = { createElement: h, Fragment: 'fragment', useContext: context => context._currentValue, useId: () => 'process-chart', useMemo: fn => fn(), useState: initial => { let value = typeof initial === 'function' ? initial() : initial; return [value, update => { value = typeof update === 'function' ? update(value) : update; writes.push(value); }]; }, useRef: initial => ({ current: initial }), useEffect: () => {}, useLayoutEffect: () => {}, useReducer: () => [0, () => {}] };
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
const files = ['WorkbenchFormat.js', 'WorkbenchTerms.js', 'WorkbenchPlanImpact.jsx', 'resource-contract.js', 'FieldContract.js', 'PointContract.js', 'RunGenerationContract.js', 'RunCandidateAPI.js', 'RunBaselineAPI.js', 'RunDecisionAPI.js', 'RunDecisionMetrics.jsx', 'RunDecisionExport.jsx', 'RunDecisionRecommendation.jsx', 'RunDecisionComparison.jsx', 'RunDecisionCompletion.jsx', 'RunDecisionProcessChart.jsx', 'RunDecisionProcess.jsx'];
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
// 差值的生产形状（facts/decision_metrics.py 的 metric_delta）：两侧各自的状态随差值交出。
const delta = { value: -1, state: 'comparable', direction: 'better', reference_value: 3, selected_value: 2, reference_state: 'complete', selected_state: 'complete' };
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
// 候选评价的生产口径（run/solve_candidates.card_candidate）：每个候选在本次全部目标方向上都有评价，评分是未安排工序数加该方向
// 指标序上的同一份目标指标；分量未知时只有未安排工序数，其余位补 null。下面三个候选在同一评价范围内各赢下一个方向（取本方向
// 评分字典序最小者），名称是赢下方向的候选名，选择角色是推荐标记加赢下的方向（facts/decision_candidate.project_candidate_summary）。
const scoreValues = {
  [first]: { overdue_count: 2, total_tardiness_hours: 1.5, weighted_tardiness_hours: 3, makespan_hours: 20, changeover_count: 5 },
  [recommended]: { overdue_count: 1, total_tardiness_hours: 2.5, weighted_tardiness_hours: 4, makespan_hours: 21, changeover_count: 4 },
  [third]: { overdue_count: 3, total_tardiness_hours: 4, weighted_tardiness_hours: 6, makespan_hours: 22, changeover_count: 2 },
};
const score = (objective, values) => fieldOrders[objective].map(key => key === 'failed_ops' ? 0 : values[key]);
const unknownScore = objective => fieldOrders[objective].map(key => key === 'failed_ops' ? 0 : null);
const evaluationsOf = (scoreOf, scope) => Object.fromEntries(objectives.map(name => [name, { field_order: fieldOrders[name], score: scoreOf(name), scoring_scope: clone(scope) }]));
// 推荐理由的生产口径（facts/decision_selection_explanation）：主目标评分按指标序逐项一行，未知分量那一行的状态是 unavailable。
const scoreFieldTerms = { failed_ops: ['未安排工序', '道'], overdue_count: ['算法超期批次', '批次'], total_tardiness_hours: ['算法总拖期', '小时'],
  weighted_tardiness_hours: ['算法加权拖期', '小时'], makespan_hours: ['已排跨度', '小时'], changeover_count: ['算法工种切换', '次'] };
const scoreEntries = (fields, values, entryText) => fields.map((field, index) => ({ key: 'score_' + field, label: scoreFieldTerms[field][0], text: entryText,
  state: values[index] === null ? 'unavailable' : 'complete', unit: scoreFieldTerms[field][1], selected_value: values[index], source: 'saved_selection', scope: 'saved_scoring_scope' }));
const candidateObjectives = ['min_tardiness', 'min_overdue', 'min_changeover'];
const candidates = [first, recommended, third].map((candidate_ref, index) => ({ candidate_ref, label: ['拖期更轻', '交期优先', '切换更少'][index], status: 'partial', completeness: 'partial', task_count: 3,
  unplanned_reason_summary: { has_window_truncation: false, items: [] },
  representative_objectives: [candidateObjectives[index]], evaluations: evaluationsOf(name => score(name, scoreValues[candidate_ref]), scoringScope),
  origin: { search_objective: candidateObjectives[index], phase: 'construct', strategy: 'priority_first', dispatch_mode: 'batch_order', dispatch_rule: null },
  first_found_seq: index + 1, selection_role: index === 1 ? ['recommended', 'min_overdue'] : [candidateObjectives[index]],
  coverage: { schedulable: { state: 'complete', scheduled_count: 3, expected_count: 3, missing_count: 0, deferred_count: 1 }, delivery: { complete_batch_count: 1, closed_out_batch_count: 0, batch_count: 2, deferred_batch_count: 1 } },
  metrics: Object.fromEntries(definitions.map(row => [row.key, { ...metric, member_unit: memberUnitFor(row.key) }])), deltas: Object.fromEntries(definitions.map(row => [row.key, { ...delta }])) }));
// Recommendation follows the business objectives: the saved primary objective, per-objective winners and the selected score.
// 无在用正式计划的业务代表运行（strategy_cards 为 null）：完整排齐且评分已知，各方向都有赢家（就是各候选代表的方向），没有无赢家原因；
// 无赢家只在评分分量不可用或部分范围不可比时整次运行一起出现，由下面的缺项运行与过程图的两类真实无赢家运行覆盖。
const basis = { primary_objective: 'min_overdue', target_objectives: objectives,
  selected_candidate_ref: recommended, objective_winners: { min_overdue: recommended, min_tardiness: first, min_changeover: third }, objective_winner_reasons: { min_overdue: null, min_tardiness: null, min_changeover: null },
  objective_field_order: Object.fromEntries(objectives.map(name => [name, fieldOrders[name]])), selected_score: score('min_overdue', scoreValues[recommended]), reason_code: 'primary_objective_best_found',
  scoring_scope: clone(scoringScope), evidence_state: 'complete', strategy_cards: null,
  explanation: { headline: '按“最少超期”推荐本次找到的最佳完整方案。', entries: [
    { key: 'shared_objectives', label: '共同优化', text: '多个业务方向共用一次求解和一份安排档案。', state: 'complete', unit: null, selected_value: null, source: 'saved_selection', scope: 'shared_search' },
    ...scoreEntries(fieldOrders.min_overdue, score('min_overdue', scoreValues[recommended]), '按计算时保存的完整指标顺序选择。')
  ], issues: [] } };
// 没有候选就没有保存的选择：后端 decision_selection._unselected_basis 的原样形状。
const unsavedEntry = (key, label, entryText) => ({ key, label, text: entryText, state: 'unavailable', unit: null, selected_value: null, source: 'saved_selection', scope: 'fixed_algorithm_selection' });
const unsavedBasis = () => ({ primary_objective: null, target_objectives: [], selected_candidate_ref: null, objective_winners: {},
  objective_winner_reasons: {}, objective_field_order: {}, selected_score: [], reason_code: null, scoring_scope: null,
  evidence_state: 'unavailable', strategy_cards: null, explanation: { headline: '本次排产尚未保存推荐方案。', entries: [
    unsavedEntry('selection_policy', '选择方式', '这条记录尚未保存选择依据。'),
    unsavedEntry('objective', '实际目标', '这条记录尚未保存主目标。'),
    unsavedEntry('selected_identity', '计算时推荐', '这条记录尚未保存推荐候选。'),
  ], issues: [] } });
const runOptions = { primary_objective: 'min_overdue', target_objectives: objectives, search_depth_tier: 'standard', algo_mode: 'improve', graph_analysis_mode: 'off' };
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
    reference_state: 'complete', selected_state: 'complete',
    scope: definition.group === 'delivery' ? 'common_completed_batches' : definition.scope, source: definition.source, metric_version: 'decision-preparation-v4', reason: neutral ? { code: 'preparation_allocation_changed', message: '两侧计入的工序不同，工时按各自范围汇总。' } : null,
    text: neutral ? '两侧计入的工序不同，' + definition.label + '减少 1 小时。推荐方案未安排工序及已保存的工时见明细。' : definition.label + '按本次保存差值核对。', compared_batch_count: definition.group === 'delivery' ? 1 : 0, sample_compared_batch_refs: definition.group === 'delivery' ? ['e'.repeat(48)] : [],
    supporting_refs: [{ kind: { batches: 'batch', resources: 'resource', operations: 'operation', preparation: 'preparation', changeovers: 'changeover' }[tab], ref: 'e'.repeat(48), candidate_ref: recommended,
      drill: { run_ref: runRef, candidate_ref: recommended, reference_candidate_ref: first, comparison_mode: 'candidates', resource_view: 'selected_batches', range_start, range_end, comparison_tab: tab, detail_query: {} } }] };
});
const data = { run: { run_ref: runRef, accepted_at: range_start, finished_at: range_end }, scope: { run_ref: runRef, comparison_mode: 'candidates', resource_view: 'selected_batches', resource_refs: { machine: [], operator: [] }, selected_candidate_ref: third, reference: { kind: 'candidate', candidate_ref: first }, reference_state: 'available', range_start, range_end, batch_count: 1, operation_count: 1, run_options: runOptions }, replan_input: { batch_refs: ['e'.repeat(48)], start_date: '2026-10-01', end_date: '2026-10-04', ready_check: true, material_strategy: 'stage', missing_resource_policy: 'auto_assign', completed_policy: 'preserve_actuals', hold_window: null, search_depth_tier: 'standard' }, candidates, metric_definitions: definitions, catalog_complete: true,
  reference_attributions: { admission_official: 'plan_difference', [first]: 'plan_difference', [recommended]: 'plan_difference', [third]: null },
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
  candidate.deltas[key] = { value: null, state: 'unavailable', direction: 'neutral', reference_value: null, selected_value: null, reference_state: 'partial', selected_state: 'partial', reason: { code: 'delivery_incomplete', message: longReason } };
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
assert.deepEqual(data.candidates.map(candidate => text(nodes(expand(h(D.CandidateFacts, { data, candidate }))).find(node => node.type === 'p'))),
  ['拖期更轻代表方案', '计算时推荐 · 交期优先代表方案', '切换更少代表方案'], '保存依据按选择角色写推荐标记与赢下方向的代表方案');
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
      ...(section === 'batches' ? { batch_id: 'B-001', color_tier: 'neutral', slack_hours: null, machine_change_count: 0, operation_changes_state: 'complete' } : {}),
      ...(section === 'operations' ? { effort: clone(standardEffort), runtime_effort: {
        before: sideEffort(formal ? { kind: 'run', run_ref: 'e'.repeat(48), candidate_ref: 'f'.repeat(48), plan_ref: planRef, version: 7 } : { kind: 'run', run_ref: runRef, candidate_ref: scope.reference.candidate_ref }),
        after: sideEffort({ kind: 'run', run_ref: runRef, candidate_ref: scope.selected_candidate_ref }) } } : {}),
      drill: { selected: drill, reference: formal ? { ...drill, reference_view: true, plan_ref: planRef } : { ...drill, candidate_ref: first } } }],
    page: { number: query.page || 1, size: query.size || 20, total: 21, pages: Math.max(1, Math.ceil(21 / (query.size || 20))), has_more: (query.page || 1) === 1 },
    ...(section === 'batches' ? { impact_summary: { red: 0, orange: 0, yellow: 0, green: 0, neutral: 1 } } : {}),
    summary: { operation_changes: { changed_operation_count: { ...metric, member_unit: 'operation' }, machine_change_count: { ...metric, member_unit: 'operation' } },
      before: { state: 'complete', batch_count: 1, complete_batch_count: 1, closed_out_batch_count: 0, completed_actual_batch_count: 0, deferred_batch_count: 0, overdue_count: 0, total_tardiness_hours: 0, known_due_count: 1, unknown_due_count: 0, due_eligible_count: 1, excluded_due_count: 0, invalid_due_count: 0 },
      after: { state: 'complete', batch_count: 1, complete_batch_count: 1, closed_out_batch_count: 0, completed_actual_batch_count: 0, deferred_batch_count: 0, overdue_count: 0, total_tardiness_hours: 0, known_due_count: 1, unknown_due_count: 0, due_eligible_count: 1, excluded_due_count: 0, invalid_due_count: 0 },
      common_completed_batch_count: 1, common_delivery: { before: {}, after: {}, delay_delta_hours: 0, overdue_delta_count: 0 } },
    metric_version: 'decision-delivery-v2', resource_business_codes: {} } };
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
  unselectedSummary.data.selection_basis = unsavedBasis();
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
  summaryData.difference_summary = { scope: 'full_admission', items: ['overdue_count', 'total_tardiness_hours', 'makespan_hours'].map((key, index) => {
    const sideState = index === 1 ? 'partial' : 'complete', coverage = { ...metric, member_unit: memberUnitFor(key), state: sideState };
    return { ...definitions.find(row => row.key === key), value: [0, null, 0.00009][index], state: index === 1 ? 'unavailable' : 'comparable', direction: ['equal', 'neutral', 'worse'][index], reference_value: [2, null, 12][index], selected_value: [2, null, 12.00009][index],
      reference_state: sideState, selected_state: sideState, reference_coverage: coverage, selected_coverage: clone(coverage) };
  }) };
  const summarySaved = clone(summaryData), summary = expand(h(D.DifferenceSummary, { data: summaryData }));
  const zero = nodes(summary).find(row => row.props['data-summary-metric'] === 'overdue_count'), unknown = nodes(summary).find(row => row.props['data-summary-metric'] === 'total_tardiness_hours'), tiny = nodes(summary).find(row => row.props['data-summary-metric'] === 'makespan_hours');
  assert(zero.props.className.endsWith('rd-equal') && visibleText(zero).includes('持平'), '真实零差值保持中性');
  assert(visibleText(unknown).includes('待确认') && !visibleText(unknown).includes('0 小时'), '完整未知值不补零');
  assert(visibleText(tiny).replace(/\s+/g, '').includes('+<0.001小时') && nodes(tiny).some(row => row.props.title === '0.00009'), '微小真实差值保留方向、量级与完整原值');
  assert.deepEqual(clone(summaryData), summarySaved, '三项摘要直接消费DTO，不重算指标');
  // 排产范围内的批次都没填交期：超期差值两侧都不适用（delivery_metric_values 的 not_applicable），主值、悬停与展开两侧都写
  // “本范围不适用”，不写成“待确认”；展开两侧各读自己的覆盖状态。
  const idleData = clone(data), idleCoverage = { ...metric, value: null, known_subtotal: 0, known_count: 0, unknown_count: 0, total_count: 0, state: 'not_applicable', member_unit: 'batch' };
  idleData.difference_summary = { scope: 'full_admission', items: [{ ...definitions.find(row => row.key === 'overdue_count'), value: null, state: 'not_applicable', direction: 'neutral',
    reference_value: null, selected_value: null, reference_state: 'not_applicable', selected_state: 'not_applicable', reason: null, reference_coverage: idleCoverage, selected_coverage: clone(idleCoverage) }] };
  const idle = nodes(expand(h(D.DifferenceSummary, { data: idleData }))).find(row => row.props['data-summary-metric'] === 'overdue_count');
  const idleValue = nodes(idle).find(row => row.type === 'strong'), idleSides = nodes(idle).find(row => row.type === 'small' && text(row).startsWith('固定对照'));
  assert.equal(text(idleValue).trim(), Terms.delta_states.not_applicable, '两侧都不适用的主值写本范围不适用');
  assert.equal(idleValue.props.title, Terms.delta_states.not_applicable, '悬停与主值同一说法');
  assert.equal(text(idleSides).replace(/\s+/g, ' ').trim(), '固定对照 本范围不适用 → 当前查看 本范围不适用', '展开两侧按各自覆盖状态写不适用');
  for (const tab of ['delivery', 'differences']) {
    const page = expand(h(comparisonWorkspace({ decisionSummary: () => ({ ...payload, data: summaryData }) }), { ...workspaceDefaults, initialContext: { run_ref: runRef, candidate_ref: third, reference_candidate_ref: first, range_start, range_end, comparison_tab: tab } }));
    assert.equal(nodes(page).filter(node => node.props.className === 'rd-difference-summary').length, tab === 'differences' ? 1 : 0, '三项差异只在差异页出现：' + tab);
  }
  assert.equal(nodes(tree).filter(row => row.props['data-recommendation-metric']).length, 6, '首屏采用后端最多3+3主要条目');
  assert.equal(nodes(tree).filter(row => row.props['data-recommendation-difference']).length, definitions.length, '原生展开保留全部差值');
  assert(full.includes('共同优化') && full.includes('未安排工序') && !full.includes('推荐理由缺少资料'), '推荐详情保留保存的选择依据；评分已知时没有缺项说明');
  {
    // 评分分量不可用的运行（如缺料）：唯一业务代表是算法选中的部分结果，各方向评分只有未安排工序数、其余位补 null，各方向都没有
    // 赢家且原因码相同；缺项说明只在原生展开里。
    const unknownData = clone(data), none = Object.fromEntries(objectives.map(name => [name, null]));
    const unknownScope = { ...clone(scoringScope), objective_scope: 'unknown', components_known: false, is_complete: false };
    unknownData.candidates = unknownData.candidates.filter(row => row.candidate_ref === recommended)
      .map(row => ({ ...row, label: '算法选中的部分结果', representative_objectives: [], selection_role: ['recommended'], evaluations: evaluationsOf(unknownScore, unknownScope) }));
    unknownData.scope.reference = { kind: 'candidate', candidate_ref: recommended };
    unknownData.recommendation.current_comparison.reference = clone(unknownData.scope.reference);
    unknownData.recommendation.axes.algorithm = { state: 'selected', reason_code: 'partial_scope_score_unavailable', evidence_state: 'partial' };
    unknownData.selection_basis = { ...unknownData.selection_basis, objective_winners: none,
      objective_winner_reasons: Object.fromEntries(objectives.map(name => [name, 'score_components_unavailable'])),
      selected_score: unknownScore('min_overdue'), reason_code: 'partial_scope_score_unavailable', evidence_state: 'partial', scoring_scope: clone(unknownScope),
      explanation: { headline: '已保存算法选中的部分安排；所选范围缺少完整评分依据。',
        entries: [basis.explanation.entries[0], ...scoreEntries(fieldOrders.min_overdue, unknownScore('min_overdue'), '按计算时保存的完整指标顺序选择。')],
        issues: [{ code: 'score_components_unavailable', message: '所选范围缺少完整评分分量。' }] } };
    const unknownTree = expand(h(Recommendation, { data: unknownData, onSelect: () => {}, onSupport: () => {} }));
    assert(text(unknownTree).includes('推荐理由缺少资料') && text(unknownTree).includes('所选范围缺少完整评分分量。'), '评分分量不可用时推荐详情保留缺项说明');
    assert(!visibleText(unknownTree).includes('所选范围缺少完整评分分量。'), '长选择缺项位于原生展开中');
    assert.deepEqual(nodes(unknownTree).filter(node => node.props['data-selection-objective']).map(node => text(nodes(node).find(child => child.type === 'dd')).trim()),
      objectives.map(() => '本轮未保存该方向代表'), '各方向一起没有赢家时逐方向写未保存代表');
    const unknownScoreRows = nodes(unknownTree).filter(node => String(node.props['data-selection-evidence']).startsWith('score_'));
    assert.deepEqual(unknownScoreRows.map(node => [node.props['data-selection-evidence'], text(node).includes('本项值')]),
      fieldOrders.min_overdue.map(field => ['score_' + field, field === 'failed_ops']), '未知分量补 null 的评分行照列但不写本项值，只有未安排工序数带值');
  }
  const floatingBasis = clone(basis), floatingEntry = floatingBasis.explanation.entries.find(row => row.key === 'score_total_tardiness_hours');
  floatingEntry.selected_value = 17.24000000000001;
  const floatingSaved = clone(floatingBasis), floatingTree = expand(h(RecommendationMod.SelectionEvidence, { basis: floatingBasis, data }));
  const floatingField = nodes(floatingTree).find(row => row.props['data-selection-evidence'] === 'score_total_tardiness_hours');
  assert(text(floatingField).replace(/\s+/g, ' ').includes('本项值 17.24 小时') && !text(floatingField).includes('17.24000000000001'), '真实浮点尾差按共同格式显示');
  assert(nodes(floatingField).some(row => row.props.title === '17.24000000000001'), '原保存数值仍可悬停核对');
  assert.deepEqual(clone(floatingBasis), floatingSaved, '显示格式保留DTO原值');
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
  // 共同排齐集合非空而交付差值带原因（如清空交期）：计数与原因写在同一句，不再笼统写“交付变化比较双方工序都已排齐的 N 批”。
  const dueCleared = clone(data);
  Object.assign(dueCleared.recommendation.current_comparison.common_completed_delivery, { state: 'unavailable', delay_delta_hours: null, overdue_delta_count: null,
    reason: { code: 'common_due_invalid', message: '两份安排都已排齐工序的批次里有未记录交期的，无法比较交期。' } });
  const dueClearedShown = text(expand(h(Recommendation, { data: dueCleared, onSelect: () => {}, onSupport: () => {} }))).replace(/\s+/g, ' ');
  assert(dueClearedShown.includes('双方工序都已排齐 1 批；两份安排都已排齐工序的批次里有未记录交期的，无法比较交期。') && !dueClearedShown.includes('交付变化比较双方工序都已排齐的'), dueClearedShown);
  const noDue = clone(payload), currentNoDue = noDue.data.recommendation.current_comparison;
  for (const entry of currentNoDue.all_differences.filter(row => row.scope === 'common_completed_batches')) {
    const reason = { code: 'common_due_unspecified', message: '两份安排都已排齐工序的批次均未填写交期。' };
    Object.assign(entry, { value: null, reference_value: null, selected_value: null, state: 'not_applicable', direction: 'neutral',
      reference_state: 'not_applicable', selected_state: 'not_applicable', text: entry.label + '：' + reason.message, reason });
  }
  currentNoDue.benefits = currentNoDue.all_differences.filter(row => row.direction === 'better').slice(0, 3); currentNoDue.costs = currentNoDue.all_differences.filter(row => row.direction === 'worse').slice(0, 3);
  Object.assign(currentNoDue.common_completed_delivery, { state: 'not_applicable', delay_delta_hours: null, overdue_delta_count: null });
  assert.deepEqual(await read(noDue), clone(noDue.data));
  const noDueTree = expand(h(RecommendationMod.Differences, { items: currentNoDue.all_differences }));
  const noDueRowNode = nodes(noDueTree).find(row => row.props['data-recommendation-difference'] === 'overdue_count'), noDueRow = text(noDueRowNode);
  assert(/本范围不适用\s*（说明 \d+）/.test(noDueRow) && !noDueRow.includes('两份安排都已排齐工序的批次均未填写交期。'), '未指定交期独立表达不适用，不转成零或未知；行内只写不适用与说明编号，不重复原因原文');
  assert(!nodes(noDueRowNode).some(node => String(node.props.title).includes('两份安排都已排齐工序的批次均未填写交期。')) && text(noDueRowNode.children[3]).trim() === Terms.delta_states.not_applicable, '折叠成状态词的原因行，悬停不再带原因原文，差值格也不重复写不适用');
  // 交付依据不同：两条交付差值共用一个原因。正文沿后端写法并指向同一条说明，差值格只写差值本身与范围状态，原因原文在整张表里只出现一次。
  const basisReason = { code: 'delivery_basis_changed', message: '交付依据或实绩时间不同' };
  const basisRows = clone(data).recommendation.current_comparison.all_differences.filter(row => row.scope === 'common_completed_batches')
    .map(row => ({ ...row, value: null, state: 'different_coverage', direction: 'neutral', reason: basisReason, text: row.label + '的两侧评价范围不同，按各自范围列出。' }));
  const basisTree = expand(h(RecommendationMod.Differences, { items: basisRows })), basisShown = nodes(basisTree).filter(row => row.props['data-recommendation-difference']);
  assert.equal(text(basisTree).split(basisReason.message).length - 1, 1, '交付依据不同的原因原文在整张表里只出现一次');
  assert(basisShown.length === 2 && basisShown.every(row => {
    const note = nodes(row.children[0]).find(node => node.type === 'small');
    return note.props['aria-describedby'] === 'rd-recommend-reason-1' && text(note).includes('（说明 1）') && text(row.children[3]).replace(/\s+/g, ' ').trim() === Terms.delta_states.different_coverage;
  }), '两条交付行指向同一条说明，差值格直接写比较范围不同不重复状态词');
  assert(nodes(noDueTree).some(row => row.type === 'p' && text(row).includes('两份安排都已排齐工序的批次均未填写交期。')), '不适用正文与共同范围的具体原因各自显示');
  assert.equal(nodes(noDueTree).filter(row => row.type === 'p' && row.props.id && row.props.id.startsWith('rd-recommend-reason-')).length, 2, '全部差值中的重复理由按实际不同原因保留一次');
  const sideCells = (tree, key) => nodes(tree).find(row => row.props['data-recommendation-difference'] === key).children.slice(1, 3).map(cell => text(cell).trim());
  assert.deepEqual(sideCells(noDueTree, 'overdue_count'), [Terms.delta_states.not_applicable, Terms.delta_states.not_applicable], '两侧都不适用的交付值各写本范围不适用');
  // 只有一侧不适用：候选的计算用时属于共同优化（不适用），受理时正式计划未保存这项指标（缺资料），两格各读自己一侧的状态。
  const officialMissing = { code: 'official_algorithm_metric_missing', message: '排产时的正式计划未保存这项计算指标。' };
  const elapsed = { ...currentNoDue.all_differences[0], metric_key: 'elapsed_seconds', label: '计算用时', unit: '秒', precision: 2, scope: 'candidate_search', source: 'saved_algorithm',
    value: null, reference_value: null, selected_value: null, state: 'unavailable', direction: 'neutral', reference_state: 'unavailable', selected_state: 'not_applicable',
    reason: officialMissing, text: '计算用时：' + officialMissing.message, supporting_refs: [] };
  assert.deepEqual(sideCells(expand(h(RecommendationMod.Differences, { items: [elapsed] })), 'elapsed_seconds'), ['资料待确认', Terms.delta_states.not_applicable], '单侧不适用与单侧缺资料分开表达');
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
  // R18-A2：工种切换依据按后端真实形状写动作词：整页切换明细与按设备打开的切换明细都写“查看切换”；按设备看当前基准一侧
  // （detail_query.event_side）时完整表标明基准、紧凑行只写动作；直达甘特的基准侧切换事件沿用“查看基准”。
  const changeoverDrill = query => ({ run_ref: runRef, candidate_ref: recommended, selected_candidate_ref: recommended, reference_candidate_ref: first, comparison_mode: 'candidates',
    resource_view: 'selected_batches', range_start, range_end, comparison_tab: 'changeovers', detail_query: query });
  const machineSupport = side => ({ kind: 'resource', ref: resourceRef, candidate_ref: recommended, side: 'selected', drill: changeoverDrill({ machine_ref: resourceRef, event_side: side }) });
  const changeoverTargets = [{ kind: 'collection', ref: null, candidate_ref: recommended, side: 'selected', drill: changeoverDrill({}) }, machineSupport('selected'), machineSupport('reference'),
    { kind: 'changeover', ref: ['reference', resourceRef, otherRowRef, '', rowRef, '0'].join(':'), candidate_ref: recommended, side: 'reference', drill: { run_ref: runRef, candidate_ref: first,
      reference_candidate_ref: first, comparison_mode: 'candidates', range_start, range_end, batch_ref: batchRef, operation_ref: operationRef, drill_range_adjusted: false,
      resource_ref: resourceRef, resource_kind: 'machine', resource_view: 'selected_batches', selected_row_ref: rowRef, selected_segment_index: 0 } }];
  const supportButtons = (targets, compact) => nodes(expand(h(RecommendationMod.Support, { targets, onSupport: () => {}, compact }))).filter(node => node.type === 'button')
    .map(node => [text(node).trim(), node.props['aria-label']]);
  assert.deepEqual(supportButtons(changeoverTargets, false), [['查看切换', '查看切换'], ['查看切换', '查看切换'], ['当前基准 · 查看切换', '当前基准 · 查看切换'],
    ['当前基准 · 查看切换', '当前基准 · 查看切换']], '切换明细与切换事件依据都写查看切换，基准一侧标明当前基准');
  assert.deepEqual(changeoverTargets.map(target => supportButtons([target], true)[0]), [['查看切换', '查看切换'], ['查看切换', '查看切换'], ['查看切换', '当前基准 · 查看切换'],
    ['查看基准', '当前基准 · 查看切换']], '紧凑行只写动作，基准侧甘特事件写查看基准');
  // 按设备的切换依据带着设备与方案侧进入切换明细页签，不沿用原页签的切换筛选。按设备的依据只由「有切换设备数」差值产出
  // （decision_tradeoffs.changeover_supports），这里按真实生产负差形态补上这一行差值并挂在它上面。
  const machinePayload = clone(payload), machineDifferences = machinePayload.data.recommendation.current_comparison.all_differences;
  machineDifferences.push({
    metric_key: 'changed_machine_count', label: '有切换设备数', unit: '台', precision: 0,
    source: 'archived_changeover_events', scope: 'fixed_changeover_window', metric_version: 'type_changeover_v2',
    value: -1, reference_value: 2, selected_value: 1, state: 'comparable', direction: 'better',
    reference_state: 'complete', selected_state: 'complete', reason: null, text: '有切换设备数减少 1 台。',
    compared_batch_count: 0, sample_compared_batch_refs: [], supporting_refs: [machineSupport('reference')],
  });
  const machinePage = expand(h(comparisonWorkspace({ decisionSummary: () => machinePayload }), { ...workspaceDefaults, initialContext: original, onNavigate: (page, context) => links.push({ page, context }) }));
  const machineRow = nodes(machinePage).find(row => row.props['data-recommendation-difference'] === 'changed_machine_count');
  const machineButton = nodes(machineRow).find(node => node.type === 'button');
  assert(text(machineRow).includes('2 台') && text(machineRow).includes('1 台') && text(machineRow).includes('减少 1 台'), text(machineRow));
  assert.equal(text(machineButton).trim(), '当前基准 · 查看切换');
  machineButton.props.onClick();
  assert.equal(links.at(-1).page, 'analysis'); assert.equal(links.at(-1).context.comparison_tab, 'changeovers'); assert.equal(links.at(-1).context.candidate_ref, recommended);
  assert.deepEqual(clone(links.at(-1).context.detail_queries.changeovers), { machine_ref: resourceRef, event_side: 'reference', page: 1 }, '按设备的切换依据进入该设备基准一侧的切换明细');
  // 推荐依据按后端真实形状跳转：精确批次支撑（顶层 batch_ref 与 detail_query 同批、全部交付筛选）定位到该批，不沿用页内旧选中的 B2；
  // 人员集合支撑只带资源种类进入资源页，旧资源筛选与旧选中批次都不带过去。
  const b2Ref = 'd'.repeat(48), exactSupport = clone(payload), exactRows = exactSupport.data.recommendation.current_comparison.all_differences;
  const exactRow = key => exactRows.find(row => row.metric_key === key);
  const exactDrill = (key, tab, extra) => ({ ...clone(exactRow(key).supporting_refs[0].drill), comparison_tab: tab, ...extra });
  exactRow('total_tardiness_hours').supporting_refs = [{ kind: 'batch', ref: batchRef, candidate_ref: recommended, side: 'selected',
    drill: exactDrill('total_tardiness_hours', 'batches', { batch_ref: batchRef, detail_query: { batch_ref: batchRef, delivery_filter: 'all' } }) }];
  exactRow('operator_high_pressure_count').supporting_refs = [{ kind: 'collection', ref: null, candidate_ref: recommended, side: 'selected',
    drill: exactDrill('operator_high_pressure_count', 'resources', { detail_query: { resource_kind: 'operator' } }) }];
  const exactPage = expand(h(comparisonWorkspace({ decisionSummary: () => exactSupport }), { ...workspaceDefaults, initialContext: { ...original, selected_batch_ref: b2Ref }, onNavigate: (page, context) => links.push({ page, context }) }));
  const clickSupport = key => nodes(nodes(exactPage).find(row => row.props['data-recommendation-difference'] === key)).find(node => node.type === 'button').props.onClick();
  clickSupport('total_tardiness_hours');
  assert.equal(links.at(-1).context.comparison_tab, 'delivery'); assert.equal(links.at(-1).context.selected_batch_ref, batchRef, '精确批次支撑定位到该批，不沿用旧选中 B2');
  assert.deepEqual(clone(links.at(-1).context.detail_queries.delivery), { batch_ref: batchRef, delivery_filter: 'all', page: 1 }, '已按期批次按全部交付筛选进入交期页');
  clickSupport('operator_high_pressure_count');
  assert.equal(links.at(-1).context.comparison_tab, 'resources'); assert.equal(links.at(-1).context.selected_batch_ref, null, '集合支撑不串到旧选中批次，由目标页自选首行');
  assert.deepEqual(clone(links.at(-1).context.detail_queries.resources), { resource_kind: 'operator', page: 1 }, '人员集合支撑进入资源页只看人员');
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
  return { React: { createElement: h, Fragment: 'fragment', useContext: context => context._currentValue, useId: () => 'process-chart', useMemo, useCallback, useEffect, useLayoutEffect() {},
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
  // A6：试调只带来源页实际生效的筛选——读取时间窗、指定批次、候选页按资源收窄；空白搜索词不写，非空搜索词原样带去初始化试调搜索框。
  const trialScope = value => { candidate.props.renderTrial({ candidateRef: third, back: { view: 'gantt', context }, ...value }).props.onClick(); return clone(links.at(-1).context.scope); };
  assert.deepEqual(trialScope({ scope: {}, query: '' }), {}, '空搜索词不写进试调显示范围');
  assert.deepEqual(trialScope({ scope: { range_start, range_end }, query: '   ' }), { range_start, range_end }, '全空白搜索词不写进试调显示范围');
  assert.deepEqual(trialScope({ scope: { range_start, range_end, batch_ref: batchRef, sort: 'start', order: 'asc' }, query: ' 车削 ', resourceFocus: { kind: 'operator', ref: resourceRef } }),
    { query: ' 车削 ', range_start, range_end, batch_refs: [batchRef], resource_type: 'operator', resource_ref: resourceRef }, '候选页的时间窗、批次与资源收窄一起带入试调');
  assert.deepEqual(clone(links.at(-1).context.base), { candidate_ref: third });
  assert.strictEqual(candidate.props.initialContext, context); assert.strictEqual(candidate.props.onNavigate, onNavigate);
  assert.deepEqual(clone(candidate.props.runHistoryReturn), { view: 'analysis', context: { source: 'run_history', history_topic: 'run_catalog', history_query: historyQuery }, options: { returnBack: true } }, '共同列表上下文由Scheduling生成并去掉run/candidate选择；来源正是这张记录列表时声明页内返回');
  // 页内返回认本页严格祖先链上任意深度的记录列表：隔一层（候选甘特从方案对比打开）同样是返回；列表自己带着上游返回链（值班台打开的记录列表）时，
  //   返回目标保留它，壳层回到列表那一层的深度，列表上「返回值班台」仍在。来源是历史走势专题时，「排产记录」是一次新的打开，不恢复列表滚动。
  const listContext = context.return_to.context, nested = { ...original, return_to: { view: 'analysis', context: { ...original, return_to: { view: 'analysis', context: listContext } } } };
  const nestedReturn = nodes(PlanCenterWorkspace({ view: 'gantt', variant: 'candidate', initialContext: nested, onNavigate })).find(node => node.type === 'candidate-workspace').props.runHistoryReturn;
  assert.deepEqual(clone(nestedReturn), { view: 'analysis', context: { source: 'run_history', history_topic: 'run_catalog', history_query: historyQuery }, options: { returnBack: true } }, '列表在返回链更远处时同样是页内返回，带回原列表条件');
  const dashboardBack = { view: 'dashboard', context: { tab: 'records' } }, rootedList = { ...listContext, return_to: dashboardBack };
  const rooted = { ...original, return_to: { view: 'analysis', context: { ...original, return_to: { view: 'analysis', context: rootedList } } } };
  assert.deepEqual(clone(nodes(PlanCenterWorkspace({ view: 'gantt', variant: 'candidate', initialContext: rooted, onNavigate })).find(node => node.type === 'candidate-workspace').props.runHistoryReturn),
    { view: 'analysis', context: { return_to: dashboardBack, source: 'run_history', history_topic: 'run_catalog', history_query: historyQuery }, options: { returnBack: true } }, '返回的记录列表保留它自己的上游返回链');
  const fromTrend = { ...original, return_to: { view: 'analysis', context: { source: 'run_history', history_topic: 'decision_history', history_query: historyQuery } } };
  assert.deepEqual(clone(nodes(PlanCenterWorkspace({ view: 'analysis', variant: 'candidate', initialContext: fromTrend, onNavigate })).find(node => node.type === 'candidate-workspace').props.runHistoryReturn.options), { returnBack: false }, '从历史走势专题打开时「排产记录」换到记录列表专题，不按返回恢复');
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
  const pinnedOptions = [], pinnedNavigation = PlanCenterWorkspace({ view: 'analysis', variant: 'history', initialContext: { source: 'run_history', history_query: { ...historyQuery, snapshot_ref: 'S'.repeat(32) } }, onNavigate: (page, next, options) => { pinnedOptions.push(options); onNavigate(page, next); } });
  nodes(expand(nodes(expand(pinnedNavigation)).find(node => node.type === 'history-workspace').props.navigation)).find(node => node.type === 'button' && node.props.icon === 'history').props.onClick();
  assert.deepEqual(clone(links.at(-1)), { page: 'analysis', context: { source: 'run_history', history_topic: 'run_catalog', history_query: historyQuery } }, '返回排产记录去掉快照钉，其余列表条件原样带回');
  assert.deepEqual(clone(pinnedOptions), [{ returnBack: false }], '记录列表页自己的「排产记录」入口是重新读取，不是页内返回');
  // 排产记录带着上游返回链（如从值班台的条目进来）：导航里直接回上游，值班台写「返回值班台」，其他来源写「返回」；不带返回链时没有这个按钮。
  const upstreamBack = back => nodes(expand(nodes(expand(PlanCenterWorkspace({ view: 'analysis', variant: 'history', onNavigate,
    initialContext: { source: 'run_history', history_query: historyQuery, ...(back ? { return_to: back } : {}) } }))).find(node => node.type === 'history-workspace').props.navigation))
    .filter(node => node.type === 'button' && node.props.icon === 'chevron-left');
  const buttonText = node => text(node).trim();
  const toDashboard = upstreamBack(dashboardBack);
  assert.deepEqual(toDashboard.map(buttonText), ['返回值班台'], '从值班台进来的排产记录显示「返回值班台」');
  toDashboard[0].props.onClick();
  assert.deepEqual(clone(links.at(-1)), { page: 'dashboard', context: dashboardBack.context }, '「返回值班台」回到值班台原来的状态');
  assert.deepEqual(upstreamBack({ view: 'batches', context: { scope: { query: 'B1' } } }).map(buttonText), ['返回'], '从其他页面进来的排产记录显示「返回」');
  assert.deepEqual(upstreamBack(null), [], '不带上游返回链的排产记录没有直接返回按钮');
  runFiles(navCtx, ['RunCandidateWorkspace.jsx']);
  const comparison = navMod('RunCandidateWorkspace.jsx').RunCandidateWorkspace(candidate.props);
  assert.equal(comparison.type, 'comparison-workspace'); assert.strictEqual(comparison.props.navigation, navigation, '实际候选分发器继续透传导航到比较组件');
  return { navigation, runHistoryReturn: candidate.props.runHistoryReturn, pageContext: candidate.props.initialContext };
}
// 页头夹具用导航契约里这一页的真实上下文（返回链指向打开它的排产记录列表），runHistoryReturn 由同一上下文生成。
function comparisonHeaderContracts({ navigation, runHistoryReturn, pageContext }) {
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
    const props = { navigation, runHistoryReturn, initialContext: { ...pageContext, range_start: times[0], range_end: times[1] },
      onNavigate: (page, context, options) => links.push({ page, context, ...(options === undefined ? {} : { options }) }), renderAdoption: () => null, renderTrial: () => null };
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
    back.props.onClick(); assert.deepEqual(clone(links.at(-1)), clone({ page: runHistoryReturn.view, context: runHistoryReturn.context, options: runHistoryReturn.options }), '页头直接使用共同列表目标，保留原筛选与列表页签，并透传页内返回声明');
    assert.deepEqual(clone(links.at(-1).context.history_query), clone(pageContext.return_to.context.history_query), '「返回排产记录」回到打开这一页的那张列表，原筛选与页码不变');
    assert.equal(links.at(-1).options.returnBack, true, '打开这一页的正是这张记录列表：页头返回是页内返回');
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
async function candidateWorkspace(context, value, loadWorkspace = () => value, answers = {}) {
  const state = hooks(), calls = [], recalled = [], links = [], captions = [], controls = { ...baseStubs['RunCandidateControls.jsx'], Catalog: 'catalog', Generation: 'generation', Detail: 'candidate-detail' };
  const gantt = 'candidate-gantt', ganttComponent = props => h(gantt, props); ganttComponent.TaskList = 'candidate-task-list';
  // The candidate workspace's own reads are answered on its API module objects (component ownership); their HTTP paths belong to the API contracts.
  const record = name => async (...args) => { calls.push({ name, args }); return answers[name] ? answers[name](...args) : ['workspace', 'referenceWorkspace'].includes(name) ? loadWorkspace(...args) : null; };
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
      'WorkbenchPageContext.jsx': { useSnapshot: current => recalled.push(current), usePageLocate: () => ({ scrollRestored: true, locateBoard: false, consumeLocateBoard() {}, unlockSidebar() {} }) },
      'WorkbenchCaption.jsx': { useCaption: current => captions.push(current) },
      'RunCandidateAnalysis.jsx': { Overview: 'analysis-overview', Batches: 'analysis-batches', History: 'analysis-history' },
    },
  });
  const cwMod = runFiles(cwCtx, ['shared/session/query.js', 'WorkbenchFormat.js', 'WorkbenchDatePickerModel.js', 'PointContract.js', 'PointGanttModel.js', 'GanttGraph.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunBaselineControls.jsx', 'RunCandidateGantt.jsx', 'RunCandidateWorkspace.jsx']);
  const ganttGraphMod = cwMod('GanttGraph.js');
  const createGraph = ganttGraphMod.create; let graphBuilds = 0;
  ganttGraphMod.create = graph => { graphBuilds++; return createGraph(graph); };
  ganttComponent.TaskList = cwMod('RunCandidateGantt.jsx').RunCandidateGantt.TaskList;
  cwCtx.__wbRuntime.setStub('RunCandidateGantt.jsx', ganttComponent);
  const props = { view: 'gantt', initialContext: context, onNavigate: (page, current) => links.push({ page, context: current }),
    renderAdoption: (ref, metadata) => h('adoption', { candidateRef: ref, ...metadata }), renderTrial: value => h('trial', value), navigation: null, runHistoryReturn: { view: 'analysis', context: {} } };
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
  // 同一候选原地刷新：完整依据与采用记录经 keep 继续显示，可比较状态、变化工序集合与「只看变化」不在刷新期间翻转（甘特画板不因此归零）；
  // 依赖当前结果的批次甘特、定位末端工序和打开原计划在刷新落定前锁住，落定后恢复。
  {
    const held = [], hold = { on: false };
    const answer = make => (...args) => hold.on ? new Promise(resolve => held.push(() => resolve(make(...args)))) : make(...args);
    const leaf = data => ({ ok: true, schema_version: 1, data, warnings: [], meta: { snapshot_ref: snapshot } });
    const analysisData = { candidate_ref: third, run_ref: runRef, baseline: { comparison_available: true, reason: null }, operations: { changed_operation_refs: [operationRef] } };
    const page = await candidateWorkspace({ run_ref: runRef, candidate_ref: third }, value, answer(() => value),
      { analysis: answer(() => leaf(analysisData)), adoptions: answer(() => leaf({ total: 1, items: [] })) });
    const ganttProps = () => nodes(page.tree).find(node => node.type === 'candidate-gantt').props;
    const refresh = async () => { hold.on = true; nodes(page.tree).find(node => node.props['aria-label'] === '刷新候选方案').props.onClick(); await page.render(); };
    const release = async () => { hold.on = false; while (held.length) held.shift()(); await page.render(); };
    assert.equal(ganttProps().canCompare, true);
    ganttProps().onChangedOnlyChange(true); await page.render();
    assert.equal(ganttProps().changedOnly, true, '可比较时勾选只看变化生效');
    // 刷新读取进行中甘特与任务明细保留上一次结果：甘特标为 busy（锁住按旧行身份的选中），明细「详情」锁住；读回后恢复。
    const taskDetails = () => nodes(page.tree).filter(node => node.type === 'button' && String(node.props['aria-label']).startsWith('工序详情 '));
    const taskTable = () => nodes(page.tree).find(node => node.props.className === 'rc-virtual-table');
    assert.deepEqual([ganttProps().busy, taskDetails().length, taskDetails().some(node => node.props.disabled), taskTable().props['aria-busy']], [false, 3, false, undefined], '读取落定时甘特与明细「详情」可用');
    await refresh();
    assert.deepEqual([ganttProps().busy, taskDetails().length, taskDetails().every(node => node.props.disabled === true), taskTable().props['aria-busy']], [true, 3, true, true], '刷新读取进行中甘特标为 busy，明细「详情」保留位置但锁住');
    await release();
    assert.deepEqual([ganttProps().busy, taskDetails().some(node => node.props.disabled)], [false, false], '刷新落定后甘特与明细「详情」恢复');
    nodes(page.tree).find(node => node.props.id === 'rc-detail-tab-delivery').props.onClick(); await page.render();
    const batches = () => nodes(page.tree).find(node => node.type === 'analysis-batches');
    assert(!batches().props.busy, '完整依据落定后交付对照的跳转可用');
    await refresh();
    assert.equal(held.length, 2, '刷新同时重读候选与完整依据');
    assert.equal(ganttProps().canCompare, true, '原地刷新期间可比较状态不翻转');
    assert.equal(ganttProps().changedOnly, true, '原地刷新期间只看变化不假翻转，画板归位不被触发');
    assert(ganttProps().changedOps.has(operationRef), '原地刷新期间变化工序集合沿用上一次结果');
    assert.equal(batches().props.busy, true, '刷新落定前交付对照的批次甘特与定位末端工序锁住');
    await release();
    assert(!batches().props.busy, '刷新落定后交付对照的跳转恢复');
    nodes(page.tree).find(node => node.props.id === 'rc-detail-tab-history').props.onClick(); await page.render();
    const history = () => nodes(page.tree).find(node => node.type === 'analysis-history');
    assert(!history().props.busy, '采用记录落定后打开原计划可用');
    await refresh();
    assert(history(), '原地刷新期间采用记录继续显示上一次结果');
    assert.equal(history().props.busy, true, '刷新落定前打开原计划锁住');
    await release();
    assert(!history().props.busy, '刷新落定后打开原计划恢复');
    history().props.onPlan({ plan_ref: planRef });
    assert.equal(page.links.at(-1).context.plan_ref, planRef); assert.equal(page.links.at(-1).context.return_to.context.candidate_tab, 'history', '打开原计划的返回链接带当前明细页签');
  }
  // 采用记录只属于候选本身：采用记录开着时换读取范围，主读取读回新的快照票，采用记录不跟着重读。
  {
    let ticket = 'a';
    const adoptionsLeaf = { ok: true, schema_version: 1, data: { total: 0, items: [] }, warnings: [], meta: { snapshot_ref: snapshot } };
    const page = await candidateWorkspace({ run_ref: runRef, candidate_ref: third }, value, () => { const next = clone(value); next.meta.snapshot_ref = ticket.repeat(32); return next; },
      { adoptions: () => adoptionsLeaf });
    const reads = name => page.calls.filter(call => call.name === name).length;
    nodes(page.tree).find(node => node.props.id === 'rc-detail-tab-history').props.onClick(); await page.render();
    assert.equal(reads('adoptions'), 1, '打开采用记录读取一次');
    ticket = 'b';
    nodes(page.tree).find(node => node.type === 'button' && text(node) === '读取范围').props.onClick(); await page.render();
    nodes(page.tree).find(node => node.props['aria-label'] === '候选读取开始').props.onChange({ target: { value: '2026-10-01 00:00:00' } }); await page.render();
    nodes(page.tree).find(node => node.props['aria-label'] === '候选读取结束').props.onChange({ target: { value: '2026-10-02 00:00:00' } }); await page.render();
    nodes(page.tree).find(node => node.type === 'form' && node.props.className === 'rc-range').props.onSubmit({ preventDefault() {} }); await page.render();
    assert.equal(reads('workspace'), 2, '换读取范围重读候选');
    assert.equal(nodes(page.tree).find(node => node.props.transfer === 'export').props.disabled, false, '新范围已读回');
    assert.equal(reads('adoptions'), 1, '换读取范围读回新的快照票时采用记录不重读');
  }
  const base = { run_ref: runRef, candidate_ref: third, operation_ref: operationRef, selected_row_ref: otherRowRef };
  const candidate = await candidateWorkspace(base, value);
  assert.equal(candidate.chosen.row_ref, rowRef, 'rowRef 指向其他工序时按 operation_ref 定位目标工序');
  assert(!candidate.captions.at(-1).range, '共享页头保持唯一候选身份，时间范围由甘特读取工具负责');
  // A6：候选页按资源真实收窄了可见安排时，试调入口拿到这份资源筛选；没有资源收窄时不带。
  assert.equal(nodes(candidate.tree).find(node => node.type === 'trial').props.resourceFocus, null, '没有资源收窄时试调入口不带资源筛选');
  const focusedValue = clone(value);
  focusedValue.data.tasks[1].occupied_operator_refs = [resourceRef];
  const focused = await candidateWorkspace({ ...base, resource_kind: 'operator', resource_ref: resourceRef }, focusedValue);
  assert.deepEqual(clone(nodes(focused.tree).find(node => node.type === 'trial').props.resourceFocus), { ref: resourceRef, kind: 'operator' }, '候选页的资源收窄交给试调入口');
  // 页头读取范围与折叠说明（标题、时间边界、导出句）都读当前展示结果的 time_scope。
  const rangeTexts = tree => { const heading = nodes(tree).find(node => node.type === 'span' && node.props.title && text(node).includes('查看范围')), notes = nodes(tree).find(node => node.type === 'details' && text(node).includes('时间边界'));
    return { heading: text(heading).replace(/\s+/g, ''), title: heading.props.title, summary: text(notes.children[0]).trim(), notes: text(notes).replace(/\s+/g, '') }; };
  const candidateRange = rangeTexts(candidate.tree);
  assert(candidateRange.heading.startsWith('查看范围：全部时间') && candidateRange.title === '全部保存时间' && candidateRange.summary === '范围与导出说明' && candidateRange.notes.includes('时间边界：全部保存时间。') && candidateRange.notes.includes('导出当前读取范围的全部安排与未安排记录。'), '候选不带起止读全部保存记录：返回 null/null 写全部时间，保留导出说明');
  const gantt = nodes(candidate.tree).find(node => node.type === 'candidate-gantt'), detailToggle = nodes(expand(gantt.props.toolbarActions)).find(node => node.type === 'button'), reads = candidate.calls.length;
  assert.equal(detailToggle.props['aria-expanded'], true); detailToggle.props.onClick(); await candidate.render();
  assert(!nodes(candidate.tree).some(node => node.type === 'candidate-detail')); assert.equal(candidate.calls.length, reads, '甘特工具栏详情开关只切换展示，不重读或改变工序定位');
  assert.strictEqual(nodes(candidate.tree).find(node => node.type === 'candidate-gantt').props.selected, candidate.chosen);
  nodes(candidate.tree).find(node => node.type === 'candidate-gantt').props.onSelect(value.data.tasks[2], null, false); await candidate.render();
  assert(!nodes(candidate.tree).some(node => node.type === 'candidate-detail'), '键盘步进甘特选择保持收起详情');
  nodes(candidate.tree).find(node => node.type === 'candidate-gantt').props.onSelect(value.data.tasks[2], null, true); await candidate.render();
  assert.strictEqual(nodes(candidate.tree).find(node => node.type === 'candidate-detail').props.task, value.data.tasks[2], '显式点击甘特条选中工序并自动展开详情');
  const closeAfterClick = nodes(expand(nodes(candidate.tree).find(node => node.type === 'candidate-gantt').props.toolbarActions)).find(node => node.type === 'button');
  closeAfterClick.props.onClick(); await candidate.render();
  assert(!nodes(candidate.tree).some(node => node.type === 'candidate-detail'));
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
const detailPaneDefaults = { selectedBatchRef: null, selectedBatch: null, selectedBatchWindowMatch: false, onSelectBatch() {}, onHydrateBatch() {}, closedOutIntent: { arm() {}, cancel() {}, consume() { return false; } }, pairSummary: null, onResolvePairSummary() {}, chainQuery: {}, onChainQuery() {}, onDrill() {}, onChooseReference() {}, liveBatchState: { entries: new Map(), errors: new Set() }, pinRevision: 0, onReportPinRefs() {}, onRefreshPinActions() {}, enabled: true };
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
    const paneMod1 = runFiles(paneCtx1, ['WorkbenchFormat.js', 'WorkbenchTerms.js', 'WorkbenchPlanImpact.jsx', 'shared/session/query.js', 'RunDecisionDetails.jsx']);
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
    assert(text(tree).includes('工序安排一致。') && nodes(tree).find(row => row.type === 'button' && text(row) === '查看全部批次').props.disabled === true,
      '刷新明细读取进行中保留上一次的安排一致判断（同分面展示保留值），依赖当前结果的动作不可用');
    waiting[1].resolve(detailsFixture('batches', waiting[1].q)); await render();
    assert(!text(tree).includes('工序安排一致'), '刷新后的新明细到达即换掉旧的安排一致判断');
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
    const state = hooks(), reads = [], heldDetails = [], b2Ref = 'd'.repeat(48), b2ResourceRef = '6'.repeat(48), operatorRef = '7'.repeat(48);
    let holdDetails = false;
    const delivery = (planned, closed, count = 1) => ({ operation_count: count, scheduled_operation_count: closed ? 0 : count, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, completion_state: 'complete',
      planned_finish: planned, partial_planned_finish: null, risk: 'on_time', delay_hours: 0, delivery_source: closed ? 'closed_out_actual' : 'planned' });
    const closedOp = { operation_ref: operationRef, batch_ref: batchRef, batch_label: 'B1', part_label: '件一', sequence: 1, process_label: '车削', piece_id: null, quantity: 3,
      before: { row_ref: rowRef, start: '2026-10-01T08:00:00', end: '2026-10-01T10:00:00', machine: { ref: resourceRef, label: '设备 1' }, operator: { ref: operatorRef, label: '人员 1' }, supplier: null, source: 'internal', retention_reason: 'none', occupied_segments: [], data_gaps: [] }, after: null,
      before_state: { status: 'arranged', reason: null }, after_state: { status: 'closed_out', reason: { code: 'closed_out_batch', message: '整批已在排产起日前完工结案，采用后退出新正式计划。' } },
      start_delta_hours: null, end_delta_hours: null, status_changed: true, machine_changed: null, operator_changed: null, supplier_changed: null, source_changed: null,
      changed_fields: ['status', 'start', 'end', 'machine', 'operator', 'source'], change_kinds: ['removed', 'status_changed'],
      constraints: { execution_state: 'complete', data_quality: 'complete', protected_at_admission: true, selected_retention_reason: null, reference_retention_reason: 'none', known_completed_quantity: 3, remaining_quantity: 0, first_actual_start: '2026-09-30T08:00:00', confirmed_finish: '2026-09-30T10:00:00', reasons: [{ code: 'actuals_preserved', message: '已开工工序保留原安排。' }] }, data_gaps: [] };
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
          { batch_ref: b2Ref, batch_id: 'B2', plan_code: null, part_no: 'P2', part_label: '件二', quantity: 3, priority: 'normal', due_date: '2026-09-20', due_state: 'specified', due_issue: null,
            before: { ...delivery('2026-09-25T10:00:00', false, 2), risk: 'overdue', delay_hours: 120 }, after: { ...delivery('2026-09-25T10:00:00', false, 2), risk: 'overdue', delay_hours: 120 }, finish_delta_hours: 0, delay_delta_hours: 0, change_kinds: ['unchanged'], attention_kinds: ['overdue'],
            operation_change_count: 0, operation_unknown_count: 0, operation_changes_state: 'complete',
            color_tier: 'green', old_finish_at: '2026-09-25T10:00:00', new_finish_at: '2026-09-25T10:00:00', shift_hours: 0, slack_hours: -120, machine_change_count: 0, is_pinned: false, still_overdue: true, due_date_changed: false, attribution_kind: 'plan_difference', reason_code: null, membership_state: 'both',
            drill: batchDrill(b2Ref) },
          { batch_ref: batchRef, batch_id: 'B1', plan_code: null, part_no: 'P1', part_label: '件一', quantity: 3, priority: 'normal', due_date: '2026-10-05', due_state: 'specified', due_issue: null,
            before: delivery('2026-10-01T10:00:00', false, 1), after: delivery('2026-09-30T10:00:00', true, 1), finish_delta_hours: null, delay_delta_hours: null, change_kinds: ['unknown'], attention_kinds: [],
            operation_change_count: 0, operation_unknown_count: 0, operation_changes_state: 'complete',
            color_tier: 'neutral', old_finish_at: '2026-10-01T10:00:00', new_finish_at: '2026-09-30T10:00:00', shift_hours: null, slack_hours: 134, machine_change_count: 0, is_pinned: false, still_overdue: false, due_date_changed: false, attribution_kind: 'plan_difference', reason_code: null, membership_state: 'both',
            drill: batchDrill(batchRef) }];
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
        // holdDetails 为真时明细读取挂起（heldDetails），由测试按次放行，停在「父级已换票、明细自己的读取还在途」的窗口。
        'RunDecisionAPI.js': { ...API, decisionDetails: (run, q, section) => { reads.push({ q: clone(q), section }); const value = answer(q, section);
          return holdDetails ? new Promise(resolve => heldDetails.push(() => resolve(value))) : Promise.resolve(value); } },
      },
    });
    const detailsMod = runFiles(ctx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'WorkbenchPlanImpact.jsx', 'shared/session/query.js', 'BatchContract.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunOperationEffort.jsx', 'RunDecisionDetails.jsx'])('RunDecisionDetails.jsx');
    const result = clone(summaryPayload); result.data.scope = comparisonScope({ comparison_mode: 'admission_official' }); result.data.baseline = clone(officialBaseline);
    let pendingClosedOut = null;
    const props = { result, section: 'differences', query: {}, onQuery: value => { props.query = value; }, ...detailPaneDefaults,
      selectedBatchRef: b2Ref, chainQuery: { batch_ref: b2Ref, change_kind: 'changed', resource_ref: b2ResourceRef },
      onSelectBatch: batchRow => {
        pendingClosedOut = null;
        props.selectedBatchRef = batchRow ? batchRow.batch_ref : null;
        props.selectedBatch = batchRow;
        props.selectedBatchWindowMatch = Boolean(batchRow);
      },
      onHydrateBatch: batchRow => {
        props.selectedBatch = batchRow;
        props.selectedBatchWindowMatch = Boolean(batchRow);
      },
      closedOutIntent: {
        arm: (snapshotRef, queryKey) => { pendingClosedOut = { snapshotRef, queryKey }; },
        cancel: () => { pendingClosedOut = null; },
        consume: (snapshotRef, queryKey, items) => {
          const intent = pendingClosedOut;
          if (!intent) return false;
          pendingClosedOut = null;
          if (intent.snapshotRef !== snapshotRef || intent.queryKey !== queryKey) return false;
          const closedRow = items.find(row => row.after.delivery_source === 'closed_out_actual');
          if (!closedRow) return false;
          props.selectedBatchRef = closedRow.batch_ref;
          props.selectedBatch = closedRow;
          props.selectedBatchWindowMatch = true;
          props.chainQuery = { ...props.chainQuery, batch_ref: closedRow.batch_ref, resource_ref: undefined, change_kind: 'all', page: 1, snapshot_ref: undefined };
          return true;
        },
      }, onResolvePairSummary: summary => { props.pairSummary = summary; },
      onChainQuery: value => { props.chainQuery = value; } };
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
    assert(fullClosedText.includes('当前方案保留原因 无安排 · 固定对照保留原因 无'), '两侧保留原因按词表显示，没有安排的一侧写无安排：' + fullClosedText);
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
    assert(allSelects().length >= 6 && allSelects().every(node => node.props.disabled === true), 'RunDecisionDetails.Pane 直接处于过渡展示（stale=true，如交期面板）时禁用批次与工序链全部筛选排序下拉框');
    props.stale = false; await render();
    assert(allSelects().every(node => node.props.disabled === false), '退出过渡展示后筛选排序下拉框恢复可用');
    // 同一候选父刷新（首屏换快照票，候选、对照与时间窗不变）：批次表、五档汇总与右侧工序链按新票各重读一次，
    // 读取进行中继续显示上一次结果、不闪空，依赖当前结果的导出不交出；新结果读回后恢复。
    const batchRows = () => nodes(tree).filter(node => node.props['data-decision-batch'] !== undefined);
    const tierStrip = () => nodes(tree).find(node => node.props.className === 'wb-impact-summary');
    const chainRows = () => nodes(chain()).filter(node => node.props['data-decision-operation'] !== undefined);
    const exports = () => nodes(tree).filter(node => node.type === 'decision-export');
    const before = { batches: batchRows().length, tiers: text(tierStrip()), operations: chainRows().length, reads: reads.length };
    assert(before.batches > 0 && before.operations > 0 && before.tiers.includes('批') && exports().length === 2 && exports().every(node => node.props.result), '父刷新前批次表、五档汇总与工序链都已读到');
    holdDetails = true; props.result = { ...props.result, meta: { ...props.result.meta, snapshot_ref: 'r'.repeat(32) } }; await render();
    assert.deepEqual(reads.slice(before.reads).map(row => row.section).sort(), ['batches', 'operations'], '换首屏票时批次与工序链各按新票重读一次');
    assert.equal(batchRows().length, before.batches, '同候选父刷新的读取进行中批次表不闪空');
    assert.equal(text(tierStrip()), before.tiers, '同候选父刷新的读取进行中五档汇总不闪空');
    assert(chain() && chainRows().length === before.operations && chain().props['aria-busy'] === true, '同候选父刷新的读取进行中右侧工序链不闪空并标 aria-busy');
    assert(exports().every(node => node.props.result === null), '读取进行中批次与工序链导出不交出旧结果');
    holdDetails = false; heldDetails.splice(0).forEach(resolve => resolve()); await render();
    assert(exports().every(node => node.props.result) && chain().props['aria-busy'] === undefined, '新结果读回后导出恢复');
  }
  const calls = [], state = hooks();
  const paneCtx2 = createSandbox({
    react: state.React,
    stubs: {
      'resource-contract.js': {},
      'RunDecisionAPI.js': { ...API, decisionDetails: async (run, q, section) => { calls.push(clone(q)); if (calls.length === 1) throw new Error('读取失败'); return detailsFixture(section, q); } },
    },
  });
  const paneMod2 = runFiles(paneCtx2, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'WorkbenchPlanImpact.jsx', 'shared/session/query.js', 'BatchContract.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunOperationEffort.jsx', 'RunDecisionDetails.jsx']);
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
  Object.assign(deferred.items[0], { finish_delta_hours: null, delay_delta_hours: null, operation_change_count: 1, operation_unknown_count: 0, operation_changes_state: 'complete', attention_kinds: ['deferred'], color_tier: 'neutral', shift_hours: null, slack_hours: null, machine_change_count: 0, is_pinned: false, still_overdue: false, due_date_changed: false, attribution_kind: 'plan_difference', reason_code: null, membership_state: 'both' });
  const defaultPinProps = { onPinBatch() {}, onPinAndReplan() {}, pinBusy: false, stale: false, liveBatchState: { entries: new Map([[batchRef, 'deleted']]), errors: new Set() } };
  const selected = [], master = expand(h(detailsMod.BatchList, { data: deferred, difference: true, selectedRef: batchRef, onSelect: row => selected.push(row.batch_ref), ...defaultPinProps }));
  const masterText = visibleText(master).replace(/\s+/g, ' ');
  assert(masterText.includes('1 道工序有变化') && masterText.includes('批次末端 差值待确认'), '双侧待料无整批完工时末端差值待确认并保留中间工序变化');
  assert(!masterText.includes('道工序差值待确认') && !masterText.includes('预计按期'), '已计入变化的工序不重复记作未知，待料缺项保留真实未知交付');
  // 主表完工格没有整批完工时刻时与导出同词（WorkbenchTerms.delivery_completion_label），已排部分结束时刻另起小字。
  const masterCells = (tree, ref) => nodes(nodes(tree).find(node => node.props['data-decision-batch'] === ref)).filter(node => node.type === 'td').map(cell => visibleText(cell).replace(/\s+/g, ' '));
  const partialText = '已排部分至 ' + Format.compactDateTime(finish), deferredCells = masterCells(master, batchRef);
  assert(deferredCells[2].includes('因缺料暂未安排') && deferredCells[2].includes(partialText) && !deferredCells[2].includes('待料未排'), '纯待料批次完工格显示因缺料暂未安排并保留已排部分结束时刻：' + deferredCells[2]);
  // C1：同时有普通漏排与阶段待料的批次是 incomplete，完工格写工序未排齐，不因有待料改口；右侧交付状态仍分列两种原因的道数。
  const mixed = clone(deferred);
  mixed.items[0].after = { ...clone(deferred.items[0].after), operation_count: 3, ordinary_unscheduled_operation_count: 1, deferred_operation_count: 1, completion_state: 'incomplete' };
  const [, , mixedFinish, mixedRisk] = masterCells(expand(h(detailsMod.BatchList, { data: mixed, difference: false, selectedRef: null, onSelect() {}, ...defaultPinProps })), batchRef);
  assert(mixedFinish.includes('工序未排齐') && mixedFinish.includes(partialText) && !mixedFinish.includes('因缺料暂未安排') && !mixedFinish.includes('待料未排'), '混合未排批次完工格显示工序未排齐并保留已排部分结束时刻：' + mixedFinish);
  assert(mixedRisk.includes('1 道工序因其他原因未安排') && mixedRisk.includes('1 道工序因缺料暂未安排') && mixedRisk.includes('1 / 3 道已安排'), '混合未排批次交付状态保留两种原因的道数：' + mixedRisk);
  nodes(master).find(row => row.type === 'button').props.onClick(); assert.equal(selected.at(-1), batchRef);
  const opSample = detailsFixture('operations', { comparison_mode: 'admission_official' }).data.items[0], chainOperatorRef = '7'.repeat(48);
  const singleEffort = { ...clone(opSample.effort), target_quantity: 1, remaining_quantity: 1, standard_total_hours: 1 };
  const singleSideEffort = side => ({ ...clone(side), target_quantity: 1, execution_target_quantity: 1, remaining_quantity: 1, processing_standard_hours: 0.5, required_standard_hours: 1, standard: clone(singleEffort) });
  const arrangement = (start, end) => ({ row_ref: rowRef, start, end, machine: { ref: resourceRef, label: '设备 1' }, operator: { ref: chainOperatorRef, label: '人员 1' }, supplier: null, source: 'internal', retention_reason: 'none', occupied_segments: [], data_gaps: [] });
  const known = { operation_ref: operationRef, batch_ref: batchRef, batch_label: 'B-001', part_label: '零件', sequence: 1, process_label: '车削', piece_id: null, quantity: 1,
    before: arrangement('2026-10-01T11:06:00', '2026-10-01T13:00:00'),
    after: arrangement('2026-10-01T11:10:48', '2026-10-01T13:00:00'),
    before_state: { status: 'arranged', reason: null }, after_state: { status: 'arranged', reason: null }, start_delta_hours: 0.08, end_delta_hours: 0, status_changed: false, machine_changed: false, operator_changed: false, supplier_changed: false, source_changed: false, changed_fields: ['start'], change_kinds: ['moved'],
    runtime_effort: { before: singleSideEffort(opSample.runtime_effort.before), after: singleSideEffort(opSample.runtime_effort.after) }, effort: clone(singleEffort), constraints: { execution_state: 'unreported', data_quality: 'complete', protected_at_admission: false, selected_retention_reason: 'none', reference_retention_reason: 'none', known_completed_quantity: 0, remaining_quantity: 1, first_actual_start: null, confirmed_finish: null, reasons: [] }, data_gaps: [], drill: deferred.items[0].drill };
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
  const drillDetailsMod = runFiles(drillCtx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'WorkbenchPlanImpact.jsx', 'shared/session/query.js', 'BatchContract.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunOperationEffort.jsx', 'RunDecisionDetails.jsx'])('RunDecisionDetails.jsx');
  const renderBatchChain = (batch, result = payload) => drillState.render(() => expand(h(drillDetailsMod.BatchChain, { result, batch, difference: false, query: {}, onQuery() {}, onDrill: target => drillTargets.push(target), batchDrill: target => drillTargets.push(target), onRefreshPinActions() {}, headingRef: { current: null }, enabled: false, ...defaultPinProps })));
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
  // 批次末端与拖期：未指定交期的批次拖期写“未指定交期”，没有比较基准时写“比较基准缺失”，都不写“差值待确认”。
  const chainDelay = (batch, result) => nodes(renderBatchChain(batch, result)).filter(row => row.type === 'span').map(row => text(row).replace(/\s+/g, ' ').trim()).find(value => value.startsWith('拖期'));
  assert.equal(chainDelay({ ...clone(completeBatch), due_date: '9999-12-31', due_state: 'unspecified', due_issue: null, delay_delta_hours: null }), '拖期 未指定交期');
  assert.equal(chainDelay({ ...clone(completeBatch), delay_delta_hours: null }, { ...clone(payload), data: { ...clone(data), baseline: { ...clone(data.baseline), state: 'unavailable' } } }), '拖期 ' + Terms.arrangement_states.unavailable);
  // 两侧交付依据或实绩时间不同（批次行 delivery_comparable 为 false）：批次末端与拖期都写这一句；可比较但交期已清空的拖期写“未记录交期”。
  const basisChain = text(renderBatchChain({ ...clone(completeBatch), delivery_comparable: false, finish_delta_hours: null, delay_delta_hours: null })).replace(/\s+/g, ' ');
  assert.equal(basisChain.split('交付依据或实绩时间不同').length - 1, 2, basisChain);
  assert(basisChain.includes('拖期 交付依据或实绩时间不同'), basisChain);
  assert.equal(chainDelay({ ...clone(completeBatch), delivery_comparable: true, due_date: null, due_state: 'invalid', due_issue: 'due_date_missing', delay_delta_hours: null }), '拖期 未记录交期');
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
      remaining_work: { operation_count: count, metrics: clone(metrics) }, issues: unfinished ? [state === 'unknown' ? 'no_admission_baseline' : 'operations_unscheduled'] : [],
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
  const state = hooks(), calls = [], links = []; let unlocks = 0;
  const compCtx = createSandbox({
    react: state.React,
    stubs: {
      // 用户改工序安排筛选、批次顺序、翻页或每页条数时解开侧栏锁；首读、刷新与父读取换候选不解锁。
      'WorkbenchPageContext.jsx': { usePageLocate: () => ({ unlockSidebar() { unlocks++; } }) },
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
  nodes(tree).find(row => row.props['aria-label'] === '刷新批次工序安排').props.onClick(); await render();
  assert.equal(unlocks, 0, '工序安排首读与刷新不解锁侧栏');
  nodes(tree).find(row => row.type === 'pager').props.onPage(2); await render();
  assert.equal(calls.at(-1).value.page, 2); assert.equal(calls.at(-1).value.snapshot_ref, snapshot); assert.equal(unlocks, 1, '工序安排翻页解锁侧栏');
  props.result.data.scope.selected_candidate_ref = first; bindRecommendationScope(props.result); props.query = { ...props.query, page: 1 }; delete props.query.snapshot_ref; await render();
  assert.equal(calls.at(-1).value.page, 1); assert.equal(calls.at(-1).value.snapshot_ref, undefined); assert.equal(calls.at(-1).value.selected_candidate_ref, first);
  assert.equal(props.query.completion_candidate_ref, undefined, '工序安排叶不保存第二条候选选择');
  assert.equal(unlocks, 1, '父读取换候选不解锁侧栏');
  nodes(tree).find(row => row.type === 'select' && row.props.value === 'complete').props.onChange({ target: { value: 'closed_out' } }); await render();
  assert.equal(calls.at(-1).value.completion_filter, 'closed_out'); assert.equal(unlocks, 2, '工序安排换筛选解锁侧栏');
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
  const leaf = { open: true, process_candidate_ref: first, sort: 'primary_value', order: 'desc', page: 2, size: 20, snapshot_ref: snapshot };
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
  const normalizedLeaf = { open: true, process_candidate_ref: first, sort: 'primary_value', order: 'desc', page: 1, size: 20 };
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
    const exported = await API.decisionExport(nativeRun, { ...q, sort: 'primary_value', order: 'desc', page: 2, size: 50 }, snapshot, format, undefined, 'process');
    assert.equal(exported.filename, '排产方案对比.' + format); assert.equal(exported.row_count, 69);
    const sent = calls.at(-1).url.searchParams;
    assert.equal(sent.get('filter_section'), 'process'); assert.equal(sent.get('process_candidate_ref'), nativeCandidate); assert.equal(sent.get('sort'), 'primary_value');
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
  assert.equal(nodes(metadataTree).find(node => node.props['data-first-found-seq'] !== undefined).props['data-first-found-seq'], algorithm.first_found_seq);
  assert(text(metadataTree).replace(/\s+/g, '').includes('第' + algorithm.first_found_seq + '次排法计算'), '候选首次发现按排法计算序号表达');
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
    assert.deepEqual(Object.keys(process.summary).sort(), ['elapsed_ms', 'first_complete_seq', 'first_improvement_seq', 'last_improvement_seq'].sort());
    assert.equal(process.summary.last_improvement_seq, null, '真实快速生成未改善，按保存事实显示');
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
  assert.deepEqual(acceptedImprovement, clone(improved), '受控 v2 保存过程经真实投影后经传输层原样读取');
  assert.deepEqual(improved.progress.points.map(point => [point.seq, point.flags]),
    [[1, ['first_valid']], [7, ['strict_improvement']], [146, ['first_complete']], [318, ['final']]]);
  const curveState = hooks(), curveCtx = createSandbox({ react: curveState.React });
  const curveMod = runFiles(curveCtx, ['RunDecisionProcessChart.jsx']);
  const chartProps = value => ({ progress: value.progress, objective: value.selected_objective, scopes: value.scopes,
    consumedDecodes: value.budget.consumed_decodes, anchorSeq: value.candidate.first_found_seq, lastImprovementSeq: value.summary.last_improvement_seq });
  const curveProps = chartProps(acceptedImprovement);
  const circles = (tree, flags) => nodes(tree).filter(node => node.type === 'circle' && (flags === undefined || node.props['data-progress-flags'] === flags));
  let curveTree; const renderCurve = () => { curveTree = curveState.render(() => expand(curveMod('RunDecisionProcessChart.jsx').Chart(curveProps))); };
  renderCurve(); assert.equal(nodes(curveTree).find(node => node.props['data-process-last-improvement-seq'] !== undefined).props['data-process-last-improvement-seq'], 7);
  assert.equal(circles(curveTree).find(node => node.props['data-selected']).props['data-progress-seq'], 146, '默认选中来源候选首次发现序号的保存点');
  assert.equal(circles(curveTree).length, 4, '整次运行评分已知：部分排齐与完整范围的保存点都上曲线');
  assert.deepEqual(nodes(curveTree).filter(node => node.props.className === 'rd-process-line').length, 2, '评价范围变化处断开另起一段');
  assert.deepEqual(nodes(curveTree).filter(node => node.props.className === 'rd-process-phase-marker').map(node => node.props['data-process-changes']), ['phase', 'phase scope'],
    '相邻保存点的阶段与评价范围变化各标一次');
  {
    const finalSlot = nodes(curveTree).find(node => node.props.className === 'rd-process-chart-summary').children[1];
    assert.equal(finalSlot.props['data-process-winner-reason'], undefined);
    assert(text(finalSlot).includes('最终结果') && text(finalSlot).includes(' ' + acceptedImprovement.selected_objective.unit) && !text(finalSlot).includes('—'), '有 final 时最终结果槽位展示真实数值与单位');
  }
  assert.deepEqual(nodes(curveTree).filter(node => node.type === 'option').map(node => text(node).replace(/\s+/g, '')),
    ['算法超期批次（批次）', '算法加权拖期（小时）', '算法总拖期（小时）', '已排跨度（小时）', '算法工种切换（次）'], '观察指标的名称与单位直接取保存的评分字段');
  const improvementButton = nodes(curveTree).find(node => node.type === 'button' && text(node).includes('改善阶段'));
  assert.equal(improvementButton.props.disabled, false); assert(text(improvementButton).includes('第 7 次'));
  assert.equal(circles(curveTree, 'strict_improvement').length, 1, '第 7 次排法计算的改善点显示');
  improvementButton.props.onClick(); renderCurve(); assert.equal(curveTree.props['data-process-window'], 'improvements');
  assert.equal(circles(curveTree, 'final').length, 0, '改善阶段截到第 7 次评分改善，第 318 次的 final 留在全过程');
  const noGain = processRaw.process_by_objective.min_overdue;
  Object.assign(curveProps, chartProps(noGain));
  renderCurve(); assert.equal(curveTree.props['data-process-window'], 'full'); assert(!nodes(curveTree).some(node => node.props['data-process-last-improvement-seq'] !== undefined));
  assert.equal(nodes(curveTree).find(node => node.type === 'button' && text(node).includes('改善阶段')).props.disabled, true, '真实快速生成无改善采用 null 事实');
  // Above its point limit the kernel keeps a sample; the page then says how many progress events the direction had.
  const sampled = { ...acceptedImprovement, progress: { ...acceptedImprovement.progress, event_total_count: 260 } };
  Object.assign(curveProps, chartProps(sampled));
  renderCurve();
  assert(nodes(curveTree).some(node => node.type === 'path' && node.props['data-sampled']), '采样后的趋势线带采样标记');
  assert(text(curveTree).replace(/\s+/g, '').includes('已保存4/260个进展事件'), '采样时说明保存点数与原进展事件数');
  const sampledWindow = nodes(curveTree).find(node => node.type === 'button' && text(node).includes('改善阶段'));
  assert.equal(sampledWindow.props.disabled, false); assert(text(sampledWindow).includes('第 7 次'));
  sampledWindow.props.onClick(); renderCurve(); assert.equal(curveTree.props['data-process-window'], 'improvements');
  assert.equal(circles(curveTree, 'final').length, 0);
  // 采样只保留首个有效、首次排齐与最终记录这几类里程碑，评分改善点可能被省掉。
  const withoutImprovementPoint = { ...sampled.progress, points: sampled.progress.points.filter(point => !point.flags.includes('strict_improvement')) };
  Object.assign(curveProps, { progress: withoutImprovementPoint });
  renderCurve(); assert.equal(nodes(curveTree).find(node => node.props['data-process-last-improvement-seq'] !== undefined).props['data-process-last-improvement-seq'], 7);
  assert.equal(circles(curveTree, 'strict_improvement').length, 0);
  const omittedWindow = nodes(curveTree).find(node => node.type === 'button' && text(node).includes('改善阶段'));
  assert.equal(omittedWindow.props.disabled, false); assert(text(omittedWindow).includes('第 7 次'), '采样省略末改善点时图表仍显示保存的最后改善序号');
  assert.equal(curveTree.props['data-process-window'], 'improvements');
  assert.equal(circles(curveTree, 'final').length, 0);
  // 两类真实无赢家运行（缺料整次运行评分分量都不可用；两张策略卡排齐的工序集合不同、部分范围不可比）：最终结果槽位写后端的
  // 唯一中文原因，不留空数值与孤立单位；评分已知的保存点照常上曲线。
  const unavailableViews = {};
  for (const [code, { view }] of Object.entries(controlledRaw.unavailable)) {
    const viewQuery = { ...view.filters, selected_candidate_ref: view.scope.selected_candidate_ref, reference_candidate_ref: view.scope.reference.candidate_ref };
    delete viewQuery.section;
    const accepted = unavailableViews[code] = await readProcess(envelope(view), view.run_ref, viewQuery);
    assert.deepEqual(accepted, clone(view), '无赢家运行的保存过程经真实投影后经传输层原样读取：' + code);
    assert(accepted.progress.points.length > 0 && !accepted.progress.points.some(point => point.flags.includes('final')), '无赢家方向没有最终点：' + code);
    const unavailableState = hooks(), unavailableMod = runFiles(createSandbox({ react: unavailableState.React }), ['RunDecisionProcessChart.jsx']);
    const unavailableTree = unavailableState.render(() => expand(unavailableMod('RunDecisionProcessChart.jsx').Chart(chartProps(accepted))));
    const finalSlot = nodes(unavailableTree).find(node => node.props['data-process-winner-reason'] === code);
    assert(finalSlot, '无赢家时最终结果槽位输出 data-process-winner-reason：' + code);
    const slotText = text(finalSlot);
    assert(slotText.includes('最终结果') && slotText.includes(accepted.progress.winner_reason_text), '无赢家时展示后端唯一中文原因：' + code);
    assert(!slotText.includes('—') && !slotText.includes(' ' + accepted.selected_objective.unit), '无赢家时省去空数值占位与孤立单位：' + code);
    assert.equal(circles(unavailableTree).length, accepted.progress.points.filter(point => point.primary_value !== null).length, '评分已知的观察点全部保留：' + code);
  }
  assert.equal(unavailableViews.score_components_unavailable.progress.points.filter(point => point.primary_value !== null).length, 0);
  assert.equal(unavailableViews.partial_scopes_incomparable.progress.points.filter(point => point.primary_value !== null).length, 2);
  // P / W / D 连续交互契约：P 是当前方向全部保存事件，W 是 P 中不超过当前显示范围上限的事件（光标、滑杆、方向键、前后按钮、
  // 选中详情与读屏都只在 W 里走），D 是 W 中当前观察指标有已知值的绘图点（圆点、选中高亮环、引导线、悬停命中）。
  {
    const changeover = await readProcess(envelope(controlledRaw.improvement_changeover), controlledRaw.improvement_changeover.run_ref,
      { ...improvementQuery, objective: 'min_changeover', process_candidate_ref: controlledRaw.improvement_changeover.candidate.candidate_ref });
    assert.deepEqual(changeover, clone(controlledRaw.improvement_changeover));
    assert.deepEqual(changeover.progress.points.map(point => [point.seq, point.flags]),
      [[1, ['first_valid']], [7, ['strict_improvement']], [146, ['first_complete']], [205, ['strict_improvement']], [318, ['final']]]);
    const box = { focused: 0, focus() { this.focused += 1; }, getBoundingClientRect: () => ({ left: 0, width: 800 }) };
    const mount = value => {
      const state = hooks(), chart = runFiles(createSandbox({ react: state.React }), ['RunDecisionProcessChart.jsx'])('RunDecisionProcessChart.jsx');
      const view = { props: value, tree: null };
      view.render = () => { view.tree = state.render(() => expand(chart.Chart(view.props))); nodes(view.tree).find(node => node.type === 'svg').props.ref.current = box; return view; };
      return view.render();
    };
    const selectedSeq = view => { const found = circles(view.tree).filter(node => node.props['data-selected']); assert(found.length <= 1); return found.length ? found[0].props['data-progress-seq'] : null; };
    const cardTitle = view => { const card = nodes(view.tree).find(node => node.props.className === 'rd-process-point-card'); return card ? text(nodes(card).find(node => node.type === 'strong')).replace(/\s+/g, '') : null; };
    const unselectedOf = view => { const note = nodes(view.tree).find(node => node.props['data-process-unselected'] !== undefined); return note ? note.props['data-process-unselected'] : null; };
    const sliderOf = view => nodes(view.tree).find(node => node.type === 'input' && node.props['aria-label'] === '查看过程保存点');
    const svgOf = view => nodes(view.tree).find(node => node.type === 'svg');
    const guideOf = view => nodes(view.tree).find(node => node.props.className === 'rd-process-guide');
    const announced = view => text(nodes(view.tree).find(node => node.props.id === 'process-chart-selected'));
    const press = (view, key) => { let prevented = false; svgOf(view).props.onKeyDown({ key, preventDefault() { prevented = true; } }); view.render(); return prevented; };
    const showWindow = (view, label) => { nodes(view.tree).find(node => node.type === 'button' && text(node).includes(label)).props.onClick(); return view.render(); };
    const button = (view, label) => nodes(view.tree).find(node => node.type === 'button' && node.props['aria-label'] === label);
    const circleAt = (view, seq, flags) => circles(view.tree, flags).find(node => node.props['data-progress-seq'] === seq);
    const xOf = (seq, limit) => 8 + seq / limit * 784;

    // 1. 全过程选最终点 → 切改善阶段：窗外手选被清掉，按来源候选的首次发现序号重新定位，显示范围不被选点改回全过程。
    const co = mount(chartProps(changeover));
    assert.equal(co.tree.props['data-process-window'], 'full'); assert.equal(selectedSeq(co), 205); assert.equal(cardTitle(co), '评分改善·第205次排法计算');
    assert(guideOf(co), '选中点有已知值时显示引导线');
    assert.equal(press(co, 'End'), true); assert.equal(selectedSeq(co), 318); assert.equal(cardTitle(co), '最终结果·第318次排法计算');
    showWindow(co, '改善阶段'); assert.equal(co.tree.props['data-process-window'], 'improvements');
    assert.equal(circleAt(co, 318), undefined, '改善阶段截到第 205 次评分改善'); assert.equal(selectedSeq(co), 205, '窗外手选清除后回到锚点');
    assert.deepEqual([sliderOf(co).props.min, sliderOf(co).props.max, sliderOf(co).props.value], [1, 4, 4], '选中后滑杆 1..N 对应窗口里第 1..N 个事件');
    press(co, 'End'); assert.equal(selectedSeq(co), 205, 'End 只到当前窗口的末点'); assert.equal(co.tree.props['data-process-window'], 'improvements');
    press(co, 'ArrowRight'); assert.equal(selectedSeq(co), 205, '窗口末点右移不越界');
    press(co, 'Home'); assert.equal(selectedSeq(co), 1); press(co, 'ArrowDown'); assert.equal(selectedSeq(co), 7);
    sliderOf(co).props.onChange({ target: { value: '3' } }); co.render(); assert.equal(selectedSeq(co), 146, '滑杆位置 k 选窗口里第 k 个事件');
    svgOf(co).props.onPointerMove({ clientX: xOf(7, 205) + 3 }); co.render(); assert.equal(selectedSeq(co), 7, '悬停命中最近的绘图点');
    svgOf(co).props.onPointerMove({ clientX: 4 }); co.render(); assert.equal(selectedSeq(co), 7, '绘图区左右留白之外的悬停不改选点');
    const focusedBefore = box.focused; circleAt(co, 146).props.onClick(); co.render();
    assert.equal(selectedSeq(co), 146); assert.equal(box.focused, focusedBefore + 1, '点击圆点后焦点回到图表');
    showWindow(co, '全过程'); assert.equal(co.tree.props['data-process-window'], 'full'); assert.equal(selectedSeq(co), 146, '窗口内的手选跨窗口保留');
    showWindow(co, '改善阶段'); showWindow(co, '全过程'); assert.equal(selectedSeq(co), 146);
    press(co, 'End'); showWindow(co, '改善阶段'); showWindow(co, '全过程');
    assert.equal(selectedSeq(co), 205, '切改善阶段时清掉的窗外手选不会在切回全过程后复活');
    assert(announced(co).includes('第 4 / 5 个保存点') && announced(co).includes('第 205 次排法计算'), '读屏按当前窗口位置播报');

    // 2. 锚点在改善阶段之后：未选状态——无选中高亮环与引导线，详情区说明原因；滑杆、首尾键、方向键、前后按钮与点击圆点都能进入选点。
    const overdue = mount(chartProps(acceptedImprovement));
    assert.equal(selectedSeq(overdue), 146);
    const toUnselected = () => { showWindow(overdue, '全过程'); press(overdue, 'End'); showWindow(overdue, '改善阶段'); };
    toUnselected();
    assert.equal(overdue.tree.props['data-process-window'], 'improvements'); assert.equal(selectedSeq(overdue), null, '锚点在窗口外时不回退到首点');
    assert.equal(circles(overdue.tree).length, 2); assert(circles(overdue.tree).every(node => node.props.r === 4));
    assert.equal(guideOf(overdue), undefined); assert.equal(cardTitle(overdue), null); assert.equal(unselectedOf(overdue), 'anchor_after_window');
    assert(text(nodes(overdue.tree).find(node => node.props['data-process-unselected'])).includes('该候选对应过程点位于改善阶段之后，切换到全过程可定位'));
    assert(announced(overdue).includes('位于改善阶段之后'));
    assert.equal(sliderOf(overdue).props['aria-valuetext'], '未选择保存点');
    const pickerText = view => text(nodes(view.tree).find(node => node.props.className === 'rd-process-point-picker')).replace(/\s+/g, '');
    assert(pickerText(overdue).includes('未选择/2'));
    assert.equal(button(overdue, '上一个过程保存点').props.disabled, false); assert.equal(button(overdue, '下一个过程保存点').props.disabled, false);
    // 未选状态下滑杆停在 0 表示未选择，拖到 1 即选中窗口里第 1 个事件；选中后滑杆从 1 起。
    assert.deepEqual([sliderOf(overdue).props.min, sliderOf(overdue).props.max, sliderOf(overdue).props.value], [0, 2, 0]);
    sliderOf(overdue).props.onChange({ target: { value: '1' } }); overdue.render();
    assert.equal(selectedSeq(overdue), 1, '未选状态下滑杆拖到 1 选中第 1 个窗口事件'); assert(pickerText(overdue).includes('1/2'));
    assert.deepEqual([sliderOf(overdue).props.min, sliderOf(overdue).props.value], [1, 1]);
    for (const [enter, seq] of [
      [() => sliderOf(overdue).props.onChange({ target: { value: '1' } }), 1],
      [() => sliderOf(overdue).props.onChange({ target: { value: '2' } }), 7],
      [() => press(overdue, 'Home'), 1],
      [() => press(overdue, 'End'), 7],
      [() => press(overdue, 'ArrowRight'), 1],
      [() => press(overdue, 'ArrowLeft'), 7],
      [() => button(overdue, '下一个过程保存点').props.onClick(), 1],
      [() => button(overdue, '上一个过程保存点').props.onClick(), 7],
      [() => circleAt(overdue, 1).props.onClick(), 1],
    ]) {
      toUnselected(); assert.equal(selectedSeq(overdue), null);
      enter(); overdue.render();
      assert.equal(selectedSeq(overdue), seq); assert.equal(unselectedOf(overdue), null); assert(guideOf(overdue));
      assert.equal(overdue.tree.props['data-process-window'], 'improvements', '进入选点不改显示范围');
    }
    showWindow(overdue, '全过程'); assert.equal(selectedSeq(overdue), 1, '窗口内手选跨窗口保留');

    // 3. 当前方向没保存来源候选首次发现序号的点（真实的不可比运行：推荐 B 卡首次发现于一次没改变在任最优的排法计算）。
    const incomparable = mount(chartProps(unavailableViews.partial_scopes_incomparable));
    assert.equal(incomparable.tree.props['data-process-window'], 'full'); assert.equal(selectedSeq(incomparable), null);
    assert.equal(unselectedOf(incomparable), 'anchor_not_saved');
    assert(text(nodes(incomparable.tree).find(node => node.props['data-process-unselected'])).includes('当前方向未保存该候选对应序号的过程点'));
    sliderOf(incomparable).props.onChange({ target: { value: '2' } }); incomparable.render();
    assert.equal(selectedSeq(incomparable), 5); assert.equal(cardTitle(incomparable), '评分改善·第5次排法计算');

    // 4. 切到缺项指标（缺料运行全部分量未知）：D 为空，没有圆点与引导线，W 里的保存点仍可用键盘与滑杆查看详情，切指标不丢选点。
    const missing = mount(chartProps(unavailableViews.score_components_unavailable));
    assert.equal(circles(missing.tree).length, 0); assert.equal(guideOf(missing), undefined);
    assert.equal(cardTitle(missing), '保存点2·第4次排法计算', '锚点在 W 里但没有已知值时仍选中并显示详情');
    assert(text(missing.tree).includes('所选指标缺项，当前没有可定位的点'));
    press(missing, 'Home'); assert.equal(cardTitle(missing), '保存点1·第1次排法计算');
    nodes(missing.tree).find(node => node.type === 'select' && node.props['aria-label'] === '计算过程观察指标').props.onChange({ target: { value: 'makespan_hours' } });
    missing.render(); assert.equal(missing.tree.props['data-process-metric'], 'makespan_hours'); assert.equal(cardTitle(missing), '保存点1·第1次排法计算');
    svgOf(missing).props.onPointerMove({ clientX: 400 }); missing.render(); assert.equal(cardTitle(missing), '保存点1·第1次排法计算', '没有绘图点时悬停不改选点');

    // 5. 同序双事件：真实快速生成的第 1 次排法计算同时是首个有效结果与最终记录，两点按保存顺序各自可选。
    const greedy = processRaw.process_by_objective.min_overdue;
    assert.deepEqual(greedy.progress.points.map(point => [point.seq, point.flags]), [[1, ['first_valid', 'first_complete']], [1, ['final']]]);
    const twin = mount(chartProps(greedy));
    assert.equal(circles(twin.tree).length, 2); assert.equal(new Set(circles(twin.tree).map(node => node.props['data-progress-seq'])).size, 1);
    assert.equal(cardTitle(twin), '首个有效方案·第1次排法计算', '锚点取 W 里第一个同序号事件');
    assert.equal(circleAt(twin, 1, 'first_valid first_complete').props['data-selected'], true);
    press(twin, 'ArrowRight'); assert.equal(cardTitle(twin), '最终结果·第1次排法计算'); assert.equal(circleAt(twin, 1, 'final').props['data-selected'], true);
    assert.equal(circleAt(twin, 1, 'first_valid first_complete').props['data-selected'], undefined);
    // 同序双事件与悬停位置等距：悬停留在当前选中的事件上，不跳回保存顺序靠前的那个。
    const hoverTwin = () => { svgOf(twin).props.onPointerMove({ clientX: xOf(1, 1) - 3 }); twin.render(); };
    hoverTwin(); assert.equal(cardTitle(twin), '最终结果·第1次排法计算', '同序双事件选中第 2 条后悬停不跳回第 1 条');
    // 选中的第 2 条画成大圆，完全盖住同坐标的第 1 条小圆，回选第 1 条用方向键。
    press(twin, 'ArrowLeft'); assert.equal(cardTitle(twin), '首个有效方案·第1次排法计算');
    hoverTwin(); assert.equal(cardTitle(twin), '首个有效方案·第1次排法计算', '同序双事件选中第 1 条后悬停仍留在第 1 条');
    circleAt(twin, 1, 'final').props.onClick(); twin.render(); assert.equal(cardTitle(twin), '最终结果·第1次排法计算');
    assert(announced(twin).includes('第 2 / 2 个保存点'));

    // 6. 唯一整数横轴：刻度是 0 到窗口上限之间至多 5 个互不相同的整数，刻度位置与刻度文字用同一个整数。
    const xTicksOf = view => nodes(view.tree).find(node => node.props.className === 'rd-process-x-axis').children;
    for (const [view, limit, expected] of [[co, 318, [0, 80, 159, 239, 318]], [twin, 1, [0, 1]]]) {
      const spans = xTicksOf(view);
      assert.deepEqual(spans.map(span => Number(text(span).replace(/,/g, ''))), expected, '刻度文字就是刻度整数：' + limit);
      assert.deepEqual(spans.map(span => span.props.style.left), expected.map(tick => (8 + tick / limit * 784) / 800 * 100 + '%'), '刻度位置与文字用同一个整数：' + limit);
    }
    showWindow(co, '改善阶段');
    assert.deepEqual(xTicksOf(co).map(span => Number(text(span).replace(/,/g, ''))), [0, 51, 103, 154, 205], '改善阶段的刻度按窗口上限重算');
  }
  // These card-count variants exercise presentation only; they reuse the captured business facts.
  for (const count of [1, 2, 3]) {
    const shown = clone(native); shown.candidates = Array.from({ length: count }, (_, index) => ({ ...clone(native.candidates[0]),
      candidate_ref: String(index + 80).padStart(48, '0'), representative_objectives: index === 0 ? ['min_overdue', 'min_tardiness'] : ['min_changeover'] }));
    const cards = expand(h(ugComparison.CandidateTable, { data: shown, selectedRef: shown.candidates[0].candidate_ref, referenceRef: nativeCandidate, onSelect: () => {} }));
    assert.equal(cards.props['data-strategy-slots'], count); assert.equal(nodes(cards).filter(node => node.props['data-decision-candidate']).length, count);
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
  for (const container of [display, fullDisplay]) {
    container.candidates.push(...[first, third].map((reference, index) => ({ ...clone(container.candidates[0]), candidate_ref: reference,
      label: ['拖期更轻代表方案', '切换更少代表方案'][index], selection_role: [], representative_objectives: [['min_tardiness'], ['min_changeover']][index] })));
    const hasOfficial = container.baseline && container.baseline.kind === 'admission_official' && container.baseline.state === 'available';
    container.reference_attributions = {
      admission_official: hasOfficial ? 'plan_difference' : null,
      ...Object.fromEntries(container.candidates.map(row => [row.candidate_ref, row.candidate_ref === container.scope.selected_candidate_ref ? null : 'plan_difference'])),
    };
  }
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
  assert.equal(nodes(paneTree).filter(node => node.props['data-process-budget']).length, 3, '共同排法计算次数只显示一次');
  for (const [key, label] of [['budget_decodes', '排法计算预算'], ['consumed_decodes', '已用排法计算']]) {
    const countRow = nodes(paneTree).find(node => node.props['data-process-budget'] === key);
    assert.equal(text(nodes(countRow).find(node => node.type === 'dt')), label);
    assert.equal(text(nodes(countRow).find(node => node.type === 'dd')).replace(/\s+/g, ''), String(processRaw.process_by_objective.min_changeover.budget[key]) + '次', '统计名称同步保留保存值');
  }
  assert(text(paneTree).includes('该方向当前不适用') && nodes(paneTree).filter(node => node.type === 'circle' && node.props['data-progress-seq'] !== undefined).length > 0, '快速计算的辅方向仍有共同初始评价点');
  {
    // 过程图按运行、方向与来源候选挂身份：换其中任何一项都重置手选并重新定位锚点；同一身份下翻页、排序与刷新保留手选。
    const chartElement = nodes(processState.render(() => paneMod('RunDecisionProcess.jsx').Pane(paneProps))).find(node => node.props.anchorSeq !== undefined);
    processState.flush();
    assert.equal(chartElement.props.key, nativeRun + ':min_changeover:' + nativeCandidate);
  }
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
      const pageNumber = q.page || 1, size = q.size || 20, total = 45, lastImprovementSeq = total - 1;
      const firstCandidate = base.candidates[0];
      // 两张候选与 45 点进展自洽：在任最优在第 44 次改善时首次发现、赢下超期与拖期两个方向；另一张在第 1 次起始排法时
      // 首次发现、赢下切换方向。
      base.candidates = [
        { ...firstCandidate, representative_objectives: ['min_overdue', 'min_tardiness'], first_found_seq: lastImprovementSeq,
          origin: { ...firstCandidate.origin, phase: 'repair', search_objective: 'min_overdue' } },
        { ...firstCandidate, candidate_ref: first, label: '切换更少方案', representative_objectives: ['min_changeover'], first_found_seq: 1,
          origin: { ...firstCandidate.origin, phase: 'construct', search_objective: 'min_changeover' } },
      ];
      const anchorRef = q.process_candidate_ref || nativeCandidate;
      base.candidate = base.candidates.find(row => row.candidate_ref === anchorRef);
      // 本方向保存的 45 个进展点（每次排法计算一个序号）：第 1 次是首个有效且排齐的起始排法，第 2～44 次逐次评分改善
      // （主目标超期批次不变，已排跨度递减），第 45 次是最终记录、评分即在任最优。页面记录是同一份保存点按页切片
      // （run/decision_process.process_details）；主目标值全相同，按主目标值排序也保持排法计算顺序。
      const [startPoint] = base.progress.points, makespanIndex = base.selected_objective.score_fields.findIndex(field => field.key === 'makespan_hours');
      const scoreAt = seq => startPoint.score.map((value, index) => index === makespanIndex ? value + (lastImprovementSeq - Math.min(seq, lastImprovementSeq)) * 0.25 : value);
      const allPoints = Array.from({ length: total }, (_, idx) => {
        const seq = idx + 1;
        return { ...startPoint, seq, phase: seq === 1 ? 'construct' : 'repair', score: scoreAt(seq),
          flags: seq === 1 ? ['first_valid', 'first_complete'] : seq === total ? ['final'] : ['strict_improvement'] };
      });
      base.progress.points = allPoints;
      base.progress.event_total_count = total;
      base.stages = [{ phase: 'construct', first_seq: 1, last_seq: 1, decodes: 1, improvements: 0 }, { phase: 'repair', first_seq: 2, last_seq: total, decodes: total - 1, improvements: lastImprovementSeq - 1 }];
      base.summary = { ...base.summary, first_improvement_seq: 2, last_improvement_seq: lastImprovementSeq };
      base.stop_reason = 'budget_exhausted';
      base.budget.budget_decodes = Math.max(base.budget.budget_decodes, total);
      base.budget.consumed_decodes = Math.max(base.budget.consumed_decodes, total);
      Object.assign(base.budget.objectives[objectiveName], { allotted_decodes: total, consumed_decodes: total });
      base.items = allPoints.slice((pageNumber - 1) * size, pageNumber * size);
      base.filters = { section: 'process', process_candidate_ref: anchorRef, objective: objectiveName, sort: q.sort || 'seq', order: q.order || 'asc' };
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
    const coverageShell = findCoverageShell(), originShell = findOriginShell();
    const nextBtn = walkDom(rootDom).find(node => node.props && node.props['aria-label'] === '优化过程记录下一页');
    const prevBtn = walkDom(rootDom).find(node => node.props && node.props['aria-label'] === '优化过程记录上一页');
    assert(recordsShell && toolsShell && objectiveSelect && pagerShell && catalogShell && stagesShell && sourceShell && coverageShell && originShell && nextBtn && prevBtn);
    assert.equal(recordsShell.open, false); assert.equal(catalogShell.open, false); assert.equal(stagesShell.open, false); assert.equal(sourceShell.open, false);
    assert.equal(coverageShell.open, false); assert.equal(originShell.open, false);
    recordsShell.open = true; catalogShell.open = true; stagesShell.open = true; sourceShell.open = true;
    coverageShell.open = true; originShell.open = true;
    assert.equal(walkDom(rootDom).some(node => node.props && node.props['data-process-point'] === 1), true);
    const coverageLine = walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-coverage');
    assert.equal(text(coverageLine.children[0]).replace(/\s+/g, ''), '当前方向保留45个点·原进展45个事件', '分页记录与保存点同源：保留点数与原进展事件数都是分页总数 45');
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
    assert.equal(recordsShell.open, true); assert.equal(catalogShell.open, true); assert.equal(stagesShell.open, true); assert.equal(sourceShell.open, true);
    assert.equal(coverageShell.open, true); assert.equal(originShell.open, true);
    // 同一记录类别翻页的读取进行中继续显示上一页（read.shown，面板标 aria-busy）；导出、翻页、换方向与定位来源只认当前读取结果，一律锁住。
    const processSection = () => walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process');
    const exportButton = () => walkDom(rootDom).find(node => node.type === 'button' && text(node).trim() === '导出优化过程');
    const anchorButtons = () => walkDom(catalogShell).filter(node => node.type === 'button');
    const readLocks = () => [exportButton(), objectiveSelect, nextBtn, prevBtn, ...anchorButtons()];
    assert(![stagesShell, sourceShell, coverageShell, originShell].some(node => text(node).includes('正在等待')), '翻页读取期间各外壳继续显示上一页内容');
    assert.equal(processSection().props['aria-busy'], true, '翻页读取期间面板标 aria-busy');
    assert.equal(walkDom(rootDom).some(node => node.props && node.props['data-process-point'] === 1), true, '翻页读取期间保留上一页记录行');
    assert(readLocks().length >= 6 && readLocks().every(node => node.disabled), '翻页读取期间导出、翻页、换方向与定位来源全部锁住');
    assert.notEqual(text(objectiveSelect).trim(), '正在读取保存的优化过程。', '读取期间方向选择保留上一结果的方向');
    assert(!text(objectiveSelect).includes('切换更少'), '优化方向不混用候选卡片简称');
    assert.equal(pagerShell.props.page, 1, '分页器随展示停在上一页'); assert.equal(pagerShell.props.pages, 3); assert.equal(pagerShell.props.disabled, true);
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
    assert.equal(recordsShell.open, true); assert.equal(catalogShell.open, true); assert.equal(stagesShell.open, true); assert.equal(sourceShell.open, true);
    assert.equal(coverageShell.open, true); assert.equal(originShell.open, true);
    assert.equal(walkDom(rootDom).some(node => node.props && node.props['data-process-point'] === 21), true);
    assert.equal(nextBtn.disabled, false);
    assert.strictEqual(doc.activeElement, nextBtn, '中间页加载完成后焦点自动恢复到下一页按钮');
    nextBtn.props.onClick();
    await settleAsync();
    assert.equal(pendingReads.length, 3);
    assert.strictEqual(doc.activeElement, doc.body);
    pendingReads[2].resolve(await makeProcessPage(pendingReads[2].q));
    await settleAsync();
    assert.equal(walkDom(rootDom).some(node => node.props && node.props['data-process-point'] === 41), true);
    assert.equal(nextBtn.disabled, true); assert.equal(prevBtn.disabled, false);
    assert.strictEqual(doc.activeElement, prevBtn, '末页下一页禁用时焦点自动回退到上一页按钮');
    prevBtn.props.onClick();
    await settleAsync();
    assert.equal(pendingReads.length, 4);
    pendingReads[3].resolve(await makeProcessPage(pendingReads[3].q));
    await settleAsync();
    assert.equal(walkDom(rootDom).some(node => node.props && node.props['data-process-point'] === 21), true);
    assert.strictEqual(doc.activeElement, prevBtn, '从末页退回第2页后焦点保持在上一页按钮');
    prevBtn.props.onClick();
    await settleAsync();
    assert.equal(pendingReads.length, 5);
    pendingReads[4].resolve(await makeProcessPage(pendingReads[4].q));
    await settleAsync();
    assert.equal(walkDom(rootDom).some(node => node.props && node.props['data-process-point'] === 1), true);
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
    assert.equal(rootDom.contains(oldAnchorBtn), true, '换来源定位的读取期间候选来源表格保留上一结果'); assert.equal(oldAnchorBtn.disabled, true, '读取未落定时定位来源锁住');
    assert.strictEqual(doc.activeElement, doc.body);
    pendingReads[7].resolve(await makeProcessPage(pendingReads[7].q));
    await settleAsync();
    const newAnchorRow = walkDom(rootDom).find(node => node.props && node.props['data-process-candidate'] === first);
    const newAnchorBtn = walkDom(newAnchorRow).find(node => node.type === 'button');
    assert.strictEqual(newAnchorBtn, oldAnchorBtn, '保留展示期间定位来源按钮不重挂');
    assert.equal(rootDom.contains(newAnchorBtn), true);
    assert.strictEqual(doc.activeElement, newAnchorBtn, '读回后按 data-process-candidate 把焦点还给定位来源按钮');
    // 方案对比父读取进行中（stale）：本面板停读并继续显示已读结果，换方向、排序、刷新与定位来源一律锁住；父读取落定后原样恢复、不重读。
    const processControl = label => walkDom(rootDom).find(node => node.props && node.props['aria-label'] === label);
    const groupButtons = node => walkDom(node).filter(child => child.type === 'button');
    const processLocks = () => [...['刷新优化过程', '优化方向', '优化过程排序', '优化过程顺序'].map(processControl),
      ...groupButtons(walkDom(rootDom).find(node => node.props && node.props.className === 'rd-process-catalog'))];
    assert(processLocks().length >= 6 && processLocks().every(node => !node.disabled), '本面板落定后换方向、排序、刷新与定位来源可用');
    asyncProps.stale = true; await settleAsync();
    assert.equal(pendingReads.length, 8, '父读取进行中本面板不发起新读取');
    assert(walkDom(rootDom).some(node => node.props && node.props['data-process-point'] !== undefined), '父读取进行中继续显示已读记录');
    assert(processLocks().every(node => node.disabled), '父读取进行中换方向、排序、刷新与定位来源锁住');
    asyncProps.stale = false; await settleAsync();
    assert.equal(pendingReads.length, 8, '父读取落定且本面板身份未变时不重读');
    assert(processLocks().every(node => !node.disabled), '父读取落定后依赖动作恢复');
    const sortSelect = walkDom(rootDom).find(node => node.props && node.props['aria-label'] === '优化过程排序');
    sortSelect.focus(); assert.strictEqual(doc.activeElement, sortSelect);
    sortSelect.props.onChange({ target: { value: 'primary_value' } });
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
    assert.equal(coverageShell.open, true); assert.equal(originShell.open, true);
    orderSelect.focus();
    orderSelect.props.onChange({ target: { value: 'asc' } });
    await settleAsync();
    assert.equal(pendingReads.length, 11);
    pendingReads[10].resolve(await makeProcessPage(pendingReads[10].q));
    await settleAsync();
    assert.strictEqual(doc.activeElement, orderSelect, '从暂停态重新触发筛选加载完成后焦点恢复到顺序下拉框');
    assert.strictEqual(findCoverageShell(), coverageShell);
    assert.strictEqual(findOriginShell(), originShell);
    assert.equal(coverageShell.open, true); assert.equal(originShell.open, true);
    // 方案对比父读取换了首屏票（同候选原地刷新）：本面板按新票重读一次；读取进行中继续显示上一次过程并标 aria-busy，
    // 导出、翻页、换方向与定位来源全部锁住；新票读回后恢复。
    asyncProps.result = { ...asyncProps.result, meta: { ...asyncProps.result.meta, snapshot_ref: 'p'.repeat(32) } }; await settleAsync();
    assert.equal(pendingReads.length, 12, '换首屏票按新票重读一次');
    assert(walkDom(rootDom).some(node => node.props && node.props['data-process-point'] !== undefined), '换首屏票的读取期间继续显示上一次过程记录');
    assert(![stagesShell, sourceShell, coverageShell, originShell].some(node => text(node).includes('正在等待')), '换首屏票的读取期间各外壳不闪空');
    assert.equal(processSection().props['aria-busy'], true, '换首屏票的读取期间面板标 aria-busy');
    assert(readLocks().every(node => node.disabled), '换首屏票的读取期间导出、翻页、换方向与定位来源全部锁住');
    pendingReads[11].resolve(await makeProcessPage(pendingReads[11].q)); await settleAsync();
    assert.equal(processSection().props['aria-busy'], undefined);
    assert(!exportButton().disabled && !objectiveSelect.disabled && !nextBtn.disabled && anchorButtons().every(node => !node.disabled), '新票读回后导出、翻页、换方向与定位来源恢复');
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
    last_improvement_seq: improved.summary.last_improvement_seq, sampled_event_total_count: sampled.progress.event_total_count } }));
}
async function adoptionContextContracts() {
  const state = hooks();
  const context = createSandbox({
    react: state.React,
    stubs: {
      'ResourceControls.jsx': { ...baseStubs['ResourceControls.jsx'], Field: 'field' },
      'WorkbenchHandlerMemory.js': { default: { useHint: () => null }, useHint: () => null },
    },
  });
  browser(context, network); loadTransport(context);
  const adoptMod = runFiles(context, ['RunAdoptionAPI.js', 'RunAdoptionControls.jsx', 'RunAdoptionAction.jsx']);
  const A = adoptMod('RunAdoptionAPI.js').default;
  assert.deepEqual(clone(A.input({ reason: '  ' + '原'.repeat(1000) + '  ', declared_operator: '  ' + '人'.repeat(100) + '  ' })),
    { reason: '原'.repeat(1000), declared_operator: '人'.repeat(100) });
  // 字数上限归后端（422 带字段路径）；前端只管经办人必填，原因选填、不填就不带这一项，由后端记下缺省说明。
  assert.deepEqual(clone(A.input({ reason: '原'.repeat(1001), declared_operator: '人' })), { reason: '原'.repeat(1001), declared_operator: '人' });
  assert.deepEqual(clone(A.input({ reason: '  ', declared_operator: '人' })), { declared_operator: '人' });
  assert.throws(() => A.input({ reason: '原因', declared_operator: '  ' }),
    error => error.message === '请填写经办人。' && error.fields.length === 1 && error.fields[0].path === 'declared_operator');
  const { Dialog } = adoptMod('RunAdoptionControls.jsx');
  const dialogBase = { value: { candidate_ref: first, run_ref: runRef, baseline: { plan_ref: recommended, version: 1 }, task_count: 1 }, result: null,
    draft: { reason: '', declared_operator: '王班长' }, busy: false, unconfirmed: false, canStart: true, onChange() {}, onClose() {}, onPreview() {}, onConfirm() {}, onReplay() {}, onNavigate() {} };
  const previewBlocked = text(state.render(() => expand(h(Dialog, { ...dialogBase, error: null,
    preview: { validation: { can_adopt: false, issues: [{ batch_id: 'B1', operation_code: 'OP-10', message: '预计完工已过' }] } } }))));
  assert(previewBlocked.includes('批次 B1 · OP-10') && previewBlocked.includes('预计完工已过'), 'A13: 采用预检明细展示批次与工序编号');
  const adoptBlocked = text(state.render(() => expand(h(Dialog, { ...dialogBase, preview: null,
    error: { message: '无法采用', conflicts: [{ batch_id: 'B2', operation_code: 'OP-20', message: '暂停余量未知' }] } }))));
  assert(adoptBlocked.includes('批次 B2 · OP-20') && adoptBlocked.includes('暂停余量未知'), 'A13: 409 冲突明细展示批次与工序编号');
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
  const Session = dashMod('shared/session/query.js');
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
    transition_rules: { reopen: null, transitions: { new: { backward: false, required_fields: [] }, following: { backward: false, required_fields: ['owner', 'deadline', 'action'] } } },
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
    basis: HandlingBasis.useWriteBasis(handlingCmd.ledger, handlingRead), scope: { category: 'delivery', snapshot_ref: 'x'.repeat(32) }, command: handlingCmd, onClose() {}, settlement: { phase: 'idle', loading: false, done: false, error: null, retry() {} },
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
      'WorkbenchPageContext.jsx': { useSnapshot() {} }, 'WorkbenchCaption.jsx': { useCaption() {} } } });
  browser(ctx, network);
  ctx.CustomEvent = class { constructor(type, options) { this.type = type; this.detail = options.detail; } };
  const reactPath = path.join(root, 'static/workbench/vendor/react-18.3.1.production.min.js');
  vm.runInContext(fs.readFileSync(reactPath, 'utf8'), ctx, { filename: reactPath });
  const tree = createTreeHost(ctx.React, { refNode: () => ({ ownerDocument: page, parentElement: { contains: () => false }, querySelector: () => null, querySelectorAll: () => [], focus() {}, matches: () => false, contains: () => false }) });
  ctx.React = { ...ctx.React, ...tree.hooks };
  const mod = runFiles(ctx, ['SchedulingWorkspace.jsx', 'RunDecisionComparison.jsx', 'RunAdoptionAPI.js']);
  // 网络：方案对比摘要每次读取都挂起，由测试按次应答；明细、实时批次、采用预检与采用照实记录。
  const net = { summaries: [], details: [], liveBatchQueries: [], previews: [], adopts: [], hold: new Set(), held: [],
    decorateDetails: null, liveBatches: () => envelope({ items: [] }), export: () => assert.fail('本场景不导出'), adopt: () => assert.fail('本场景不提交采用'),
    adoptions: () => envelope({ total: 0, items: [] }), adoptionReads: [] };
  routes['GET /api/workbench/v1/scheduling/runs/*/decision/summary'] = call => new Promise(resolve => net.summaries.push({ query: call.query, resolve }));
  // 明细读取按后端契约答整数 page/size；带票翻页回同一张票，否则每次签发新票（ticket），供核对续票只取自当前结果。
  // net.hold 里的分区挂起应答，由测试按次放行（net.held），用来停在「父级结果已到、明细自己的读取还在途」的窗口。
  // 选中批次的工序链答空页：本场景只看明细自己的导出、定位、分页与读取身份，工序行的渲染另有 paneContracts 覆盖。
  for (const section of ['batches', 'operations', 'completion-batches']) routes['GET /api/workbench/v1/scheduling/runs/*/decision/' + section] = call => {
    const query = { ...call.query, page: Number(call.query.page), size: Number(call.query.size) };
    const value = section === 'completion-batches' ? completionFixture(query, 'ordinary') : detailsFixture(section, query), ticket = query.snapshot_ref || ('leaf-' + net.details.length).padEnd(32, '0');
    value.meta.snapshot_ref = ticket; net.details.push({ section, query, ticket });
    if (section === 'operations') { value.data.items = []; value.data.page.total = 0; value.data.page.pages = 1; }
    if (net.decorateDetails) net.decorateDetails(section, value, query);
    return net.hold.has(section) ? new Promise(resolve => net.held.push(() => resolve(value))) : value;
  };
  routes['GET /api/workbench/v1/scheduling/runs/*/decision/export'] = call => net.export(call);
  routes['POST /api/workbench/v1/entities/batch/pin-actions'] = call => {
    net.liveBatchQueries.push(clone(call.body));
    const reply = () => net.liveBatches(call);
    return net.hold.has('liveBatches') ? new Promise(resolve => net.held.push(() => resolve(reply()))) : reply();
  };
  routes['POST /api/workbench/v1/scheduling/candidates/*/adopt-preview'] = call => {
    const candidateRef = call.path.split('/').at(-2); net.previews.push(candidateRef);
    return { ok: true, schema_version: 1, warnings: [], meta: { request_ref: '1'.repeat(32), source: 'production', time_basis: 'factory_local', snapshot_ref: null, as_of: '2026-10-20T09:00:00' },
      data: { candidate_ref: candidateRef, run_ref: runRef, baseline: { plan_ref: planRef, version: 7 }, task_count: 3,
        validation: { status: 'valid', can_adopt: true, issues: [] }, write_context: { write_token: 'w'.repeat(32), expires_at: '2026-10-20T10:00:00', capabilities: { 'scheduling.candidate.adopt': true }, blocked_reasons: [] } } };
  };
  routes['POST /api/workbench/v1/scheduling/candidates/*/adopt'] = call => { net.adopts.push(call.path.split('/').at(-2)); return net.adopt(call); };
  // 此方案的采用记录：net.hold 里有 adoptions 时挂起，由测试按次放行。
  routes['GET /api/workbench/v1/scheduling/candidates/*/adoptions'] = call => {
    net.adoptionReads.push(call.path.split('/').at(-2));
    return net.hold.has('adoptions') ? new Promise(resolve => net.held.push(() => resolve(net.adoptions(call)))) : net.adoptions(call);
  };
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
    return { mounted, all, walk, labelOf, buttons, button: label => buttons(label)[0], adoptionRoot,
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
  assert(page.text(page.all().find(node => node.props && node.props.className === 'rd-selected-name')).includes(label(first)), 'P8: 挂起期间顶部查看控件即时跟随最新意图，不闪空');
  assert.equal(button('看甘特').props.disabled, true, '挂起期间不能用旧候选看甘特');
  assert.equal(button('试调').props.disabled, true, '挂起期间不能用旧候选新增试调');
  assert.equal(adoptionButton().props.disabled, true, '挂起期间没有当前候选，不能发起新的采用预检');
  assert.equal(adoptionButton().props['aria-label'], '采用前核对', '挂起期间采用入口不再挂旧候选的名字');
  click(adoptionButton()); await mounted.settle();
  assert.deepEqual(net.previews, [], '即使点到采用入口也不会对旧候选发起预检');
  for (const name of locateLabels) assert(buttons(name).length && buttons(name).every(node => node.props.disabled), '挂起期间明细里的' + name + '不可点，不会跳到旧候选的甘特');
  for (const name of detailExports) assert(buttons(name).length && buttons(name).every(node => node.props.disabled), '挂起期间明细不能' + name + '旧候选');
  assert.equal(net.details.length, detailReads, '挂起期间明细不按旧候选发起新读取');
  const pendingRec = page.all().find(node => node.props && node.props['aria-label'] === '推荐方案与推荐理由');
  assert(page.walk(pendingRec).some(node => node.type === 'details' && node.props.className === 'rd-recommend-evidence'), 'A4: 挂起期间保留推荐详情容器不卸载');
  assert(!page.walk(pendingRec).some(node => node.props && node.props.className === 'rd-tradeoffs'), 'A4: 挂起期间推荐详情内隐藏旧 tradeoffs');
  assert(!page.walk(pendingRec).some(node => node.props && typeof node.props.className === 'string' && node.props.className.includes('rd-recommend-differences')), 'A4: 挂起期间推荐详情内隐藏旧差值表');
  assert(page.supports().every(node => node.props.disabled), '挂起期间保留的推荐依据链接不可点，不会按旧候选跳转');
  assert.equal(links.length, linkCount);

  // b 的结果一到，动作立即对应 b。
  answer(1); await mounted.settle();
  assert(net.details.slice(detailReads).length > 0 && net.details.slice(detailReads).every(row => row.query.selected_candidate_ref === first), '新结果到达后明细按当前候选重新读取');
  for (const name of detailExports) assert(buttons(name).every(node => !node.props.disabled), name + '恢复可用');
  click(buttons('查看当前甘特')[0]);
  assert.equal(links.at(-1).view, 'gantt'); assert.equal(links.at(-1).context.candidate_ref, first, '明细定位落到当前候选的甘特');
  const settledRec = page.all().find(node => node.props && node.props['aria-label'] === '推荐方案与推荐理由');
  assert(page.walk(settledRec).some(node => node.props && node.props.className === 'rd-tradeoffs'), 'A4: 新结果到达后推荐 tradeoffs 同批恢复');
  assert(page.walk(settledRec).some(node => node.props && typeof node.props.className === 'string' && node.props.className.includes('rd-recommend-differences')), 'A4: 新结果到达后推荐差值表同批恢复');
  assert(page.supports().length > 0 && page.supports().every(node => !node.props.disabled), '新结果到达后推荐依据链接恢复可点');
  click(page.supports()[0]); assert.equal(links.length, linkCount + 2, '推荐依据链接对当前结果照常跳转');
  click(button('看甘特'));
  assert.equal(links.at(-1).view, 'gantt'); assert.equal(links.at(-1).context.candidate_ref, first); assert.equal(links.at(-1).context.return_to.context.candidate_ref, first);
  click(button('试调'));
  assert.equal(links.at(-1).view, 'trial'); assert.deepEqual(clone(links.at(-1).context.base), { candidate_ref: first }, '试调以当前候选为原来源');
  assert.deepEqual(clone(links.at(-1).context.scope), { range_start, range_end }, '方案对比页只带读取时间窗，不写空搜索词');
  assert.equal(adoptionButton().props['aria-label'], '采用前核对 ' + label(first));
  click(adoptionButton()); await mounted.settle();
  assert.deepEqual(net.previews, [first], '新的采用预检只对当前候选发起');
  assert.equal(dialog().props.preview.candidate_ref, first);
  dialog().props.onClose(); await mounted.settle();
  mounted.unmount();
  console.log(JSON.stringify({ decision_action_identity: { pending_window_actions: 0, previews: net.previews.length } }));
}
// 采用记录「打开原计划」与各明细的依赖动作只认落定的方案对比：在「工序安排」页签刷新方案对比期间（stale）锁住，
// 落定后打开原计划的返回链接带页内切到的当前页签（入口上下文没有 comparison_tab）。
async function adoptionReturnContracts() {
  const { net, answer, open, links } = comparisonHarness();
  const plan = { plan_ref: planRef, label: '正式计划 v7', version: 7 };
  net.adoptions = () => envelope({ total: 1, items: [{ receipt_ref: 'e'.repeat(32), official_plan: plan, row_count: 3, committed_at_utc: '2026-10-20T01:00:00Z',
    adoption: { adopted_at: '2026-10-20T09:00:00', declared_operator: '张三', application_operator: '李四', reason: '交期更稳' } }] });
  const page = open(actionContext), { mounted, all, click } = page;
  const byLabel = label => all().find(node => node.props && node.props['aria-label'] === label);
  await mounted.settle(); answer(0); await mounted.settle();
  assert(!byLabel('刷新影响明细').props.disabled, '方案对比落定后交期明细的刷新可用');
  click(all().find(node => node.props && node.props.id === 'rd-tab-completion')); await mounted.settle();
  all().find(node => node.type === 'details' && node.props.className === 'rd-official').props.onToggle({ currentTarget: { open: true } }); await mounted.settle();
  const openPlan = () => byLabel('打开原采用计划 v7');
  assert.equal(net.adoptionReads.length, 1); assert(!openPlan().props.disabled, '采用记录落定后打开原计划可用');
  for (const label of ['批次工序安排筛选', '工序安排批次顺序', '刷新批次工序安排']) assert(!byLabel(label).props.disabled, label + '在方案对比落定后可用');
  click(byLabel('刷新方案对比')); await mounted.settle();
  assert.equal(net.summaries.length, 2, '刷新方案对比重读摘要，读取挂起');
  assert(openPlan(), '父读取进行中采用记录继续显示上一次结果');
  assert.equal(openPlan().props.disabled, true, '父读取进行中返回上下文还没带上当前页签，打开原计划锁住');
  for (const label of ['批次工序安排筛选', '工序安排批次顺序', '刷新批次工序安排']) assert.equal(byLabel(label).props.disabled, true, label + '在父读取进行中锁住，不按旧范围改读或清空');
  click(all().find(node => node.props && node.props.id === 'rd-tab-delivery')); await mounted.settle();
  assert.equal(byLabel('刷新影响明细').props.disabled, true, '父读取进行中交期明细的刷新锁住');
  click(all().find(node => node.props && node.props.id === 'rd-tab-completion')); await mounted.settle();
  answer(1); await mounted.settle();
  assert.equal(net.adoptionReads.length, 2, '新首屏快照到了才按新票重读采用记录');
  assert(!openPlan().props.disabled, '方案对比与采用记录都落定后打开原计划恢复');
  click(openPlan());
  assert.equal(links.at(-1).view, 'analysis'); assert.equal(links.at(-1).context.plan_ref, planRef);
  assert.equal(links.at(-1).context.return_to.context.comparison_tab, 'completion', '打开原计划的返回链接带页内切到的工序安排页签');
  mounted.unmount();
}
// R2-A5：方案差异页签与外层数据来源在过渡期（stale=true）绝不混显旧对照（覆盖自比→异方案、异方案→自比、异方案 A→B 三方向）。
async function differenceTransitionContracts() {
  const { net, answer, open } = comparisonHarness();
  const page = open({ run_ref: runRef, candidate_ref: third, comparison_mode: 'candidates', reference_candidate_ref: third, range_start, range_end, comparison_tab: 'differences' });
  const { mounted, all, walk } = page;
  const refSelect = () => all().find(node => node.type === 'select' && node.props && node.props['aria-label'] === '候选比较基准');
  const outerSource = () => all().find(node => node.type === 'details' && node.props && node.props.className === 'rd-official rd-data-source');
  const diffLoading = () => all().find(node => node.props && node.props['data-difference-loading'] !== undefined);
  const diffSummary = () => all().find(node => node.props && node.props.className === 'rd-difference-summary');
  const diffWorkspace = () => all().find(node => node.props && node.props.className === 'rd-impact rd-batch-workspace');
  const innerSource = () => all().find(node => node.type === 'details' && node.props && node.props.className === 'rd-delivery-source');
  const diffPanel = () => all().find(node => node.props && node.props['data-decision-panel'] === 'differences');
  const sourceText = () => page.text(outerSource());
  const assertCleanPending = (step, oldRef) => {
    assert(diffLoading() && page.text(diffLoading()).includes('正在读取对照'), step + '：过渡期显示统一读取对照提示');
    assert.equal(diffSummary(), undefined, step + '：过渡期撤下旧 DifferenceSummary');
    assert.equal(diffWorkspace(), undefined, step + '：过渡期撤下旧差异明细面板（含旧表、旧工序链与旧自比提示）');
    assert.equal(innerSource(), undefined, step + '：过渡期撤下旧内层数据来源');
    assert(!page.text(diffPanel()).includes('正在查看同一个方案'), step + '：过渡期不混显旧的“正在查看同一个方案”');
    assert.equal(outerSource().props.open, true, step + '：过渡期保留外层数据来源折叠展开状态');
    const st = sourceText();
    assert(st.includes(runRef) && st.includes('排产时选中的批次和工序') && st.includes('正在读取对照'), step + '：外层数据来源保留排产记录编号、固定说明与过渡提示');
    assert(!st.includes('资源和切换比较范围') && !st.includes('本次刷新时间'), step + '：外层数据来源过渡期隐藏旧时间窗与旧刷新时间');
    assert(!st.includes(oldRef), step + '：外层数据来源绝不把旧基准编号标成当前基准');
  };

  // 初始就绪：自比（third vs third），展开外层数据来源
  await mounted.settle(); answer(0); await mounted.settle();
  outerSource().props.onToggle({ currentTarget: { open: true } }); await mounted.settle();
  assert(page.text(diffPanel()).includes('正在查看同一个方案'), '自比就绪时显示同一方案提示');
  assert.equal(diffSummary(), undefined, '自比就绪时不显示三项差异摘要');
  assert(sourceText().includes(third) && sourceText().includes('资源和切换比较范围') && sourceText().includes('本次刷新时间'), '自比就绪时外层数据来源展示当前编号、时间窗与刷新时间');

  // 方向 1：自比（third vs third）→ 异方案（third vs first）
  refSelect().props.onChange({ target: { value: first } }); await mounted.settle();
  assert.equal(refSelect().props.value, first, '自比→异方案：顶部选框即时反映新对照意图');
  assert(!all().some(node => node.props && node.props['data-reference-same'] !== undefined), '自比→异方案：顶部立即撤下同一方案标记');
  assertCleanPending('自比→异方案', third);
  answer(1); await mounted.settle();
  assert.equal(diffLoading(), undefined, '自比→异方案到位后撤下过渡提示');
  assert(diffSummary() && diffWorkspace(), '自比→异方案到位后恢复新差异摘要与明细表');
  assert(sourceText().includes(first) && sourceText().includes(third) && sourceText().includes('资源和切换比较范围'), '自比→异方案到位后外层数据来源恢复新基准编号与时间窗');

  // 方向 2：异方案（third vs first）→ 自比（third vs third）
  refSelect().props.onChange({ target: { value: third } }); await mounted.settle();
  assert.equal(refSelect().props.value, third, '异方案→自比：顶部选框即时反映自比意图');
  assert(all().some(node => node.props && node.props['data-reference-same'] !== undefined), '异方案→自比：顶部即时显示当前对照为同一方案');
  assertCleanPending('异方案→自比', first);
  answer(2); await mounted.settle();
  assert.equal(diffLoading(), undefined, '异方案→自比到位后撤下过渡提示');
  assert.equal(diffSummary(), undefined, '异方案→自比到位后不显示三项差异摘要');
  assert(page.text(diffPanel()).includes('正在查看同一个方案'), '异方案→自比到位后恢复同一方案提示');
  assert(sourceText().includes(third) && !sourceText().includes(first), '异方案→自比到位后外层数据来源更新为自比基准且无旧基准残留');

  // 先切回异方案 A（third vs first），再测方向 3：异方案 A（first）→ 异方案 B（recommended）
  refSelect().props.onChange({ target: { value: first } }); await mounted.settle();
  answer(3); await mounted.settle();
  assert(diffSummary() && diffWorkspace() && sourceText().includes(first), '异方案 A 就绪');
  refSelect().props.onChange({ target: { value: recommended } }); await mounted.settle();
  assert.equal(refSelect().props.value, recommended, '异方案 A→B：顶部选框即时反映新基准 B');
  assertCleanPending('异方案 A→B', first);
  answer(4); await mounted.settle();
  assert.equal(diffLoading(), undefined, '异方案 A→B 到位后撤下过渡提示');
  assert(diffSummary() && diffWorkspace(), '异方案 A→B 到位后恢复新差异摘要与明细表');
  assert(sourceText().includes(recommended) && !sourceText().includes(first), '异方案 A→B 到位后外层数据来源仅显示新基准 B');
  assert(walk(diffPanel()).some(node => node.props && node.props.className === 'rd-impact rd-batch-workspace'), '异方案 A→B 新差异面板正常挂载');
  mounted.unmount();
}
// 同主体刷新方案对比的平滑交接：新首屏到达前，已挂载的明细继续拿刷新前接纳的条件与上一次首屏，读取身份不变、不闪空、不按旧票新读；
// 新首屏落定那一帧一次交接新首屏与去票回第 1 页的条件，各明细只读一次；方案差异的摘要与面板、交期五档汇总条同期保留并标忙，换比较主体时照旧立即撤下。
async function sameSubjectRefreshContracts() {
  {
    // 父层交接（资源页签，明细换成桩，只证父层的条件交接，真实资源面板的逐日关窗链另有资源契约覆盖）：页面记忆里的资源条件不带快照票，
    // 逐日明细打开的资源在本次比较的资源集合里；翻页、逐日翻页照资源面板的正常翻页续用读回的票。逐帧核对明细拿到的首屏与条件；
    // 交接期间明细改了自己的条件（关闭逐日明细），屏上立即按改后条件显示，请求侧照刷新规则去票回第 1 页；同一主体切资源口径同样交接。
    const state = hooks(), held = [], decisionReads = { ...API }, dayRef = '5'.repeat(48);
    const ctx = createSandbox({ react: state.React, stubs: { 'RunDecisionAPI.js': decisionReads, 'RunDecisionResources.jsx': { Pane: 'resource-pane' } } });
    const ws = runFiles(ctx, ['shared/session/query.js', 'RunDecisionComparison.jsx']);
    decisionReads.resourceWorkspace = (run, q, leaf) => new Promise(resolve => {
      const value = clone(summaryPayload); value.data.scope = { ...comparisonScope(q), resource_refs: { machine: [], operator: [dayRef] }, batch_count: 1, operation_count: 1 };
      value.data.baseline.candidate_ref = value.data.scope.reference.candidate_ref; value.meta.snapshot_ref = String(held.length).padStart(32, '0');
      held.push({ leaf: clone(leaf), resolve: () => resolve(resourceWorkspaceFixture(bindRecommendationScope(value), leaf)) });
    });
    const saved = { resource_kind: 'operator', page: 2, heatmap_page: 2, day_resource_ref: dayRef, day_page: 2 };
    const props = { ...workspaceDefaults, initialContext: { ...original, comparison_tab: 'resources', detail_queries: { resources: saved } } }, frames = [];
    const render = async () => { for (let i = 0; i < 3; i++) { const tree = state.render(() => expand(ws('RunDecisionComparison.jsx').Workspace(props))); frames.push({ tree, pane: nodes(tree).find(row => row.type === 'resource-pane') }); state.flush(); await turns(); } };
    const pane = () => frames.at(-1).pane;
    await render(); held[0].resolve(); await render();
    const first = pane().props.result;
    assert.deepEqual(clone(pane().props.query), saved, '页面记忆里的资源条件原样交给资源明细');
    // 用户翻到第 3 页、逐日明细也翻到第 3 页：资源明细续用自己读回的票（资源面板 change(..., 'page') 与 dayQuery(..., true) 的写法）。
    const paged = { ...saved, page: 3, snapshot_ref: 'r'.repeat(32), day_page: 3, day_snapshot_ref: 's'.repeat(32) };
    pane().props.onQuery({ ...saved, page: 3, snapshot_ref: 'r'.repeat(32) }); await render();
    pane().props.onQuery(paged); await render();
    assert.equal(held.length, 1, '明细翻页不重读首屏');
    nodes(frames.at(-1).tree).find(row => row.props['aria-label'] === '刷新方案对比').props.onClick(); await render();
    assert.equal(held.length, 2); assert.equal(held[1].leaf.page, 1);
    assert.deepEqual([held[1].leaf.snapshot_ref, held[1].leaf.day_snapshot_ref], [undefined, undefined], '刷新的父请求带去票回第 1 页的新条件');
    assert.strictEqual(pane().props.result, first, '新首屏到达前资源明细继续拿上一次首屏');
    assert.deepEqual(clone(pane().props.query), paged, '新首屏到达前资源明细继续拿刷新前翻到的条件与票，读取身份不变');
    assert.equal(pane().props.stale, true, '交接期间明细仍按过渡展示锁住动作');
    // 关闭逐日明细：照资源面板 closeDays 去掉逐日资源与逐日票。
    const closed = clone(paged); delete closed.day_resource_ref; delete closed.day_snapshot_ref;
    pane().props.onQuery(closed); await render();
    assert.deepEqual(clone(pane().props.query), closed, '交接期间明细改的条件立即按改后条件显示');
    const handoffStart = frames.length; held[1].resolve(); await render();
    const landed = frames.slice(handoffStart).filter(frame => frame.pane.props.result !== first), expected = { ...closed, page: 1, heatmap_page: 1, day_page: 1 };
    delete expected.snapshot_ref;
    assert(landed.length > 0 && landed.every(frame => frame.pane.props.stale === false), '新首屏落定后明细退出过渡展示');
    for (const frame of landed) assert.deepEqual(clone(frame.pane.props.query), expected, '新首屏落定的那一帧起明细同时拿到去票回第 1 页的条件，不出现新首屏配旧条件的一帧');
    assert.equal(held.length, 2, '交接不另发父读取');
    // 同一主体切资源口径（统计对象）：明细先翻到第 2 页，再切口径重读首屏；新首屏到达前资源明细继续拿上一次首屏与翻到的条件，读取身份不变、不闪空；
    // 落定后换成新首屏与去票回第 1 页的条件。
    const landedResult = pane().props.result, repaged = { ...clone(pane().props.query), page: 2, snapshot_ref: 'q'.repeat(32) };
    pane().props.onQuery(repaged); await render();
    pane().props.onView('full_candidate'); await render();
    assert.equal(held.length, 3, '切资源口径重读首屏');
    assert.strictEqual(pane().props.result, landedResult, '切资源口径的新首屏到达前资源明细继续拿上一次首屏');
    assert.deepEqual(clone(pane().props.query), repaged, '切资源口径的新首屏到达前资源明细继续拿翻到的条件与票');
    assert.equal(pane().props.stale, true, '切资源口径交接期间明细锁住动作');
    held[2].resolve(); await render();
    const viewed = { ...repaged, page: 1 }; delete viewed.snapshot_ref;
    assert.deepEqual([pane().props.result !== landedResult, pane().props.stale, clone(pane().props.query)], [true, false, viewed], '切资源口径的新首屏落定后明细换成新首屏与去票回第 1 页的条件');
    state.unmount();
  }
  const { net, answer, open } = comparisonHarness();
  const page = open(actionContext), { mounted, all, click, card } = page;
  const byLabel = label => all().find(node => node.props && node.props['aria-label'] === label);
  const reads = section => net.details.filter(row => row.section === section);
  const release = async () => { for (const resolve of net.held.splice(0)) resolve(); await mounted.settle(); };
  const rows = () => all().filter(node => node.props && node.props['data-decision-batch'] !== undefined);
  const strip = label => all().find(node => node.props && node.props.className === 'wb-impact-summary' && node.props['aria-label'] === label);
  const counted = label => page.text(strip(label)).includes(' 批');
  await mounted.settle(); answer(0); await mounted.settle();
  // 交期与未排翻到第 2 页（续用明细自己的票）后刷新方案对比。
  click(byLabel('当前交期与未排下一页')); await mounted.settle();
  assert.equal(reads('batches').at(-1).query.page, 2); assert(reads('batches').at(-1).query.snapshot_ref, '翻页续用明细自己的票');
  const pagedRows = rows().length, batchReads = reads('batches').length, chainReads = reads('operations').length;
  assert(pagedRows > 0 && counted('交期与未排影响档位统计'));
  click(byLabel('刷新方案对比')); await mounted.settle();
  assert.equal(net.summaries.length, 2, '刷新方案对比重读摘要，读取挂起');
  assert.equal(rows().length, pagedRows, '同主体刷新期间交期明细继续显示刷新前的第 2 页，不闪空');
  assert(counted('交期与未排影响档位统计'), '同主体刷新期间五档汇总条保留上一次计数');
  assert.equal(byLabel('当前交期与未排下一页').props.disabled, true, '同主体刷新期间翻页锁住');
  assert.equal(byLabel('刷新选中批次工序链').props.disabled, true, '同主体刷新期间工序链刷新锁住，不按旧首屏票重读');
  assert.equal(reads('batches').length, batchReads); assert.equal(reads('operations').length, chainReads, '父读取进行中明细与工序链都不按旧首屏票新读');
  // 新首屏落定：同一帧交接新票与回第 1 页的条件，明细只读一次；读回前继续显示上一次结果。
  net.hold.add('batches'); answer(1); await mounted.settle();
  assert.equal(reads('batches').length, batchReads + 1, '新首屏落定后交期明细只读一次，没有按旧条件的二次读取');
  assert.equal(reads('batches').at(-1).query.page, 1, '交接后的明细读取回第 1 页'); assert.equal(reads('batches').at(-1).query.snapshot_ref, undefined, '交接后的明细读取不带旧票');
  assert.equal(reads('operations').length, chainReads + 1, '工序链按新首屏只读一次');
  assert.equal(rows().length, pagedRows, '新明细读回前继续显示上一次结果');
  await release(); net.hold.delete('batches'); await mounted.settle();
  assert.equal(reads('batches').length, batchReads + 1, '读回后不再补读');
  assert.equal(byLabel('当前交期与未排下一页').props.disabled, false, '读回后翻页恢复');
  // 方案差异：同主体刷新期间差异摘要与面板保留并标忙，依赖当前结果的筛选锁住；读回后恢复。
  click(all().find(node => node.props && node.props.id === 'rd-tab-differences')); await mounted.settle();
  const summary = () => all().find(node => node.props && node.props.className === 'rd-difference-summary');
  const workspace = () => all().find(node => node.props && node.props.className === 'rd-impact rd-batch-workspace' && node.props['aria-label'] === '方案差异与选中批次详情');
  const loadingHint = () => all().find(node => node.props && node.props['data-difference-loading'] !== undefined);
  assert(summary() && workspace() && summary().props['aria-busy'] === undefined, '方案差异落定时显示差异摘要与面板');
  const diffRows = rows().length, diffReads = reads('batches').length;
  click(byLabel('刷新方案对比')); await mounted.settle();
  assert.equal(net.summaries.length, 3);
  assert(summary() && summary().props['aria-busy'] === true, '同主体刷新期间保留差异摘要并标忙');
  assert(workspace() && rows().length === diffRows, '同主体刷新期间保留方案差异面板与已读批次');
  assert.equal(loadingHint(), undefined, '同主体刷新不撤成读取对照提示');
  assert(counted('方案差异影响档位统计'), '同主体刷新期间方案差异五档计数保留');
  assert.equal(byLabel('影响明细变化类型').props.disabled, true, '同主体刷新期间差异筛选锁住');
  answer(2); await mounted.settle();
  assert.equal(reads('batches').length, diffReads + 1, '方案差异按新首屏只读一次');
  assert(summary() && summary().props['aria-busy'] === undefined && workspace(), '新首屏落定后差异摘要取消标忙');
  // 换对照（比较主体变了）：照旧立即撤下差异摘要与面板。
  all().find(node => node.type === 'select' && node.props && node.props['aria-label'] === '候选比较基准').props.onChange({ target: { value: first } }); await mounted.settle();
  assert.equal(summary(), undefined); assert.equal(workspace(), undefined, '换对照的读取进行中立即撤下上一个主体的差异摘要与面板');
  assert(loadingHint(), '换对照的读取进行中显示读取对照提示');
  answer(3); await mounted.settle();
  assert(summary() && workspace(), '新对照落定后恢复差异摘要与面板');
  // 换候选：交期五档汇总条照旧撤下，不把上一个候选的计数挂在新选择名下。
  click(all().find(node => node.props && node.props.id === 'rd-tab-delivery')); await mounted.settle();
  assert(counted('交期与未排影响档位统计'));
  click(card(recommended)); await mounted.settle();
  assert(!counted('交期与未排影响档位统计'), '换候选的读取进行中撤下上一个候选的五档计数');
  answer(4); await mounted.settle();
  mounted.unmount();
}
// d 的采用被拒时错误留在当前弹窗内；关闭并切换到 b 后错误与旧预检自动清零，只对 b 发起新预检。
async function rejectedIdentityContracts() {
  const { net, answer, open, label } = comparisonHarness();
  const page = open(actionContext), { mounted, card, adoptionButton, dialog, click } = page;
  net.adopt = () => json(failure('entity_not_found', '所选候选方案已不存在。'), 404);
  await mounted.settle(); answer(0); await mounted.settle();
  click(adoptionButton()); await mounted.settle();
  dialog().props.onChange({ reason: '核对后采用', declared_operator: '经办人' }); await mounted.settle();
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
// 父级过渡展示（stale）或叶面板自己的新读取在途（交期与未排同分面翻页、排序、切档位保留旧值，换批次、交期筛选或变化类型等分面撤下；工序安排保留旧值防闪烁）时，
// 看甘特与依据跳转、分页都不可点，翻页不串用旧票。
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
      // 读取身份由 keep 区分：方案对比摘要的读取以排产编号为 keep；完整指标、采用记录等子读取在本场景都不发起。
      'shared/session/query.js': { useQuery: (load, deps, { keep } = {}) => keep === runRef ? read : idle } } });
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
  // 同为候选对照、只换对照方案 A → B：差异面板在 stale 过渡期立即撤下旧明细，焦点立刻交给方案差异页签不落回 body；新结果到达后隐藏的交期面板同时重建。
  act(() => click(document.getElementById('rd-tab-differences'))); const sameMode = panel('differences'), sameModePane = sameMode.childNodes[0], sameModeDelivery = panel('delivery');
  sameModePane.focus();
  act(() => handlers(reference()).onChange({ target: { value: first } })); read = pending(read.shown); paint();
  assert.equal(sameModePane.isConnected, false, 'R2-A5: 读取进行中立即撤下旧差异明细，不混显原对照面板');
  assert.ok(document.find(node => node.attributes['data-difference-loading'] !== undefined), 'R2-A5: 过渡期显示统一读取对照提示');
  assert.equal(focused(), 'rd-tab-differences', 'R2-A5: 旧差异明细在 stale 撤下时焦点立即回落到方案差异页签，不掉回 body');
  read = ready(summary({ ...actionContext, selected_candidate_ref: recommended, reference_candidate_ref: first })); paint();
  assert.equal(sameMode.isConnected, false, '同一比较模式下换对照方案后旧面板容器按新 key 卸载'); assert.equal(sameModeDelivery.isConnected, false, '隐藏的交期面板同时重建');
  assert.ok(panel('differences').childNodes.length > 0, '新结果到达后重新挂载最新差异明细');
  assert.equal(focused(), 'rd-tab-differences', '同模式换对照方案后焦点保持在方案差异页签');
  // 换到正式计划对照：焦点停在方案差异旧明细内时切模式，stale 立即撤下旧明细并把焦点交给方案差异页签。
  const differences = panel('differences'), diffPane = differences.childNodes[0];
  diffPane.focus();
  act(() => handlers(reference()).onChange({ target: { value: 'admission_official' } })); read = pending(read.shown); paint();
  assert.equal(diffPane.isConnected, false, '换比较模式过渡期立即撤下旧差异明细');
  assert.equal(focused(), 'rd-tab-differences', '换比较模式过渡期焦点交给方案差异页签');
  read = ready(summary({ ...actionContext, selected_candidate_ref: recommended, comparison_mode: 'admission_official' })); paint();
  assert.equal(differences.isConnected, false, '换比较模式后旧面板按新 key 卸载');
  assert.equal(focused(), 'rd-tab-differences', '换比较模式完成后焦点仍在方案差异页签');
  // 读取失败：比较区整块卸载，焦点不论停在明细面板（交期面板过渡期仍在）、明细页签、比较基准下拉框还是时间窗按钮，都交给顶栏常驻的刷新按钮。
  act(() => click(document.getElementById('rd-tab-delivery')));
  const failing = panel('delivery'), tabs = document.getElementById('rd-tab-delivery');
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
// 候选分析页的批次交付对照：排产时没有正式计划，原正式计划一格按 baseline.available 写“比较基准缺失”，候选一侧照常显示；
// 超期变化一格明确交期批次同写“比较基准缺失”，未指定交期批次写“不适用”。
function candidateAnalysisContracts() {
  const analysis = runFiles(createSandbox(), ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'RunCandidateAnalysis.jsx'])('RunCandidateAnalysis.jsx');
  const before = { completion_state: 'unknown', planned_finish: null, partial_planned_finish: null, scheduled_operation_count: null, unscheduled_operation_count: null,
    ordinary_unscheduled_operation_count: null, deferred_operation_count: null, risk: 'unknown', delay_hours: null, due_date: '2026-10-12', due_state: 'specified', due_issue: null, delivery_source: 'planned' };
  const after = { ...before, completion_state: 'complete', planned_finish: '2026-10-11T10:00:00', scheduled_operation_count: 2, unscheduled_operation_count: 0,
    ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, risk: 'on_time', delay_hours: 0, last_operations: [] };
  const metric = { closed_out_batch_count: 0, completed_actual_batch_count: 0 };
  const row = { batch_ref: '7'.repeat(48), batch_id: 'B7', part_label: '轴', before, after, delay_delta_hours: null };
  const unspecified = { ...row, batch_ref: '8'.repeat(48), batch_id: 'B8', after: { ...after, due_date: '9999-12-31', due_state: 'unspecified' } };
  const data = { baseline: { available: false }, metrics: { overdue_count: metric }, before_metrics: { overdue_count: metric }, batches: [row, unspecified] };
  const tree = nodes(expand(h(analysis.Batches, { data, onBatch() {}, onLast() {} })));
  const cellsOf = ref => tree.find(node => node.props['data-analysis-batch'] === ref).children.map(cell => text(cell).replace(/\s+/g, ' ').trim());
  const cells = cellsOf(row.batch_ref);
  assert.equal(cells[2], '比较基准缺失', cells.join(' | '));
  assert(cells[3].includes('工序已排齐'), cells.join(' | '));
  assert.equal(cells[4], '比较基准缺失', '明确交期批次在没有正式基准时拖期变化写比较基准缺失，不写不适用：' + cells.join(' | '));
  assert.equal(cellsOf(unspecified.batch_ref)[4], '不适用', '未指定交期批次的拖期变化不适用');
}
// 原安排对照列表的执行主体一列：两边都有安排时，来源、设备、人员或外协供应商有变化写「原 … → 新 …」，没变化只写一次；
// 只有新安排写「新：」，只有原安排写「原：」，两边都没有写「尚未安排」。说法经 ArrangementExecutor：外协写冻结的外协供应商，自制写设备与人员。
function baselineExecutorContracts() {
  const state = hooks(), ctx = createSandbox({ react: state.React, stubs: { 'RunBaselineAPI.js': {} } });
  const Panel = runFiles(ctx, ['WorkbenchFormat.js', 'WorkbenchTerms.js', 'FieldContract.js', 'ArrangementExecutor.js', 'PointContract.js', 'PointGanttModel.js', 'SegmentLaneModel.js', 'PlanGanttModel.js',
    'RunCandidateModel.js', 'RunBaselineModel.js', 'shared/session/query.js', 'RunBaselineControls.jsx'])('RunBaselineControls.jsx').Panel;
  const internal = (machine, operator) => ({ source: 'internal', machine: { label: machine }, operator: { label: operator }, supplier: null });
  const external = supplier => ({ source: 'external', machine: null, operator: null, supplier: supplier ? { label: supplier } : null });
  const unchanged = { machine_changed: false, operator_changed: false, supplier_changed: false };
  const row = (n, status, candidate, baseline, delta = unchanged) => ({ operation_ref: String(n).padStart(48, 'a'), batch_label: 'B' + n, process_label: '工序' + n, sequence: n, status,
    candidate, baseline_segment: baseline, delta, execution_affected: false, reasons: [], data_gaps: [] });
  const rows = [
    row(1, 'matched', internal('设备2', '人员1'), internal('设备1', '人员1'), { ...unchanged, machine_changed: true }),
    row(2, 'matched', internal('设备1', '人员1'), internal('设备1', '人员1')),
    row(3, 'matched', external('协作厂甲'), internal('设备1', '人员1')),
    row(4, 'matched', external(null), external('协作厂乙'), { ...unchanged, supplier_changed: true }),
    row(5, 'newly_scheduled', internal('设备3', '人员2'), null),
    row(6, 'baseline_only', null, external('协作厂乙')),
    row(7, 'unscheduled', null, null),
  ];
  const props = { state: { enabled: true, busy: false, error: null, retry() {}, result: { warnings: [], data: { generation: { accepted_at: '2026-10-01T08:00:00' },
    baseline: { captured_task_count: 6, reason: null }, execution_affected_count: 0, data_gaps: [] } } }, rows, chosen: null, onChoose() {}, workspace: {} };
  const render = () => { const tree = state.render(() => expand(h(Panel, props))); state.flush(); return tree; };
  nodes(render()).find(node => node.type === 'details' && node.props.className === 'rb-panel').props.onToggle({ currentTarget: { open: true } });
  const shown = Object.fromEntries(nodes(render()).filter(node => node.props['data-baseline-operation']).map(node => {
    const cell = node.children.filter(child => child.type === 'span')[4];
    assert.equal(text(cell), cell.props.title, '执行主体一格的可见文字与悬停说明同一句');
    return [node.props['data-baseline-operation'], cell.props.title];
  }));
  assert.deepEqual(rows.map(r => shown[r.operation_ref]), [
    '原 设备 设备1 · 人员 人员1 → 新 设备 设备2 · 人员 人员1',
    '设备 设备1 · 人员 人员1',
    '原 设备 设备1 · 人员 人员1 → 新 外协供应商：协作厂甲',
    '原 外协供应商：协作厂乙 → 新 未指定外协供应商',
    '新：设备 设备3 · 人员 人员2',
    '原：外协供应商：协作厂乙',
    '尚未安排',
  ], '执行主体：有变化写原 → 新、没变化只写一次、只有一边写原：或新：，两边都没有写尚未安排');
  // 打印：屏幕上折叠着的对照明细在打印期间按展开渲染完整列表（超出虚拟窗口的 12 行也在，行与内层不写虚拟滚动的定位和定高），
  // 每行带执行主体；打印撑开引起的 toggle 不回写屏幕折叠态，打印结束回到折叠。
  {
    const printRows = rows.concat(Array.from({ length: 10 }, (_, index) => row(20 + index, 'matched', internal('设备1', '人员1'), internal('设备1', '人员1'))));
    let printing = false;
    const printRender = () => { const tree = state.render(() => expand(h(Panel, { ...props, rows: printRows, printing }))); state.flush(); return tree; };
    let tree = printRender();
    const panel = () => nodes(tree).find(node => node.type === 'details' && node.props.className === 'rb-panel');
    const printed = () => nodes(tree).filter(node => node.props['data-baseline-operation']);
    panel().props.onToggle({ currentTarget: { open: false } }); tree = printRender();
    assert.deepEqual([panel().props.open, printed().length], [false, 0], '屏幕上收起对照明细');
    printing = true; tree = printRender();
    assert.equal(panel().props.open, true, '打印期间屏幕上折叠着的对照明细展开');
    assert.deepEqual(printed().map(node => node.props['data-baseline-operation']), printRows.map(r => r.operation_ref), '打印铺开全部 17 行对照，不止虚拟窗口');
    assert(printed().every(node => node.props.style === undefined), '打印行不写虚拟滚动的绝对位置');
    assert.equal(nodes(tree).find(node => node.props['data-baseline-list']).children[0].props.style, undefined, '打印内层不写虚拟滚动的定高与定位');
    assert.equal(text(printed()[0].children.filter(child => child.type === 'span')[4]), '原 设备 设备1 · 人员 人员1 → 新 设备 设备2 · 人员 人员1', '打印行带原侧执行主体');
    panel().props.onToggle({ currentTarget: { open: true } });
    printing = false; tree = printRender();
    assert.equal(panel().props.open, false, '打印撑开的 toggle 不回写，打印结束回到屏幕折叠态');
    assert(!printed().length, '回到折叠态后不渲染对照行');
  }
}
// 同一比较主体改资源比较时间窗：新首屏到达前交期明细继续显示已翻到的第 2 页并标忙、翻页锁住，不按旧票新读；新首屏落定后明细只按新时间窗读一次第 1 页。
// 刷新全部方案指标与顶栏刷新是同一个 reload，父读取进行中一并锁住；当前所看的「更多结果」按钮打印时保留名称。
async function sameSubjectRangeHandoffContracts() {
  const { net, answer, open } = comparisonHarness();
  const page = open(actionContext), { mounted, all, click } = page;
  const byLabel = label => all().find(node => node.props && node.props['aria-label'] === label);
  const reads = section => net.details.filter(row => row.section === section);
  const rows = () => all().filter(node => node.props && node.props['data-decision-batch'] !== undefined);
  await mounted.settle(); answer(0); await mounted.settle();
  click(byLabel('当前交期与未排下一页')); await mounted.settle();
  const pagedRows = rows().length, batchReads = reads('batches').length, chainReads = reads('operations').length;
  assert(pagedRows > 0 && reads('batches').at(-1).query.page === 2);
  click(all().find(node => node.type === 'button' && node.props['data-resource-range-entry'] !== undefined)); await mounted.settle();
  byLabel('资源比较时间窗开始').props.onChange({ target: { value: '2026-10-02T00:00:00' } }); await mounted.settle();
  byLabel('资源比较时间窗结束').props.onChange({ target: { value: '2026-10-04T00:00:00' } }); await mounted.settle();
  all().find(node => node.type === 'form' && node.props.className === 'rc-range').props.onSubmit({ preventDefault() {} }); await mounted.settle();
  assert.equal(net.summaries.length, 2); assert.equal(net.summaries[1].query.range_start, '2026-10-02T00:00:00', '改时间窗重读首屏');
  assert.equal(rows().length, pagedRows, '同一主体改时间窗期间交期明细继续显示第 2 页，不闪空');
  assert.deepEqual([reads('batches').length, reads('operations').length], [batchReads, chainReads], '父读取进行中明细与工序链都不按旧首屏票新读');
  assert.equal(byLabel('当前交期与未排下一页').props.disabled, true, '改时间窗交接期间翻页锁住');
  const section = all().find(node => node.props && node.props.className === 'rd-impact rd-batch-workspace' && node.props['aria-label'] === '当前交期与未排批次');
  assert.equal(section.props['aria-busy'], true, '改时间窗交接期间交期与未排面板标忙');
  answer(1); await mounted.settle();
  assert.equal(reads('batches').length, batchReads + 1, '新首屏落定后交期明细只读一次');
  assert.deepEqual([reads('batches').at(-1).query.page, reads('batches').at(-1).query.range_start], [1, '2026-10-02T00:00:00'], '交接后按新时间窗读第 1 页');
  click(all().find(node => node.props && node.props.id === 'rd-tab-metrics')); await mounted.settle();
  click(byLabel('刷新方案对比')); await mounted.settle();
  assert.equal(byLabel('刷新全部方案指标').props.disabled, true, '方案对比首屏读取进行中刷新全部方案指标锁住');
  const pressed = all().filter(node => node.type === 'button' && node.props['aria-pressed'] === true && node.props.id === 'rd-tab-metrics');
  assert.deepEqual(pressed.map(node => node.props['data-wb-print-value']), [''], '当前所看的「更多结果」按钮打印时保留名称');
  assert.equal(all().filter(node => node.type === 'button' && node.props.role === 'tab' && node.props['data-wb-print-value'] === '').length, 0, '看「更多结果」时主页签都不标打印');
  mounted.unmount();
}
async function main() {
  comparisonHeaderContracts(schedulingNavigationContracts());
  candidateAnalysisContracts();
  baselineExecutorContracts();
  await detailContracts(); await referenceContracts(); await recommendationContracts(); await transportContracts(); await workspaceContracts(); await paneContracts(); await completionContracts();
  await processPaneContracts(); await processTransportContracts(); await unifiedGenerationContracts();
  await adoptionContextContracts(); await dashboardReadContracts(); await actionIdentityContracts(); await adoptionReturnContracts(); await differenceTransitionContracts(); await sameSubjectRefreshContracts(); await sameSubjectRangeHandoffContracts(); await rejectedIdentityContracts(); await leafIdentityContracts();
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
    zeroPayload.data.selection_basis = unsavedBasis();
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
  // Batch 5：三张策略卡（ABC 全可用默认对照 A / 仅 BC 可用默认对照正式版）、对照下拉真实归因、四色影响账单与钉死幂等重放。
  {
    // 夹具 1：ABC 三卡全可用，默认对照 A（candidates）。
    const abcData = clone(data);
    abcData.candidates[0].strategy_role = 'insert_only';
    abcData.candidates[0].label = 'A 原计划不动·见缝插针';
    abcData.candidates[1].strategy_role = 'rush_minimal_shift';
    abcData.candidates[1].label = 'B 急单按期·最小顺延（推荐）';
    abcData.candidates[2].strategy_role = 'global_reoptimize';
    abcData.candidates[2].label = 'C 全厂重新统筹';
    // C 卡独立出卡（不沿用 B），按自己的排法评分：最少超期方向与 B 同为 1 批超期，加权拖期更轻（3 < 4 小时），严格优于 B；
    // 拖期方向仍是 A 最轻（1.5 < 2 < 2.5 小时），工种切换方向仍是 B 最少（4 < 5 < 6 次）。
    const independentC = { overdue_count: 1, total_tardiness_hours: 2, weighted_tardiness_hours: 3, makespan_hours: 22, changeover_count: 6 };
    abcData.candidates[2].evaluations = evaluationsOf(name => score(name, independentC), scoringScope);
    abcData.scope.selected_candidate_ref = recommended;
    abcData.scope.comparison_mode = 'candidates';
    abcData.scope.reference = { kind: 'candidate', candidate_ref: first };
    abcData.scope.reference_state = 'available';
    abcData.reference_attributions = { admission_official: 'plan_difference', [first]: 'plan_difference', [recommended]: null, [third]: 'plan_difference' };
    abcData.selection_basis.strategy_cards = {
      insert_only: { available: true, reason: null, conflicts: [] },
      rush_minimal_shift: { available: true, cut_status: 'all_released_unmet', unmet_rush_batch_ids: ['B-RUSH'], unknown_rush_batch_ids: [], machine_change_count: 2, reused_from_role: null, failure_reason: null },
      global_reoptimize: { reused_from_role: null, reused_label: null },
      // 三张卡同在完整评分范围，主方向赢家 C 的主目标评分严格小于推荐卡 B（run/solve_selection._primary_winner_relation）。
      primary_winner_relation: 'strictly_better',
      default_comparison: { comparison_mode: 'candidates', reference_candidate_ref: first },
    };
    // 各方向赢家在三张卡最高覆盖层里取本方向评分字典序最小者，平手取卡序在前。
    // 候选的代表方向与选择角色都随赢家走（run/result_preparation 与 facts/decision_candidate.project_candidate_summary 的口径）；主目标方向代表就是主目标的方向赢家。
    const assignWinners = (value, winners) => {
      value.selection_basis.objective_winners = winners;
      for (const candidate of value.candidates) {
        const won = objectives.filter(name => winners[name] === candidate.candidate_ref);
        candidate.representative_objectives = won;
        candidate.selection_role = [...(candidate.candidate_ref === value.selection_basis.selected_candidate_ref ? ['recommended'] : []), ...won];
      }
    };
    // 有在用正式计划时保存的选择依据（run/solve_selection.build_selection 与 facts/decision_selection_explanation 的策略卡说明）：
    // 推荐原因是策略卡推荐，主目标评分取推荐候选的主目标评价，说明逐项列默认推荐、主目标方向代表与主目标评分；
    // 主目标方向代表的说明按策略卡记下的赢家关系取后端原文（decision_selection_explanation._WINNER_RELATION_TEXT）。
    const winnerRelationText = { same_candidate: '与默认推荐方案一致。', strictly_better: '另有候选方案在主目标评分上更优，可按需切换查看。' };
    const strategySelection = value => {
      const selection = value.selection_basis, selected = value.candidates.find(row => row.candidate_ref === selection.selected_candidate_ref);
      const winnerText = winnerRelationText[selection.strategy_cards.primary_winner_relation];
      const count = ['一套', '两套', '三套'][value.candidates.length - 1], primaryScore = selected.evaluations[selection.primary_objective].score;
      const headline = selected.strategy_role === 'rush_minimal_shift' ? '按' + count + '方案默认推荐“' + selected.label + '”，优先保障急单按期并尽量减少老计划顺延。'
        : '急单最小顺延方案未通过，已回退推荐“' + selected.label + '”。';
      Object.assign(selection, { reason_code: 'strategy_card_recommended', selected_score: primaryScore, explanation: { headline, issues: [], entries: [
        { key: 'strategy_card_selection', label: '默认方案推荐', text: '存在在用正式计划，本轮生成' + count + '候选方案并默认推荐“' + selected.label + '”。', state: 'complete', unit: null, selected_value: null, source: 'saved_selection', scope: 'fixed_algorithm_selection' },
        { key: 'primary_objective_winner', label: '主目标（最少超期）方向代表', text: winnerText, state: 'complete', unit: null, selected_value: null, source: 'saved_selection', scope: 'shared_search' },
        ...scoreEntries(fieldOrders[selection.primary_objective], primaryScore, '按计算时保存的完整指标顺序记录。'),
      ] } });
    };
    assignWinners(abcData, { min_overdue: third, min_tardiness: first, min_changeover: recommended });
    strategySelection(abcData);
    const abcCards = expand(h(D.CandidateTable, { data: abcData, selectedRef: recommended, referenceRef: first, onSelect: () => {}, busy: false }));
    const abcText = text(abcCards);
    assert(abcText.includes('B 急单按期·最小顺延（推荐）'), 'Batch 5: ABC 夹具 B 卡展示策略标签');
    assert.equal(nodes(abcCards).filter(node => node.props && node.props.className === 'rd-badge rd-recommended').length, 0, 'Batch 5: 标签已含（推荐）时不重复显示推荐徽标');
    assert(!abcText.includes('沿用急单按期方案'), 'Batch 5: C 卡独立出卡时不展示沿用 B 徽标');
    assert(abcText.includes('仍有急单超期：B-RUSH'), 'Batch 5: B 卡展示未满足急单');
    assert(!nodes(abcCards).some(node => node.props && node.props['data-strategy-insert-only-unavailable']), 'Batch 5: ABC 全可用时不展示 A 不可行卡');
    // 默认推荐 B 与主方向赢家 C 分开展示：主目标方向代表取主目标的方向赢家，不取本轮推荐，也不取其他方向（拖期方向赢家是 A）。
    const abcRec = nodes(expand(h(Recommendation, { data: abcData, onSelect: () => {}, onSupport: () => {} })));
    const abcSelectedRow = abcRec.find(node => node.type === 'div' && node.children[0] && node.children[0].type === 'dt' && text(node.children[0]) === '本轮推荐');
    assert.equal(text(abcSelectedRow).replace(/\s+/g, ''), '本轮推荐B急单按期·最小顺延（推荐）', 'Batch 5: 主方向赢家不是推荐卡时本轮推荐仍是默认推荐 B');
    assert.equal(text(abcRec.find(node => node.props['data-strategy-objective-winner'])).replace(/\s+/g, ''), '主目标方向代表C全厂重新统筹', 'Batch 5: 主目标方向代表写主目标的方向赢家 C，不写本轮推荐 B');

    // 夹具 2：仅 BC 两卡可用且 A 不可行，默认对照正式版。
    const bcData = clone(abcData);
    bcData.candidates = bcData.candidates.slice(1);
    // C 卡沿用 B 卡已验证的安排：同一次解码的评价、来源与首次发现序号都随 B（tests/workbench/test_strategy_cards_r3.py 的复用链）。
    const [bcRush, bcGlobal] = bcData.candidates;
    Object.assign(bcGlobal, { evaluations: clone(bcRush.evaluations), origin: clone(bcRush.origin), first_found_seq: bcRush.first_found_seq });
    assignWinners(bcData, { min_overdue: recommended, min_tardiness: recommended, min_changeover: recommended });
    bcData.scope.comparison_mode = 'admission_official';
    bcData.scope.selected_candidate_ref = recommended;
    bcData.scope.reference = { kind: 'admission_official', baseline_ref: 'e'.repeat(48), version: 2, candidate_ref: null };
    bcData.scope.reference_state = 'available';
    bcData.baseline = clone(officialBaseline);
    bcData.reference_attributions = { admission_official: 'plan_difference', [recommended]: null, [third]: 'plan_difference' };
    bcData.selection_basis.strategy_cards = {
      insert_only: { available: false, reason: '急单交期无法在不改动原计划下满足。', conflicts: [{ operation_ref: operationRef, operation_code: 'B-RUSH#10', batch_ref: batchRef, batch_id: 'B-RUSH', code: 'conflict', message: '设备占满' }] },
      rush_minimal_shift: { available: true, cut_status: 'all_released_unmet', unmet_rush_batch_ids: ['B-RUSH'], unknown_rush_batch_ids: [], machine_change_count: 2, reused_from_role: null, failure_reason: null },
      global_reoptimize: { reused_from_role: 'rush_minimal_shift', reused_label: '沿用急单按期方案' },
      // C 沿用 B、主目标评分与 B 相同，内核按卡序把主方向赢家记给 B，也就是默认推荐本身。
      primary_winner_relation: 'same_candidate',
      default_comparison: { comparison_mode: 'admission_official', reference_candidate_ref: null },
    };
    strategySelection(bcData);
    const bcCards = expand(h(D.CandidateTable, { data: bcData, selectedRef: recommended, referenceRef: null, onSelect: () => {}, busy: false }));
    const bcText = text(bcCards);
    assert.equal(nodes(bcCards).filter(node => node.props['data-decision-candidate']).length, 2, '仅渲染 2 张可用候选卡');
    assert(text(nodes(bcCards).find(node => node.props['data-decision-candidate'] === third)).includes('沿用急单按期方案'), 'Batch 5: C 卡沿用 B 时展示沿用 B 徽标');
    assert.equal(bcCards.props['data-strategy-slots'], 3, 'A 不可行 + BC 两卡时 data-strategy-slots 为 3 以同屏三列排布');
    assert.equal(abcCards.props['data-strategy-slots'], 3, 'ABC 三卡全可用时 data-strategy-slots 为 3');
    const unavailCard = nodes(bcCards).find(node => node.props && node.props['data-strategy-insert-only-unavailable']);
    assert(unavailCard, 'Batch 5: 仅 BC 可用且 A 不可行时展示不可行卡');
    const unavailDisclosure = nodes(unavailCard).find(node => node.type === 'details' && node.props.className === 'rd-card-disclosure');
    assert(unavailDisclosure && !unavailDisclosure.props.open, 'A 不可行冲突明细默认折叠在 .rd-card-disclosure 中');
    assert(text(unavailDisclosure.children[0]).includes('共 1 道底盘工序原安排冲突'), 'A 不可行折叠摘要写冲突工序数量');
    assert(nodes(unavailDisclosure).some(node => node.props && node.props['data-insert-only-conflict'] === operationRef), '折叠内保留冲突定位属性');
    assert(bcText.includes('B-RUSH · B-RUSH#10：设备占满'), 'Batch 5: A 不可行时列出冲突工序');
    // B 卡未满足急单：按钮内只放短计数摘要，完整编号清单放在与按钮同级的 <details className="rd-card-disclosure"> 中，严禁嵌套进 <button> 内部。
    const rushCardNode = nodes(abcCards).find(node => node.props && node.props['data-strategy-role'] === 'rush_minimal_shift');
    const rushChoiceBtn = nodes(rushCardNode).find(node => node.type === 'button' && node.props.className === 'rd-candidate-choice');
    const rushDetails = nodes(rushCardNode).find(node => node.type === 'details' && node.props['data-unmet-rush-details']);
    assert(rushChoiceBtn && text(rushChoiceBtn).includes('仍有 1 批急单超期'), 'B 卡按钮内展示简短计数摘要');
    assert(!nodes(rushChoiceBtn).some(node => node.type === 'details'), '严禁把 <details> 嵌套进 <button> 内部');
    assert(rushDetails && !rushDetails.props.open && text(rushDetails).includes('仍有急单超期：B-RUSH'), 'B 卡批次编号清单放在同级折叠明细中');
    const runResultCss = fs.readFileSync(path.join(app, 'styles/34-run-result.css'), 'utf8');
    assert(runResultCss.includes('[data-strategy-slots="3"]') && runResultCss.includes('@container decision-results (max-width: 888px)') && runResultCss.includes('.rd-candidate-grid[data-strategy-slots="3"]'), '34-run-result.css 按 data-strategy-slots 控制列数且保留窄屏降列');
    const bcRec = expand(h(Recommendation, { data: bcData, onSelect: () => {}, onSupport: () => {} }));
    const bcRecText = text(bcRec);
    assert(bcRecText.includes('推荐方案与选择依据') && bcRecText.includes('遍历可释放切点后仍有急单超期'), 'Batch 5: 推荐详情展示策略依据');
    assert.equal(text(nodes(bcRec).find(node => node.props['data-strategy-objective-winner'])).replace(/\s+/g, ''), '主目标方向代表B急单按期·最小顺延（推荐）', 'Batch 5: 主目标方向代表写内核记下的赢家（C 沿用 B 时是 B）');
    assert(text(nodes(bcRec).find(node => node.props['data-strategy-cut-status'])).includes('较排产时正式计划换设备 2 道'), 'Batch 5: B 卡换设备工序数注明比较基准是排产时的正式计划');
    assert(bcRecText.includes('未满足急单（超期）') && bcRecText.includes('B-RUSH'), 'Batch 5 R2: 有明确超期急单时显示未满足急单（超期）');

    // A10：relaxed_feasible 结论与无交期急单“交付待确认”分离（绝不把无交期急单标为超期）。
    const relaxedData = clone(abcData);
    relaxedData.selection_basis.strategy_cards.rush_minimal_shift = {
      available: true, cut_status: 'relaxed_feasible', unmet_rush_batch_ids: [], unknown_rush_batch_ids: [], machine_change_count: 1, reused_from_role: null, failure_reason: null,
    };
    const relaxedRecText = text(expand(h(Recommendation, { data: relaxedData, onSelect: () => {}, onSupport: () => {} })));
    assert(relaxedRecText.includes('松弛资源后急单全部按期'), 'Batch 5 R2 A10: relaxed_feasible 展示松弛资源后急单全部按期');

    const unknownOnlyData = clone(abcData);
    unknownOnlyData.selection_basis.strategy_cards.rush_minimal_shift = {
      available: true, cut_status: 'all_released_unmet', unmet_rush_batch_ids: ['B-NODUE'], unknown_rush_batch_ids: ['B-NODUE'], machine_change_count: 0, reused_from_role: null, failure_reason: null,
    };
    const unknownCardsText = text(expand(h(D.CandidateTable, { data: unknownOnlyData, selectedRef: recommended, referenceRef: first, onSelect: () => {}, busy: false })));
    assert(unknownCardsText.includes('急单交付待确认：B-NODUE') && !unknownCardsText.includes('仍有急单超期'), 'Batch 5 R2 A10: 仅无交期急单时卡片只写急单交付待确认，不标超期');
    const unknownRec = expand(h(Recommendation, { data: unknownOnlyData, onSelect: () => {}, onSupport: () => {} }));
    const unknownRecText = text(unknownRec);
    assert(unknownRecText.includes('遍历可释放切点后急单交付待确认') && !unknownRecText.includes('仍有急单超期'), 'Batch 5 R2 A10: all_released_unmet 无明确超期急单时写急单交付待确认');
    assert(nodes(unknownRec).some(n => n.props && n.props['data-strategy-unknown-rush']) && !nodes(unknownRec).some(n => n.props && n.props['data-strategy-unmet-rush']), 'Batch 5 R2 A10: 仅渲染急单交付待确认项');

    const mixedRushData = clone(abcData);
    mixedRushData.selection_basis.strategy_cards.rush_minimal_shift = {
      available: true, cut_status: 'all_released_unmet', unmet_rush_batch_ids: ['B-LATE', 'B-NODUE'], unknown_rush_batch_ids: ['B-NODUE'], machine_change_count: 0, reused_from_role: null, failure_reason: null,
    };
    const mixedCardsText = text(expand(h(D.CandidateTable, { data: mixedRushData, selectedRef: recommended, referenceRef: first, onSelect: () => {}, busy: false })));
    assert(mixedCardsText.includes('仍有急单超期：B-LATE') && mixedCardsText.includes('急单交付待确认：B-NODUE'), 'Batch 5 R2 A10: 同时存在超期与无交期急单时卡片分别标出');
    const mixedRecText = text(expand(h(Recommendation, { data: mixedRushData, onSelect: () => {}, onSupport: () => {} })));
    assert(mixedRecText.includes('遍历可释放切点后仍有急单超期') && mixedRecText.includes('未满足急单（超期）') && mixedRecText.includes('急单交付待确认'), 'Batch 5 R2 A10: 推荐详情分别列出超期与待确认急单');

    const reusedUnmetData = clone(abcData);
    reusedUnmetData.selection_basis.strategy_cards.rush_minimal_shift = {
      available: true, cut_status: 'all_released_unmet', unmet_rush_batch_ids: ['B-RUSH'], unknown_rush_batch_ids: [], machine_change_count: 0, reused_from_role: 'insert_only', failure_reason: null,
    };
    const reusedUnmetRecText = text(expand(h(Recommendation, { data: reusedUnmetData, onSelect: () => {}, onSupport: () => {} })));
    assert(reusedUnmetRecText.includes('遍历可释放切点后仍有急单超期，沿用 A 原计划不动·见缝插针方案'), 'R21-A3: all_released_unmet 且回退复用 insert_only 时如实写出两段事实');

    // R2-A8：无急单 B 独立求解（no_rush_recomputed）与有急单（latest_feasible）使用中性标题「B 方案求解结论」与各自准确文案。
    const noRushRecomputedData = clone(abcData);
    noRushRecomputedData.selection_basis.strategy_cards.rush_minimal_shift = {
      available: true, cut_status: 'no_rush_recomputed', unmet_rush_batch_ids: [], unknown_rush_batch_ids: [], machine_change_count: 0, reused_from_role: null, failure_reason: null,
    };
    const noRushRecText = text(expand(h(Recommendation, { data: noRushRecomputedData, onSelect: () => {}, onSupport: () => {} })));
    assert(noRushRecText.includes('B 方案求解结论') && !noRushRecText.includes('急单按期求解结论'), 'R2-A8: 求解结论标题改为中性准确的 B 方案求解结论');
    assert(noRushRecText.includes('无急单，已重新排出可用方案'), 'R2-A8: no_rush_recomputed 展示无急单独立重排文案');

    const latestFeasibleData = clone(abcData);
    latestFeasibleData.selection_basis.strategy_cards.rush_minimal_shift = {
      available: true, cut_status: 'latest_feasible', unmet_rush_batch_ids: [], unknown_rush_batch_ids: [], machine_change_count: 0, reused_from_role: null, failure_reason: null,
    };
    const latestRecText = text(expand(h(Recommendation, { data: latestFeasibleData, onSelect: () => {}, onSupport: () => {} })));
    assert(latestRecText.includes('B 方案求解结论') && latestRecText.includes('按最小顺延找到可行解'), 'R2-A8: 原有 latest_feasible 仍保留按最小顺延找到可行解文案');

    // R3-A1：B 方案未产出（available: false，内核此时的切点结论恒为 unavailable）时使用真实“仅 C 产出”候选目录，只如实展示失败原因，绝不误报急单结论。
    // C 卡独立出卡（不沿用 B）并成为推荐卡：名称仍是策略卡名，推荐身份由选择角色给出。
    const bUnavailableData = clone(bcData);
    const cCandidate = clone(bUnavailableData.candidates.find(c => c.candidate_ref === third));
    Object.assign(cCandidate, { evaluations: clone(candidates[2].evaluations), origin: clone(candidates[2].origin), first_found_seq: candidates[2].first_found_seq });
    bUnavailableData.candidates = [cCandidate];
    bUnavailableData.scope.selected_candidate_ref = third;
    bUnavailableData.reference_attributions = { admission_official: 'plan_difference', [third]: null };
    bUnavailableData.recommendation.candidate_ref = third;
    bUnavailableData.recommendation.viewed_candidate_ref = third;
    bUnavailableData.recommendation.current_comparison.candidate_ref = third;
    bUnavailableData.recommendation.current_comparison.viewed_candidate_ref = third;
    bUnavailableData.recommendation.current_comparison.reference = clone(bUnavailableData.scope.reference);
    bUnavailableData.selection_basis.selected_candidate_ref = third;
    assignWinners(bUnavailableData, { min_overdue: third, min_tardiness: third, min_changeover: third });
    bUnavailableData.selection_basis.strategy_cards = {
      insert_only: clone(bcData.selection_basis.strategy_cards.insert_only),
      rush_minimal_shift: { available: false, cut_status: 'unavailable', unmet_rush_batch_ids: [], unknown_rush_batch_ids: [], machine_change_count: 0, reused_from_role: null, failure_reason: '批次 B1 第 1 道无法赶在固定后道前排入。' },
      global_reoptimize: { reused_from_role: null, reused_label: null },
      primary_winner_relation: 'same_candidate',
      default_comparison: { comparison_mode: 'admission_official', reference_candidate_ref: null },
    };
    strategySelection(bUnavailableData);
    const bUnavailRec = expand(h(Recommendation, { data: bUnavailableData, onSelect: () => {}, onSupport: () => {} })), bUnavailRecText = text(bUnavailRec);
    assert(bUnavailRecText.includes('B 方案求解结论') && bUnavailRecText.includes('未产出可用方案：批次 B1 第 1 道无法赶在固定后道前排入。'), 'R3-A1: unavailable + failure_reason 展示真实失败原因');
    assert.equal(text(nodes(bUnavailRec).find(node => node.type === 'h3')), '本次建议：C 全厂重新统筹', 'R3-A1: 仅 C 产出时推荐 C，名称是策略卡名');
    assert.equal(text(nodes(bUnavailRec).find(node => node.props['data-strategy-objective-winner'])).replace(/\s+/g, ''), '主目标方向代表C全厂重新统筹', 'R3-A1: 主目标方向代表是 C');
    assert(!bUnavailRecText.includes('沿用急单按期方案'), 'R3-A1: 仅 C 产出时没有 C 沿用 B');
    const bUnavailCard = nodes(expand(h(D.CandidateTable, { data: bUnavailableData, selectedRef: third, referenceRef: null, onSelect: () => {}, busy: false }))).find(node => node.props['data-decision-candidate'] === third);
    assert.equal(nodes(bUnavailCard).filter(node => node.props.className === 'rd-badge rd-recommended').length, 1, 'R3-A1: C 卡名称不含（推荐），推荐身份由推荐徽标显示');
    assert(!bUnavailRecText.includes('遍历可释放切点后'), 'R3-A1: B 未产出时绝不误报急单结论');

    // A7: OperationChain / ChainTimeline 按 SegmentLaneModel.pieces(side) 全段求时间轴包络与读屏说明，消除前段历史实绩负 left 越界。
    {
      const segDetailCtx = createSandbox();
      const segDetailsMod = runFiles(segDetailCtx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'WorkbenchPlanImpact.jsx', 'shared/session/query.js', 'BatchContract.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunOperationEffort.jsx', 'RunDecisionDetails.jsx'])('RunDecisionDetails.jsx');
      const segOpSample = detailsFixture('operations', { comparison_mode: 'admission_official' }).data.items[0];
      const multiSegAfter = {
        row_ref: rowRef, start: '2026-10-01T13:00:00', end: '2026-10-01T15:00:00',
        machine: { ref: resourceRef, label: 'M1' }, operator: { ref: '7'.repeat(48), label: 'O1' }, supplier: null, source: 'internal', retention_reason: 'wip_continuation',
        occupied_segments: [
          { role: 'actual', start: '2026-10-01T08:00:00', end: '2026-10-01T10:00:00', machine: { ref: resourceRef, label: 'M1' }, operator: { ref: '7'.repeat(48), label: 'O1' } },
          { role: 'planned', start: '2026-10-01T13:00:00', end: '2026-10-01T15:00:00', machine: { ref: resourceRef, label: 'M1' }, operator: { ref: '7'.repeat(48), label: 'O1' } },
        ],
        data_gaps: [],
      };
      const multiSegOp = {
        operation_ref: operationRef, batch_ref: batchRef, batch_label: 'B-001', part_label: '零件', sequence: 10, process_label: '车削', piece_id: null, quantity: 10,
        before: null, after: multiSegAfter, before_state: { status: 'missing', reason: null }, after_state: { status: 'arranged', reason: null },
        start_delta_hours: null, end_delta_hours: null, change_kinds: ['moved'],
        runtime_effort: segOpSample.runtime_effort, effort: segOpSample.effort,
        constraints: { execution_state: 'started', data_quality: 'complete', protected_at_admission: true, selected_retention_reason: 'wip_continuation', reference_retention_reason: null, known_completed_quantity: 4, remaining_quantity: 6, first_actual_start: '2026-10-01T08:00:00', confirmed_finish: null, reasons: [] },
        data_gaps: [], drill: { selected: null, reference: null },
      };
      const multiChainTree = expand(h(segDetailsMod.OperationChain, { data: { baseline: { state: 'absent' }, items: [multiSegOp], resource_business_codes: {} }, difference: false, onDrill: null }));
      const bars = nodes(multiChainTree).filter(n => n.props && String(n.props.className || '').includes('rd-chain-bar'));
      assert.equal(bars.length, 2, 'A7: 多段工序渲染 2 条时间轴条');
      for (const bar of bars) {
        const leftPct = parseFloat(bar.props.style.left);
        assert(leftPct >= 0 && leftPct <= 100, 'A7: 历史实绩段与计划尾段均落在 0%..100% 画幅内，禁止负 left 越界：' + bar.props.style.left);
      }
      const tlImg = nodes(multiChainTree).find(n => n.props && n.props.className === 'rd-chain-timeline');
      assert(tlImg.props['aria-label'].includes('08:00:00') && tlImg.props['aria-label'].includes('15:00:00'), 'A7: 读屏 aria-label 覆盖全部实绩与计划段起止');
    }

    // 对照下拉归因：B 对正式版显示“方案差”（绝不硬编码“现场偏差”）；A 对正式版显示“现场偏差”；无正式版时不贴“现场偏差”。
    const renderDropdownOptions = overviewData => {
      const ws = comparisonWorkspace({ decisionSummary: () => ({ ...clone(summaryPayload), data: overviewData }) });
      const tree = expand(ws({ ...workspaceDefaults, initialContext: { run_ref: runRef }, runHistoryReturn }));
      const sel = nodes(tree).find(node => node.type === 'select' && node.props['aria-label'] === '候选比较基准');
      return nodes(sel).filter(node => node.type === 'option').map(node => ({ value: node.props.value, text: text(node).trim() }));
    };
    const bcOptions = renderDropdownOptions(bcData);
    const bcOfficial = bcOptions.find(opt => opt.value === 'admission_official');
    assert(bcOfficial.text.includes('方案差') && !bcOfficial.text.includes('现场偏差'), 'Batch 5: 选中 B 时对照正式版标为方案差，不显示现场偏差');
    const aSelectedData = clone(abcData);
    aSelectedData.scope.selected_candidate_ref = first;
    aSelectedData.scope.comparison_mode = 'admission_official';
    aSelectedData.baseline = clone(officialBaseline);
    aSelectedData.reference_attributions = { admission_official: 'site_deviation', [first]: null, [recommended]: 'plan_difference', [third]: 'plan_difference' };
    const aOptions = renderDropdownOptions(aSelectedData);
    assert(aOptions.find(opt => opt.value === 'admission_official').text.includes('现场偏差'), 'Batch 5: 选中 A 时对照正式版标为现场偏差');
    assert(aOptions.find(opt => opt.value === recommended).text.includes('方案差'), 'Batch 5: A 与 B 互比标为方案差');
    const noOfficialData = clone(bcData);
    noOfficialData.scope.reference_state = 'unavailable';
    noOfficialData.reference_attributions = { admission_official: null, [recommended]: null, [third]: 'plan_difference' };
    const noOfficialOpt = renderDropdownOptions(noOfficialData).find(opt => opt.value === 'admission_official');
    assert(!noOfficialOpt.text.includes('现场偏差') && !noOfficialOpt.text.includes('方案差'), 'Batch 5: 无可比正式计划时不贴归因标签');

    // Fresh entry without comparison_mode omits comparison_mode so backend resolves B−A / B−official.
    const autoCalls = [];
    const autoState = hooks();
    const autoReads = {
      ...API,
      decisionSummary: (run, q) => { autoCalls.push(clone(q)); return clone(summaryPayload); },
    };
    const autoCtx = createSandbox({
      react: autoState.React,
      stubs: { 'RunDecisionAPI.js': autoReads, 'RunDecisionDetails.jsx': { Pane: 'detail-pane' } },
    });
    const autoComp = runFiles(autoCtx, ['RunDecisionComparison.jsx'])('RunDecisionComparison.jsx');
    autoState.render(() => autoComp.Workspace({ ...workspaceDefaults, initialContext: { run_ref: runRef }, runHistoryReturn, onNavigate: () => {}, renderAdoption: () => null }));
    autoState.flush();
    assert.equal(autoCalls.length, 1);
    assert.equal(autoCalls[0].comparison_mode, undefined, 'Batch 5: 首次进入不传 comparison_mode，由后端决定默认 B−A 或 B−正式计划');
    autoState.unmount();

    // detailScope & Four-Color Impact Bill + Pin/Pin-and-Replan in RunDecisionDetails (loading/error/deleted/in_plan/not_in_plan/pinned).
    const tierQuery = API.detailScope(runRef, { ...query, color_tier: 'red' }, 'batches');
    assert.equal(tierQuery.color_tier, 'red', 'Batch 5: detailScope 接纳 color_tier');
    assert.throws(() => API.detailScope(runRef, { ...query, color_tier: 'purple' }, 'batches'), /影响档位/);
    const pinCalls = [], replanCalls = [];
    const impactData = detailsFixture('batches', tierQuery).data;
    impactData.items[0] = {
      ...impactData.items[0],
      priority: 'urgent',
      color_tier: 'red', slack_hours: -3.5, machine_change_count: 2,
      is_pinned: true, still_overdue: true, due_date_changed: true,
      attribution_kind: 'plan_difference', reason_code: 'original_infeasible', membership_state: 'both',
    };
    const b5DetailCtx = createSandbox();
    const b5DetailsMod = runFiles(b5DetailCtx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'WorkbenchPlanImpact.jsx', 'shared/session/query.js', 'BatchContract.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunOperationEffort.jsx', 'RunDecisionDetails.jsx'])('RunDecisionDetails.jsx');

    const renderBatchList = (liveBatchState, extra = {}) => expand(h(b5DetailsMod.BatchList, {
      data: impactData, difference: true, selectedRef: impactData.items[0].batch_ref,
      onSelect: () => {}, onPinBatch: () => {}, onPinAndReplan: () => {}, pinBusy: false, liveBatchState, ...extra,
    }));
    const pinButtonOf = tree => nodes(tree).find(node => node.props && node.props['data-decision-pin'] === impactData.items[0].batch_ref);

    // Loading / error / deleted states must NOT fall back to frozen row.is_pinned=true.
    const loadingPinBtn = pinButtonOf(renderBatchList({ entries: new Map(), errors: new Set() }));
    assert.equal(loadingPinBtn.props.disabled, true, '实时状态加载中禁用钉死动作');
    assert.equal(text(loadingPinBtn).trim(), '钉死', '加载中不回退到冻结的 row.is_pinned');

    const errPinBtn = pinButtonOf(renderBatchList({ entries: new Map(), errors: new Set([impactData.items[0].batch_ref]) }));
    assert.equal(errPinBtn.props.reason, '批次实时状态读取失败，请刷新后重试。');
    assert.equal(text(errPinBtn).trim(), '钉死', '读取失败时不回退到冻结的 row.is_pinned');

    const deletedPinBtn = pinButtonOf(renderBatchList({ entries: new Map([[impactData.items[0].batch_ref, 'deleted']]), errors: new Set() }));
    assert.equal(deletedPinBtn.props.reason, '该批次已删除，不能钉死。');

    const pinOk = { allowed: true, reason_code: null, reason: '' };
    const pinOutOfPlan = { allowed: false, reason_code: 'not_in_plan', reason: '不在当前正式计划里，不能钉死。' };
    const pinPaused = { allowed: false, reason_code: 'operation_paused', reason: '该批次有工序处于暂停让机状态，请先取消暂停或复工报工后再钉死。' };
    const liveEntry = (pinned, pin_action) => ({ entries: new Map([[impactData.items[0].batch_ref, { ref: impactData.items[0].batch_ref, pinned, pin_action }]]), errors: new Set() });
    const liveInPlan = liveEntry(false, pinOk);
    const impactTree = renderBatchList(liveInPlan, { onPinBatch: (row, next) => pinCalls.push([row.batch_ref, next]), onPinAndReplan: row => replanCalls.push(row.batch_ref) });
    const impactText = text(impactTree);
    for (const expected of ['新增超期', '急件', '仍超期', '交期已改', '方案差', '原安排已不成立', '超期 3.5 小时', '换设备 2 道', '钉死该批并重新排产']) {
      assert(impactText.includes(expected), 'Batch 5 影响账单应包含：' + expected);
    }
    const urgentRushBadge = nodes(impactTree).find(node => node.props && node.props['data-impact-rush']);
    assert(urgentRushBadge && urgentRushBadge.props['data-impact-rush'] === 'urgent' && text(urgentRushBadge) === '急件', 'urgent 渲染急件徽章');
    const criticalData = clone(impactData); criticalData.items[0].priority = 'critical';
    const criticalTree = renderBatchList(liveInPlan, { data: criticalData });
    const criticalBadge = nodes(criticalTree).find(node => node.props && node.props['data-impact-rush']);
    assert(criticalBadge && criticalBadge.props['data-impact-rush'] === 'critical' && text(criticalBadge) === '特急', 'critical 渲染特急徽章');
    assert(!text(criticalTree).includes('急件'), 'critical 不再被降级标为急件');
    const normalData = clone(impactData); normalData.items[0].priority = 'normal';
    const normalTree = renderBatchList(liveInPlan, { data: normalData });
    assert(!nodes(normalTree).some(node => node.props && node.props['data-impact-rush']), 'normal 不渲染急件/特急徽章');
    const pinBtn = pinButtonOf(impactTree);
    const replanBtn = nodes(impactTree).find(node => node.props && node.props['data-decision-pin-replan'] === impactData.items[0].batch_ref);
    assert.equal(pinBtn.props.reason, '', 'membership_state=both 且实时在用计划内允许钉死');
    assert.equal(replanBtn.props.reason, '', 'membership_state=both 且实时在用计划内允许钉死并重排');
    pinBtn.props.onClick(); replanBtn.props.onClick();
    assert.deepEqual(pinCalls, [[impactData.items[0].batch_ref, true]]);
    assert.deepEqual(replanCalls, [impactData.items[0].batch_ref]);

    // slack_hours=0 -> 刚好到期; slack_hours=null -> 未记录; 2 位小数与近零口径统一。
    const zeroSlackData = clone(impactData); zeroSlackData.items[0].slack_hours = 0;
    assert(text(renderBatchList(liveInPlan, { data: zeroSlackData })).includes('刚好到期'), 'slack_hours=0 显示刚好到期');
    const nullSlackData = clone(impactData); nullSlackData.items[0].slack_hours = null;
    assert(text(renderBatchList(liveInPlan, { data: nullSlackData })).includes('未记录'), 'slack_hours=null 显示未记录');
    const fracSlackData = clone(impactData); fracSlackData.items[0].slack_hours = 466.733;
    const fracSlackText = text(renderBatchList(liveInPlan, { data: fracSlackData }));
    assert(fracSlackText.includes('余量 466.73 小时') && !fracSlackText.includes('466.733'), '交期裕量统一为最多 2 位小数');
    const tinySlackData = clone(impactData); tinySlackData.items[0].slack_hours = -0.004;
    assert(text(renderBatchList(liveInPlan, { data: tinySlackData })).includes('超期不到 0.01 小时'), '极小非零超期走 WorkbenchFormat 近零口径');
    // 交付/拖期小时口径统一 2 位小数（汇总总拖期、已知小计、共同排齐拖期差、批次主表拖期与完工变化、单批详情拖期与变化），同时保持 RDD.delta 工序级 3 位小数导出不变。
    const precisionData = clone(impactData);
    precisionData.items[0].slack_hours = -12.346;
    precisionData.items[0].after.delay_hours = 12.346;
    precisionData.items[0].finish_delta_hours = 1.236;
    precisionData.items[0].delay_delta_hours = -0.004;
    const precListText = text(renderBatchList(liveInPlan, { data: precisionData }));
    assert(precListText.includes('超期 12.35 小时') && precListText.includes('· 12.35 小时') && !precListText.includes('12.346'), '主表交期裕量与拖期小时同为 2 位小数');
    assert(precListText.includes('推迟 1.24 小时') && !precListText.includes('1.236'), '主表批次末端变化统一为 2 位小数');
    const summarySample = {
      baseline: { state: 'available', kind: 'admission_official' },
      summary: {
        before: { state: 'complete', batch_count: 1, complete_batch_count: 1, closed_out_batch_count: 0, completed_actual_batch_count: 0, deferred_batch_count: 0, overdue_count: 1, total_tardiness_hours: 12.346, known_due_count: 1, unknown_due_count: 0, due_eligible_count: 1, excluded_due_count: 0, invalid_due_count: 0 },
        after: { state: 'partial', batch_count: 2, complete_batch_count: 1, closed_out_batch_count: 0, completed_actual_batch_count: 0, deferred_batch_count: 0, overdue_count: null, known_overdue_count: 1, total_tardiness_hours: null, known_tardiness_hours: 3.456, known_due_count: 1, unknown_due_count: 1, due_eligible_count: 2, excluded_due_count: 0, invalid_due_count: 0 },
        common_completed_batch_count: 1,
        common_delivery: { state: 'complete', before: { state: 'complete', total_tardiness_hours: 12.346, overdue_count: 1, batch_count: 1, complete_batch_count: 1, closed_out_batch_count: 0, completed_actual_batch_count: 0, deferred_batch_count: 0, known_due_count: 1, unknown_due_count: 0, due_eligible_count: 1, excluded_due_count: 0, invalid_due_count: 0 },
          after: { state: 'complete', total_tardiness_hours: 3.456, overdue_count: 1, batch_count: 1, complete_batch_count: 1, closed_out_batch_count: 0, completed_actual_batch_count: 0, deferred_batch_count: 0, known_due_count: 1, unknown_due_count: 0, due_eligible_count: 1, excluded_due_count: 0, invalid_due_count: 0 },
          delay_delta_hours: -8.891, overdue_delta_count: 0, reason: null },
      },
    };
    const precSummaryText = text(expand(h(b5DetailsMod.Summary, { data: summarySample }))).replace(/\s+/g, ' ');
    assert(precSummaryText.includes('总拖期 12.35 小时') && precSummaryText.includes('已知小计 3.46 小时') && precSummaryText.includes('减少 8.89 小时'), precSummaryText);
    assert(!precSummaryText.includes('12.346') && !precSummaryText.includes('3.456') && !precSummaryText.includes('8.891'), '汇总区拖期全部收口到 2 位小数');
    assert.equal(b5DetailsMod.delta(0.0001), '推迟不到 0.001 小时', '导出给工序级使用的 RDD.delta 保持 3 位小数契约');

    // RunHistoryControls 文案与 TrialResults 不折行样式契约。
    const histCtx = createSandbox({ stubs: { 'RunHistoryAPI.js': {}, 'ResourceControls.jsx': { default: { Button: 'button' }, Pager: 'pager' } } });
    const HistControls = runFiles(histCtx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'WorkbenchReferences.jsx', 'RunHistoryControls.jsx'])('RunHistoryControls.jsx');
    const mkRun = (state, count) => ({
      run_ref: '9'.repeat(48), state, accepted_at: '2026-10-01T08:00:00', started_at: '2026-10-01T08:00:01', finished_at: '2026-10-01T08:00:05',
      candidate_count: 3, task_count: 10, counts_final: true, error: null,
      scope_summary: { start_date: '2026-10-01', end_date: '2026-10-07', batch_count: count, ready_check: true, material_strategy: 'stage',
        missing_resource_policy: 'auto_assign', completed_policy: 'preserve_actuals', hold_window: null,
        run_options: { primary_objective: 'min_overdue', target_objectives: ['min_overdue'], search_depth_tier: 'fast', algo_mode: 'improve', graph_analysis_mode: 'off' } },
    });
    const histText = text(expand(h(HistControls.Table, { runs: [mkRun('complete', 5), mkRun('partial', 3)], busy: false, onOpen: () => {} }))).replace(/\s+/g, ' ');
    assert(histText.includes('候选已通过发布复核，采用前还需核对现场') && !histText.includes('计算结束，约束未核验'), 'complete 副文案对齐真实发布复核事实');
    assert(histText.includes('已保存部分结果，能否采用请看候选的采用前核对'), 'partial 副文案对齐采用前核对口径');
    assert(histText.includes('排产范围 5 批') && !histText.includes('选批 5 批'), '排产记录范围写排产范围 N 批');
    const trialCss = fs.readFileSync(path.join(app, 'styles/32-process-trial.css'), 'utf8');
    const sharedCss = fs.readFileSync(path.join(app, 'styles/22-shared-controls.css'), 'utf8');
    assert(trialCss.includes('.tt-nowrap{white-space:nowrap}') && /\.wb-tier-badge[^}]*white-space:\s*nowrap/.test(sharedCss), '22-shared-controls.css 为共享影响徽章提供 white-space:nowrap，32-process-trial.css 保留 .tt-nowrap');

    const outPinBtn = pinButtonOf(renderBatchList(liveEntry(false, pinOutOfPlan)));
    assert.equal(outPinBtn.props.reason, pinOutOfPlan.reason, '实时已不在当前正式计划里时复用同一套钉死禁用原因');

    const pausedTree = renderBatchList(liveEntry(false, pinPaused));
    assert.equal(pinButtonOf(pausedTree).props.reason, pinPaused.reason, 'A12: 正式批次有开放暂停时禁用钉死并显示后端原因');
    assert.equal(nodes(pausedTree).find(node => node.props && node.props['data-decision-pin-replan'] === impactData.items[0].batch_ref).props.reason, pinPaused.reason, 'A12: 开放暂停时钉死并重排同步受控');

    const pinnedTree = renderBatchList(liveEntry(true, pinOk), { onPinBatch: (row, next) => pinCalls.push([row.batch_ref, next]) });
    const unpinBtn = pinButtonOf(pinnedTree);
    assert.equal(text(unpinBtn).trim(), '解除钉死', '实时已钉死时切换为解除钉死');
    assert.equal(unpinBtn.props.reason, '', '已钉死批次仍可解钉');
    assert.equal(nodes(pinnedTree).find(node => node.props && node.props['data-decision-pin-replan'] === impactData.items[0].batch_ref), undefined, '实时已钉死时不再显示钉死并重排');
    unpinBtn.props.onClick();
    assert.deepEqual(pinCalls.at(-1), [impactData.items[0].batch_ref, false]);

    // Decision workspace pinAndReplan + RunAdoptionAction bidirectional lock:
    // - pinLocked disables recommendation candidate switch / support drill, preserves real candidateRef in renderAdoption while passing externalLocked=true, and blocks adopt-preview & adopt (0 requests);
    // - reverse symmetry: adoption unconfirmed/busy notifies RunDecisionComparison to lock pinBatch/pinAndReplan (0 pin requests) while adoption's own replay stays operable.
    let seq = 0, failFirst = true, returnNullSummary = false;
    const pinRequests = [], navEvents = [], guardStates = [], summaryReads = [];
    const pinState = hooks();
    let capturedPaneProps = null, capturedAdoptionArgs = null;
    const pinCrypto = { getRandomValues: bytes => { seq += 1; for (let i = 0; i < bytes.length; i += 1) bytes[i] = (seq * 19 + i) & 0xff; return bytes; } };
    const pinCtx = createSandbox({
      react: pinState.React,
      win: { crypto: pinCrypto },
      globals: { crypto: pinCrypto },
      stubs: {
        'WorkbenchGuards.js': { useDirtyGuard: opts => { guardStates.push(Boolean(opts && opts.dirty)); return 'decision-pin-guard'; } },
        'RunDecisionAPI.js': { ...API, decisionSummary: (_r, q) => { summaryReads.push(clone(q)); return returnNullSummary ? null : clone(summaryPayload); } },
        'BatchAPI.js': {
          default: {
            list: async () => ({ data: { entities: [] } }),
            pin: async (refVal, pinned, requestKey) => {
              pinRequests.push({ refVal, pinned, requestKey });
              if (failFirst) {
                failFirst = false;
                const err = new Error('服务暂不可用');
                err.confirmedUncommitted = false;
                throw err;
              }
              return { ok: true, committed: true };
            },
          },
        },
        'RunDecisionDetails.jsx': { Pane: p => { capturedPaneProps = p; return h('detail-pane', p); } },
      },
    });
    const pinComp = runFiles(pinCtx, ['RunDecisionRecommendation.jsx', 'RunDecisionComparison.jsx'])('RunDecisionComparison.jsx');
    const renderPinWs = () => {
      const t = pinState.render(() => expand(pinComp.Workspace({
        ...workspaceDefaults, initialContext: { run_ref: runRef }, runHistoryReturn,
        renderAdoption: (candidateRef, metadata) => { capturedAdoptionArgs = { candidateRef, metadata }; return h('adoption-slot', { candidateRef, ...metadata }); },
        onNavigate: (view, ctxVal) => navEvents.push({ view, ctxVal }),
      })));
      pinState.flush();
      return t;
    };
    let pinWsTree = renderPinWs();
    assert.equal(guardStates.at(-1), false, 'Batch 5: 初始无未决钉死时离开守卫未激活');
    await capturedPaneProps.onPinAndReplan({ batch_ref: batchRef, batch_id: 'B-PIN-1' });
    pinWsTree = renderPinWs();
    assert.equal(pinRequests.length, 1);
    assert.equal(navEvents.length, 0, 'Batch 5: 结果未知时不提前跳转重排');
    assert.equal(guardStates.at(-1), true, 'Batch 5: 存在未决钉死意图时激活离开守卫');
    assert.equal(capturedPaneProps.pinBusy, true, 'Batch 5: 存在未决钉死意图时锁住行内钉死按钮');
    assert.equal(nodes(pinWsTree).find(node => node.type === 'button' && text(node).trim() === '返回排产记录').props.disabled, true, 'Batch 5: 未决钉死期间禁用顶栏返回按钮');
    assert.equal(nodes(pinWsTree).find(node => node.props && node.props.id === 'rd-refresh').props.disabled, true, 'Batch 5: 未决钉死期间禁用刷新按钮');
    assert(nodes(pinWsTree).filter(node => node.props && node.props.className === 'rd-candidate-choice').every(node => node.props.disabled === true), 'Batch 5: 未决钉死期间禁用候选卡片切换');
    assert.equal(nodes(pinWsTree).find(node => node.type === 'select' && node.props['aria-label'] === '候选比较基准').props.disabled, true, 'Batch 5: 未决钉死期间禁用对照下拉');
    assert.equal(nodes(pinWsTree).find(node => node.props && node.props['data-resource-range-entry']).props.disabled, true, 'Batch 5: 未决钉死期间禁用时间窗按钮');
    assert.equal(nodes(pinWsTree).find(node => node.type === 'button' && text(node).trim() === '看甘特').props.disabled, true, 'Batch 5: 未决钉死期间禁用看甘特按钮');
    // A12: 推荐切卡与依据钻取按钮禁用，且 choose 入口同步拦截发 0 次读取。
    const recSwitchBtn = nodes(pinWsTree).find(node => node.type === 'button' && String(node.props['aria-label'] || '').startsWith('查看推荐方案：'));
    assert(recSwitchBtn && recSwitchBtn.props.disabled === true, 'Batch 5 R2 A12: pinLocked 期间禁用推荐切换候选按钮');
    const summaryCountBeforeRecClick = summaryReads.length;
    recSwitchBtn.props.onClick();
    pinWsTree = renderPinWs();
    assert.equal(summaryReads.length, summaryCountBeforeRecClick + 1, 'Batch 5 R2 A12: pinLocked 期间点击推荐切卡不改变 selected_candidate_ref');
    assert.equal(summaryReads.at(-1).selected_candidate_ref, undefined, 'Batch 5 R2 A12: choose 同步拦截，未写入新候选');
    const recSupports = nodes(nodes(pinWsTree).find(n => n.props && n.props['aria-label'] === '推荐方案与推荐理由')).filter(n => n.type === 'button' && !String(n.props['aria-label'] || '').startsWith('查看推荐方案：'));
    assert(recSupports.length > 0 && recSupports.every(n => n.props.disabled === true), 'Batch 5 R2 A12: pinLocked 期间禁用推荐依据钻取按钮');
    // A12: renderAdoption 保留真实 selected.candidate_ref 并透传 externalLocked=true。
    assert.equal(capturedAdoptionArgs.candidateRef, third, 'Batch 5 R2 A12: pinLocked 期间 renderAdoption 保留真实 selected.candidate_ref，不置 null');
    assert.equal(capturedAdoptionArgs.metadata.externalLocked, true, 'Batch 5 R2 A12: pinLocked 期间向 renderAdoption 透传 externalLocked=true');

    const replayBtn = nodes(pinWsTree).find(node => node.props && node.props['data-decision-pin-replay']);
    const abandonBtn = nodes(pinWsTree).find(node => node.props && node.props['data-decision-pin-abandon']);
    assert(replayBtn && !replayBtn.props.disabled, 'Batch 5: 决策页结果未知时展示可点击未决重放入口');
    assert(abandonBtn && !abandonBtn.props.disabled, 'Batch 5: 决策页结果未知时展示可点击放弃重试入口');
    // Even if overview data becomes unavailable, pinError and pending banner remain visible and operable.
    returnNullSummary = true;
    const noDataTree = renderPinWs();
    assert(nodes(noDataTree).some(node => node.type === 'error-box' && node.props.error), 'Batch 5: 无概览数据时仍保留 pinError 提示');
    assert(nodes(noDataTree).some(node => node.props && node.props['data-decision-pin-pending']), 'Batch 5: 无概览数据时仍保留未决重试/放弃横幅');
    returnNullSummary = false;
    pinWsTree = renderPinWs();
    await nodes(pinWsTree).find(node => node.props && node.props['data-decision-pin-replay']).props.onClick();
    pinWsTree = renderPinWs();
    assert.equal(pinRequests.length, 2);
    assert.equal(pinRequests[1].requestKey, pinRequests[0].requestKey, 'Batch 5: 决策页重放必须复用冻结的原 request_key');
    assert.deepEqual(JSON.parse(JSON.stringify(navEvents)), [{ view: 'run', ctxVal: {} }], 'Batch 5: 确认成功回执后再跳转去重排');
    assert.equal(guardStates.at(-1), false, 'Batch 5: 确认成功后释放离开守卫');
    assert(!nodes(pinWsTree).some(node => node.props && node.props['data-decision-pin-pending']), 'Batch 5: 确认成功后关闭未决提示条');

    // A12 反向对称：采用中/采用未决通过 onLockChange(true) 锁住 pinBatch/pinAndReplan（发 0 次钉死请求）。
    capturedAdoptionArgs.metadata.onLockChange(true);
    pinWsTree = renderPinWs();
    assert.equal(capturedPaneProps.pinBusy, true, 'Batch 5 R2 A12: adoptionLocked=true 时锁住行内钉死按钮');
    assert.equal(capturedAdoptionArgs.metadata.externalLocked, false, 'Batch 5 R2 A12: adoptionLocked 不反向锁死采用自身 externalLocked');
    const pinCountDuringAdopt = pinRequests.length;
    await capturedPaneProps.onPinBatch({ batch_ref: batchRef, batch_id: 'B-PIN-1' }, true);
    await capturedPaneProps.onPinAndReplan({ batch_ref: batchRef, batch_id: 'B-PIN-1' });
    assert.equal(pinRequests.length, pinCountDuringAdopt, 'Batch 5 R2 A12: adoptionLocked=true 时发起 pinBatch/pinAndReplan 发出 0 次请求');
    capturedAdoptionArgs.metadata.onLockChange(false);
    pinWsTree = renderPinWs();
    assert.equal(capturedPaneProps.pinBusy, false, 'Batch 5 R2 A12: adoptionLocked 释放后恢复行内钉死按钮');
    pinState.unmount();

    // A12 真实 RunAdoptionAction 契约：externalLocked=true 时禁用入口与已打开弹窗内的重新预检/确认提交，发 0 次 adopt-preview / adopt，且不丢失已打开弹窗上下文；自身未决时通过 onLockChange 通知宿主。
    const adoptLockEvents = [], adoptPreviewCalls = [], adoptSubmitCalls = [];
    const adoptState = hooks();
    let adopt503Once = true;
    const adoptCtx = createSandbox({
      react: adoptState.React,
      win: { crypto: pinCrypto, localStorage: memoryStorage() },
      globals: { crypto: pinCrypto, localStorage: memoryStorage() },
      stubs: {
        'WorkbenchGuards.js': { useDirtyGuard: () => 'adopt-g', confirmLeave: async () => true },
        'RunAdoptionControls.jsx': {
          Button: 'button',
          Dialog: 'adopt-dialog',
        },
        'RunAdoptionAPI.js': {
          preview: async refVal => {
            adoptPreviewCalls.push(refVal);
            return { candidate_ref: refVal, run_ref: runRef, baseline: { plan_ref: planRef, version: 7 }, task_count: 3, validation: { can_adopt: true, issues: [] }, write_context: { write_token: 'w'.repeat(32) } };
          },
          input: d => ({ reason: d.reason || '', declared_operator: d.declared_operator || '王班长' }),
          adopt: async (_p, _t, _v, key) => {
            adoptSubmitCalls.push(key);
            if (adopt503Once) {
              adopt503Once = false;
              const err = new Error('服务暂不可用');
              err.confirmedUncommitted = false;
              throw err;
            }
            return { receipt_ref: 'r'.repeat(32), data: { official_plan: { plan_ref: planRef, version: 8 }, row_count: 3 } };
          },
          invalidatesAdoptionPreview: () => false,
        },
      },
    });
    const adoptActionMod = runFiles(adoptCtx, ['shared/contract/kit.js', 'WorkbenchHandlerMemory.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'RunAdoptionAction.jsx'])('RunAdoptionAction.jsx');
    let adoptExternalLocked = false;
    const renderAdopt = () => {
      const t = adoptState.render(() => expand(h(adoptActionMod.RunAdoptionAction, {
        candidateRef: third, candidateDisplay: { candidate_ref: third, label: candidates[2].label }, candidateCatalog: candidates,
        externalLocked: adoptExternalLocked, onLockChange: v => adoptLockEvents.push(v), onAdopted() {}, onNavigate() {},
      })));
      adoptState.flush();
      return t;
    };
    let adoptTree = renderAdopt();
    // 1. Open dialog via preview (1 preview call).
    await nodes(adoptTree).find(n => n.type === 'button').props.onClick();
    adoptTree = renderAdopt();
    assert.equal(adoptPreviewCalls.length, 1);
    assert(nodes(adoptTree).some(n => n.type === 'adopt-dialog'), '采用弹窗已打开');
    // 2. Flip externalLocked=true (pinLocked): dialog stays mounted with preview intact, trigger disabled, onPreview/onConfirm fire 0 requests!
    adoptExternalLocked = true;
    adoptTree = renderAdopt();
    assert.equal(nodes(adoptTree).find(n => n.type === 'button').props.disabled, true, 'externalLocked=true 禁用采用入口按钮');
    const lockedDialog = nodes(adoptTree).find(n => n.type === 'adopt-dialog');
    assert(lockedDialog && lockedDialog.props.preview && lockedDialog.props.externalLocked === true, 'externalLocked=true 保留已打开弹窗预检上下文并透传锁态');
    await lockedDialog.props.onPreview();
    await lockedDialog.props.onConfirm();
    assert.equal(adoptPreviewCalls.length, 1, 'externalLocked=true 时重新预检发出 0 次 adopt-preview 请求');
    assert.equal(adoptSubmitCalls.length, 0, 'externalLocked=true 时确认正式采用发出 0 次 adopt 请求');
    // 3. Release externalLocked, submit -> 503 unconfirmed -> onLockChange(true), then replay succeeds -> onLockChange(false).
    adoptExternalLocked = false;
    adoptTree = renderAdopt();
    await nodes(adoptTree).find(n => n.type === 'adopt-dialog').props.onConfirm();
    adoptTree = renderAdopt();
    assert.equal(adoptSubmitCalls.length, 1);
    assert.equal(adoptLockEvents.at(-1), true, '采用结果未知进入未决重放态时通过 onLockChange(true) 锁住宿主钉死动作');
    await nodes(adoptTree).find(n => n.type === 'adopt-dialog').props.onReplay();
    adoptTree = renderAdopt();
    assert.equal(adoptSubmitCalls.length, 2);
    assert.equal(adoptSubmitCalls[1], adoptSubmitCalls[0], '采用重放复用冻结原键');
    assert.equal(adoptLockEvents.at(-1), false, '采用确认后通过 onLockChange(false) 释放宿主锁');
    adoptState.unmount();

    // #12 真实父子组件契约（RunDecisionComparison + RunAdoptionAction + RunDecisionDetails）：
    // 新批次采用前（含页外选中批次头）提示不在正式版不能钉死；预览/503 未决不触发重读；
    // 同键重放确收进入 onAdopted() 后无需手工整页刷新即触发 1 次实时批次状态重读，读取中禁用，读通后列表与页外详情头同步恢复可钉死资格，且采用回执与候选选择不丢失。
    {
      const offPageRef = '9'.repeat(48);
      const { net, answer, open } = comparisonHarness();
      let adopted = false, livePaused = false, failFirstAdopt = true, failLiveRead = false;
      net.decorateDetails = (section, value) => {
        if (section !== 'batches') return;
        value.data.selected_batch = { ...clone(value.data.items[0]), batch_ref: offPageRef, batch_id: 'B-OFF' };
      };
      net.liveBatches = () => failLiveRead
        ? json(failure('service_unavailable', '实时批次状态读取失败', { retryable: true }), 503)
        : envelope({
            items: [batchRef, offPageRef].map(r => ({
              ref: r, pinned: false,
              pin_action: !adopted ? pinOutOfPlan : livePaused ? pinPaused : pinOk,
            })),
          });
      net.adopt = () => {
        if (failFirstAdopt) { failFirstAdopt = false; return json(failure('service_unavailable', '服务暂不可用', { retryable: true }), 503); }
        adopted = true;
        return { ...envelope({ official_plan: { plan_ref: planRef, version: 8 }, row_count: 3 }), committed: true, result: 'committed', receipt_ref: 'e'.repeat(32) };
      };
      const page = open({ ...actionContext, selected_batch_ref: offPageRef });
      const { mounted, all, adoptionButton, dialog, click } = page;
      const pinButtons = refVal => all().filter(n => n.props && n.props['data-decision-pin'] === refVal);
      const replanButtons = refVal => all().filter(n => n.props && n.props['data-decision-pin-replan'] === refVal);
      await mounted.settle(); answer(0); await mounted.settle();
      assert.equal(net.liveBatchQueries.length, 1, '#12: 初始仅发起 1 次实时批次状态读取覆盖列表与页外选中批次');
      assert.deepEqual(net.liveBatchQueries[0].batch_refs, [batchRef, offPageRef].sort());
      for (const r of [batchRef, offPageRef]) {
        const btn = pinButtons(r)[0];
        assert(btn && btn.props['data-wb-disabled-reason'] === '不在当前正式计划里，不能钉死。' && btn.props['aria-disabled'] === true, '#12: 采用前列表行与页外选中详情头均提示不在正式版不能钉死');
      }
      // 预览与 503 未决不触发实时批次重读。
      click(adoptionButton()); await mounted.settle();
      assert.equal(net.liveBatchQueries.length, 1, '#12: 采用预检不触发额外实时批次重读');
      dialog().props.onChange({ reason: '确认采用', declared_operator: '王班长' }); await mounted.settle();
      await dialog().props.onConfirm(); await mounted.settle();
      assert.equal(dialog().props.unconfirmed, true, '#12: 503 保持未决重放上下文');
      assert.equal(net.liveBatchQueries.length, 1, '#12: 采用 503 未决时不触发 onAdopted 重读');
      // 同键重放确收后触发 1 次实时批次重读；读取中禁用，读通后同步恢复可钉死资格，且保留采用回执与当前候选。
      net.hold.add('liveBatches');
      await dialog().props.onReplay(); await mounted.settle();
      assert.equal(net.liveBatchQueries.length, 2, '#12: 采用确收后自动触发 1 次实时批次状态重读（无需整页刷新）');
      assert.equal(net.summaries.length, 1, '#12: 联动刷新只重读实时批次资格，不整页重载概览');
      assert(dialog().props.result && dialog().props.result.data.official_plan.version === 8, '#12: 保留采用回执');
      for (const r of [batchRef, offPageRef]) {
        const btn = pinButtons(r)[0];
        assert(btn && btn.props.disabled === true && btn.props['data-wb-disabled-reason'] === '正在读取批次实时状态…', '#12: 实时批次重读中禁用列表行与页外详情头钉死按钮');
      }
      net.held.splice(0).forEach(fn => fn()); net.hold.delete('liveBatches'); await mounted.settle();
      for (const r of [batchRef, offPageRef]) {
        const btn = pinButtons(r)[0];
        assert(btn && !btn.props.disabled && !btn.props['aria-disabled'] && btn.props['data-wb-disabled-reason'] === undefined, '#12: 采用确收读通后列表行与页外选中详情头同步恢复可钉死资格');
      }
      assert(dialog().props.result && page.text(all().find(n => n.props && n.props.className === 'rd-selected-name')).includes(candidates[2].label), '#12: 资格恢复后采用回执与候选选择保持不丢失');
      // A12: 正式批次存在开放暂停时，列表行与页外选中详情头的钉死与钉死并重排均同步禁用并展示后端原因；取消暂停/复工后恢复可钉。
      livePaused = true;
      click(all().find(n => n.props && n.props['aria-label'] === '刷新影响明细')); await mounted.settle();
      for (const r of [batchRef, offPageRef]) {
        for (const btn of [pinButtons(r)[0], replanButtons(r)[0]]) {
          assert(btn && btn.props['data-wb-disabled-reason'] === pinPaused.reason && btn.props['aria-disabled'] === true, 'A12: 开放暂停时列表行与页外选中头同步禁用钉死及钉死并重排');
        }
      }
      livePaused = false;
      click(all().find(n => n.props && n.props['aria-label'] === '刷新影响明细')); await mounted.settle();
      for (const r of [batchRef, offPageRef]) {
        for (const btn of [pinButtons(r)[0], replanButtons(r)[0]]) {
          assert(btn && !btn.props.disabled && !btn.props['aria-disabled'] && btn.props['data-wb-disabled-reason'] === undefined, 'A12: 取消暂停或复工后列表行与页外选中头恢复可钉死及钉死并重排');
        }
      }
      // 实时批次读取失败时显示原因。
      failLiveRead = true;
      click(all().find(n => n.props && n.props['aria-label'] === '刷新影响明细')); await mounted.settle();
      for (const r of [batchRef, offPageRef]) {
        assert.equal(pinButtons(r)[0].props['data-wb-disabled-reason'], '批次实时状态读取失败，请刷新后重试。', '#12: 实时批次状态读取失败显示明确原因');
      }
      mounted.unmount();
    }
  }
  // 首次排产无正式基准（no_admission_baseline）：仅 changed_operation_count 与 machine_change_count 显示“未知”，
  // 不误伤其他使用 no_admission_baseline 的指标、部分覆盖小计（runtime_requirement_missing）或合法 0 值。
  {
    const absentReason = { code: 'no_admission_baseline', message: '排产时没有正式计划可供对比。' };
    const unavailableDelta = { value: null, state: 'unavailable', direction: 'neutral', reference_value: null, selected_value: null, reference_state: 'unavailable', selected_state: 'unavailable', reason: absentReason };
    for (const [key, label] of [['changed_operation_count', '调整工序'], ['machine_change_count', '换设备工序']]) {
      const def = { key, label, group: 'stability', unit: '工序', precision: 0, source: 'candidate_comparison' };
      const absentMetric = { value: null, state: 'unavailable', known_subtotal: null, known_count: 0, unknown_count: 3, total_count: 3, member_unit: 'operation', reason: absentReason };
      assert.equal(MetricsMod.metricCoverage(absentMetric, def).pending, '未知', key + ' 首排无正式基准显示未知');
      const absentMetricTree = expand(h(MetricsMod.Metric, { metric: absentMetric, definition: def, delta: unavailableDelta }));
      assert.equal(text(nodes(absentMetricTree).find(n => n.type === 'strong')), '未知', key + ' Metric 首排显示未知');
      assert.equal(text(nodes(absentMetricTree).find(n => n.props && n.props.className === 'rd-change rd-neutral')), '未知', key + ' Metric 资料说明差值显示未知');
      assert(!text(absentMetricTree).includes('差值待确认'), key + ' Metric 不再出现差值待确认');
      assert.equal(MetricsMod.deltaValueText(unavailableDelta, def), '未知', key + ' deltaValueText 首排返回未知');
      assert.equal(MetricsMod.deltaDirectionText(unavailableDelta), '完整差值待确认', key + ' deltaDirectionText 保持不变');
      assert.equal(text(nodes(expand(h(MetricsMod.CompactValue, { metric: absentMetric, definition: def }))).find(n => n.type === 'strong')), '未知', key + ' CompactValue 首排显示未知');
      const zeroOpsAbsent = { ...absentMetric, unknown_count: 0, total_count: 0 };
      assert.equal(MetricsMod.metricCoverage(zeroOpsAbsent, def).pending, '未知', key + ' 0 道工序且无正式基准仍显示未知');
      const zeroMetric = { value: 0, state: 'complete', known_subtotal: 0, known_count: 3, unknown_count: 0, total_count: 3, member_unit: 'operation', reason: null };
      assert.equal(text(nodes(expand(h(MetricsMod.Metric, { metric: zeroMetric, definition: def }))).find(n => n.type === 'strong')), '0 工序', key + ' 合法 0 值不受影响');
      assert.equal(MetricsMod.deltaValueText({ value: 0, state: 'comparable', direction: 'equal', reference_value: 0, selected_value: 0, reference_state: 'complete', selected_state: 'complete', reason: null }, def), '持平', key + ' 合法 0 差值不受影响');
      const diffItem = { metric_key: key, label, unit: '工序', precision: 0, source: 'candidate_comparison', ...unavailableDelta, text: label + '：' + absentReason.message, supporting_refs: [] };
      const diffTree = expand(h(RecommendationMod.Differences, { items: [diffItem], onSupport() {} }));
      const diffRow = nodes(diffTree).find(n => n.props && n.props['data-recommendation-difference'] === key);
      const diffCells = nodes(diffRow).filter(n => n.type === 'td').map(cell => text(cell));
      assert.equal(diffCells[0], '未知', key + ' 推荐差值基准列显示未知');
      assert.equal(diffCells[1], '未知', key + ' 推荐差值推荐方案列显示未知');
      assert.equal(diffCells[2], '未知', key + ' 推荐差值格仅显示一次未知');
      assert(!text(diffRow).includes('资料待确认') && !text(diffRow).includes('差值待确认'), key + ' 推荐差值行不误标资料待确认或差值待确认');
    }
    // 非稳定性指标同样带 no_admission_baseline，不能被改写成“未知”。
    const makespanDef = { key: 'makespan_hours', label: '安排总时长', group: 'time', unit: '小时', precision: 2, source: 'saved_algorithm' };
    const makespanAbsent = { value: null, state: 'unavailable', known_subtotal: null, known_count: 0, unknown_count: 1, total_count: 1, member_unit: 'record', reason: absentReason };
    assert.notEqual(MetricsMod.metricCoverage(makespanAbsent, makespanDef).pending, '未知', '非稳定性指标 no_admission_baseline 不被误改为未知');
    assert.equal(MetricsMod.deltaValueText(unavailableDelta, makespanDef), '差值待确认', '非稳定性指标 deltaValueText 保持差值待确认');
    const makespanDiff = { metric_key: 'makespan_hours', label: '安排总时长', unit: '小时', precision: 2, source: 'saved_algorithm', ...unavailableDelta, selected_value: 4, selected_state: 'complete', text: '安排总时长：' + absentReason.message, supporting_refs: [] };
    const makespanRow = nodes(expand(h(RecommendationMod.Differences, { items: [makespanDiff], onSupport() {} }))).find(n => n.props && n.props['data-recommendation-difference'] === 'makespan_hours');
    const makespanCells = nodes(makespanRow).filter(n => n.type === 'td').map(cell => text(cell));
    assert.equal(makespanCells[0], '资料待确认', '非稳定性指标基准缺值保持资料待确认');
    assert(makespanCells[2].includes('差值待确认'), '非稳定性指标推荐差值格保持差值待确认');
    // 部分覆盖小计（runtime_requirement_missing）保持待确认与已知小计。
    const prepDef = { key: 'scheduled_setup_hours', label: '新安排准备标准工时', group: 'preparation', unit: '小时', precision: 3, source: 'runtime_operation_effort' };
    const prepPartial = { value: null, state: 'partial', known_subtotal: 4.5, known_count: 2, unknown_count: 1, total_count: 3, member_unit: 'operation', reason: { code: 'runtime_requirement_missing', message: '部分工序缺工时。' } };
    const prepCov = MetricsMod.metricCoverage(prepPartial, prepDef);
    assert.equal(prepCov.pending, '1 道工序待确认');
    assert.equal(prepCov.known, '已知准备 4.5 小时');
  }
  // Wave 2 契约集合：读链解耦、翻页稳挂工序链、轻量钉死错态无死回调、跨范围差值与推荐口径保真、同名资源编码消歧、图表3位精度与死属性清理。
  {
    const pinOk = { allowed: true, reason_code: null, reason: '' };
    const assertPinAvailable = (btn, msg) => assert(btn && btn.props.disabled === false && !btn.props['aria-disabled'] && btn.props['data-wb-disabled-reason'] === undefined, msg);
    const replyLiveBatches = (pinned = false) => req => {
      assert(Array.isArray(req.body && req.body.batch_refs));
      return envelope({ items: req.body.batch_refs.map(r => ({ ref: r, pinned: typeof pinned === 'function' ? pinned() : pinned, pin_action: pinOk })) });
    };
    // 1. 读链解耦、真实 21 批两页增量钉死复用、列表报错不卡死锚点资格按钮与零调整无往返抖动
    const batchRefs21 = Array.from({ length: 21 }, (_, idx) => (idx + 0x201).toString(16).padStart(48, '0'));
    const b1 = batchRefs21[0], b2 = batchRefs21[1], b21 = batchRefs21[20];
    const make21Rows = baseRow => batchRefs21.map((ref, idx) => ({ ...clone(baseRow), batch_ref: ref, batch_id: 'B-W2-' + String(idx + 1).padStart(2, '0') }));
    const { net, answer, open } = comparisonHarness();
    let failPage2Read = false, failAllBatchRead = false;
    net.decorateDetails = (section, value, query) => {
      if (section === 'batches') {
        const pageNum = Number(query.page || 1);
        if (failAllBatchRead || (pageNum === 2 && failPage2Read)) throw new Error('batch-read-boom');
        const rows21 = make21Rows(value.data.items[0]);
        value.data.items = pageNum === 2 ? rows21.slice(20) : rows21.slice(0, 20);
        value.data.page = { number: pageNum, size: 20, total: 21, pages: 2, has_more: pageNum === 1 };
        value.data.selected_batch = query.selected_batch_ref ? rows21.find(r => r.batch_ref === query.selected_batch_ref) || null : null;
      }
    };
    net.liveBatches = replyLiveBatches();
    const page = open({ run_ref: runRef, selected_candidate_ref: third, reference_candidate_ref: first, comparison_mode: 'candidates' });
    const { mounted, all, click } = page;
    await mounted.settle(); answer(0); await mounted.settle();
    const batchCalls = () => net.details.filter(call => call.section === 'batches');
    const opCalls = () => net.details.filter(call => call.section === 'operations');
    assert.equal(batchCalls().length, 1, 'Wave 2: 首开无锚仅发 1 次 /decision/batches，自动选首行不触发二次列表请求');
    assert.equal(batchCalls()[0].query.selected_batch_ref, undefined, 'Wave 2: 首开无锚不带 selected_batch_ref');
    assert.equal(opCalls().length, 1, 'Wave 2: 自动选首行后发起 1 次 /decision/operations');
    assert.equal(net.liveBatchQueries.length, 1, 'Wave 2: 首开仅发 1 次轻量 /pin-actions');
    assert.equal(net.liveBatchQueries[0].batch_refs.length, 20, 'Wave 2: 第 1 页 20 批一次查齐钉死资格');
    // 点击当页第二行：0 次 /decision/batches、0 次 /pin-actions，仅切换右侧工序链读取
    const b2Btn = all().find(n => n.type === 'button' && n.props && n.props['aria-label'] && n.props['aria-label'].includes('B-W2-02'));
    click(b2Btn); await mounted.settle();
    assert.equal(batchCalls().length, 1, 'Wave 2: 点击当页行发 0 次 /decision/batches');
    assert.equal(net.liveBatchQueries.length, 1, 'Wave 2: 点击当页行发 0 次 /pin-actions');
    assert.equal(opCalls().length, 2, 'Wave 2: 切换选中批只触发 1 次 /decision/operations');
    assert.equal(opCalls().at(-1).query.batch_ref, b2);
    // 翻到第 2 页：不传 selected_batch_ref，仅对尚未覆盖的 [b21] 增量查 1 次 /pin-actions，右侧 <BatchChain> 保持稳定挂载且 0 次重发 /decision/operations
    const nextPageBtn = all().find(n => n.type === 'button' && n.props && (n.props['aria-label'] === '当前交期与未排下一页' || n.props['aria-label'] === '方案差异批次下一页'));
    click(nextPageBtn); await mounted.settle();
    assert.equal(batchCalls().length, 2, 'Wave 2: 翻页发 1 次 /decision/batches');
    assert.equal(batchCalls().at(-1).query.page, 2);
    assert.equal(batchCalls().at(-1).query.selected_batch_ref, undefined, 'Wave 2: 锚点已解析后翻页不再重复传 selected_batch_ref');
    assert.equal(opCalls().length, 2, 'Wave 2: 批次列表翻页不重发 /decision/operations');
    assert.equal(net.liveBatchQueries.length, 2, 'Wave 2: 翻第 2 页仅增量发 1 次 /pin-actions');
    assert.deepEqual(clone(net.liveBatchQueries[1].batch_refs), [b21], 'Wave 2: 翻第 2 页仅查询尚未覆盖的缺失批次 [b21]');
    assert(all().some(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail' && page.text(n).includes('B-W2-02')), 'Wave 2: 翻页后右侧工序链保持 B-W2-02 稳定挂载');
    // 翻页后点选第 2 页行 B-W2-21：可见集合缩为 [b21]，missingRefs 为空，0 次重复 /pin-actions POST！
    const b21Btn = all().find(n => n.type === 'button' && n.props && n.props['aria-label'] && n.props['aria-label'].includes('B-W2-21'));
    click(b21Btn); await mounted.settle();
    assert.equal(net.liveBatchQueries.length, 2, 'R1-B1: 翻页后点选当页行 B-W2-21 发 0 次重复 /pin-actions POST');
    assert.equal(opCalls().length, 3);
    assert.equal(opCalls().at(-1).query.batch_ref, b21);
    // 回到第 1 页再触发第 2 页列表报错：已解析锚点 B-W2-21 在当前代已覆盖，列表报错时不卡死锚点顶部钉死按钮；刷新升代后列表仍报错时仍单独点查锚点！
    const prevPageBtn = all().find(n => n.type === 'button' && n.props && (n.props['aria-label'] === '当前交期与未排上一页' || n.props['aria-label'] === '方案差异批次上一页'));
    click(prevPageBtn); await mounted.settle();
    assert.equal(net.liveBatchQueries.length, 2, 'R1-B1: 回到已覆盖的第 1 页发 0 次重复 /pin-actions POST');
    failPage2Read = true;
    const nextPageBtn2 = all().find(n => n.type === 'button' && n.props && (n.props['aria-label'] === '当前交期与未排下一页' || n.props['aria-label'] === '方案差异批次下一页'));
    click(nextPageBtn2); await mounted.settle();
    const anchorSectionOnErr = all().find(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail');
    assert(anchorSectionOnErr, 'R1-B1: 列表报错时已解析锚点仍稳定挂载');
    const anchorPinOnErr = all().find(n => n.props && n.props['data-decision-pin'] === b21);
    assertPinAvailable(anchorPinOnErr, 'R1-B1: 列表报错时已覆盖锚点的钉死按钮直接可用，不卡死在 loading 或误判删除');
    // 在列表持续报错下触发明细刷新（升代）：仍单独点查锚点 [b21]，完成后按钮恢复可用
    failAllBatchRead = true;
    const refreshDetailBtn = all().find(n => n.type === 'button' && n.props && n.props['aria-label'] === '刷新影响明细');
    click(refreshDetailBtn); await mounted.settle();
    assert.equal(net.liveBatchQueries.length, 3, 'R1-B1: 列表报错且代升级时仍对锚点发起单独点查');
    assert.deepEqual(clone(net.liveBatchQueries[2].batch_refs), [b21], 'R1-B1: 列表报错且代升级时仅点查锚点本身');
    const anchorPinAfterReload = all().find(n => n.props && n.props['data-decision-pin'] === b21);
    assertPinAvailable(anchorPinAfterReload, 'R1-B1: 单独点查锚点后钉死按钮恢复可用，绝不卡死或误判删除');
    failAllBatchRead = false;
    failPage2Read = false;
    // 同一候选自比提示
    const refSelect = all().find(n => n.type === 'select' && n.props && n.props['aria-label'] === '候选比较基准');
    refSelect.props.onChange({ target: { value: third } }); await mounted.settle(); answer(1); await mounted.settle();
    assert(all().some(n => n.props && n.props['data-reference-same'] !== undefined && page.text(n).includes('当前对照为同一方案')), 'Wave 2: 对照下拉选择与当前查看相同候选时显示“当前对照为同一方案”');
    mounted.unmount();

    // 2. 深链进页外锚（21 批两页）：首包带一次 selected_batch_ref，随后翻页不重复带
    {
      const deep = comparisonHarness();
      deep.net.decorateDetails = (section, value, query) => {
        if (section === 'batches') {
          const pageNum = Number(query.page || 1);
          const rows21 = make21Rows(value.data.items[0]);
          value.data.items = pageNum === 2 ? rows21.slice(20) : rows21.slice(0, 20);
          value.data.page = { number: pageNum, size: 20, total: 21, pages: 2, has_more: pageNum === 1 };
          value.data.selected_batch = query.selected_batch_ref ? rows21.find(r => r.batch_ref === query.selected_batch_ref) || null : null;
        }
      };
      deep.net.liveBatches = replyLiveBatches();
      const deepPage = deep.open({ run_ref: runRef, selected_candidate_ref: third, reference_candidate_ref: first, comparison_mode: 'candidates', selected_batch_ref: b21 });
      await deepPage.mounted.settle(); deep.answer(0); await deepPage.mounted.settle();
      const deepBatchCalls = () => deep.net.details.filter(c => c.section === 'batches');
      assert.equal(deepBatchCalls().length, 1);
      assert.equal(deepBatchCalls()[0].query.selected_batch_ref, b21, 'Wave 2: 深链页外锚首包附带一次 selected_batch_ref');
      const nextBtn = deepPage.all().find(n => n.type === 'button' && n.props && (n.props['aria-label'] === '当前交期与未排下一页' || n.props['aria-label'] === '方案差异批次下一页'));
      deepPage.click(nextBtn); await deepPage.mounted.settle();
      assert.equal(deepBatchCalls().length, 2);
      assert.equal(deepBatchCalls().at(-1).query.selected_batch_ref, undefined, 'Wave 2: 深链锚点解析后翻页不再重复带 selected_batch_ref');
      deepPage.mounted.unmount();
    }

    // 2b. 零调整差异页首开等待 activeSummary 定型，不出现 all -> changed -> all 往返抖动
    {
      const zeroDiff = comparisonHarness();
      zeroDiff.net.decorateDetails = (section, value) => {
        if (section === 'batches') {
          value.data.summary.operation_changes.changed_operation_count = { ...metric, value: 0, known_subtotal: 0, scope: 'full_admission', state: 'complete', member_unit: 'operation' };
          value.data.items = [];
          value.data.page = { number: 1, size: 20, total: 0, pages: 1, has_more: false };
          value.data.selected_batch = null;
        }
      };
      zeroDiff.net.liveBatches = replyLiveBatches();
      const zeroPage = zeroDiff.open({ run_ref: runRef, selected_candidate_ref: third, reference_candidate_ref: first, comparison_mode: 'candidates', comparison_tab: 'differences' });
      await zeroPage.mounted.settle(); zeroDiff.answer(0); await zeroPage.mounted.settle();
      const zeroOpCalls = zeroDiff.net.details.filter(c => c.section === 'operations');
      assert.equal(zeroOpCalls.length, 0, 'R1-B1: 零调整差异页首开不盲发 /decision/operations');
      zeroPage.mounted.unmount();
    }

    // 3. 跨范围差值口径保真（RunDecisionMetrics + DifferenceSummary）与推荐部分共同批加注（RunDecisionRecommendation）
    {
      const def = { key: 'total_tardiness_hours', label: '总拖期', group: 'delivery', unit: '小时', precision: 2, source: 'archived_delivery' };
      const diffNoReason = { state: 'different_coverage', value: null, direction: 'neutral', reason: null };
      const diffWithReason = { state: 'different_coverage', value: null, direction: 'neutral', reason: { code: 'delivery_basis_changed', message: '交付依据或实绩时间不同' } };
      assert.equal(MetricsMod.deltaValueText(diffNoReason, def), '比较范围不同');
      assert.equal(MetricsMod.deltaText(diffNoReason, def), '比较范围不同');
      assert.equal(MetricsMod.deltaText(diffWithReason, def), '比较范围不同 · 交付依据或实绩时间不同');
      assert.equal(MetricsMod.deltaDirectionText(diffNoReason), '比较范围不同');
      // Metric 中 delta.reason.message 已拼进 deltaText，不与“资料说明”重复
      const metricTree = expand(h(MetricsMod.Metric, { metric: { value: 1, state: 'complete', member_unit: 'batch', known_count: 2, total_count: 2, unknown_count: 0, known_subtotal: 1, reason: null }, definition: def, delta: diffWithReason }));
      const metricRendered = text(metricTree);
      assert(metricRendered.includes('比较范围不同 · 交付依据或实绩时间不同'), 'R1-B1: Metric 保留比较范围不同主词与具体原因');
      assert.equal(metricRendered.split('交付依据或实绩时间不同').length - 1, 1, 'R1-B1: Metric 不在资料说明里重复同一句原因');
      assert(!metricRendered.includes('资料说明'), 'R1-B1: 无其他原因时不渲染多余资料说明');
      // DifferenceSummary：相邻两张交付卡共带 delivery_basis_changed 时，每张卡主值只写“比较范围不同”一次，共同原因在 .rd-difference-summary 内集中展示一次
      const diffSummaryData = clone(data);
      for (const idx of [0, 1]) {
        diffSummaryData.difference_summary.items[idx] = {
          ...diffSummaryData.difference_summary.items[idx],
          value: null,
          state: 'different_coverage',
          direction: 'neutral',
          reason: { code: 'delivery_basis_changed', message: '交付依据或实绩时间不同' },
        };
      }
      const diffSummaryTree = expand(h(D.DifferenceSummary, { data: diffSummaryData }));
      const diffText = text(diffSummaryTree);
      assert(diffText.includes('比较范围不同') && diffText.includes('交付依据或实绩时间不同'), 'R1-B1: DifferenceSummary 显示词表状态词与去重后的具体原因');
      assert.equal(diffText.split('交付依据或实绩时间不同').length - 1, 1, 'R1-B1: 相邻两张交付卡共同原因在 DifferenceSummary 内仅集中展示 1 次');
      assert(!diffText.includes('比较范围不同 · 比较范围不同'), 'R1-B1: DifferenceSummary 不重复拼接状态词');
      for (const idx of [0, 1]) {
        const cardNode = nodes(diffSummaryTree).find(n => n.props && n.props['data-summary-metric'] === diffSummaryData.difference_summary.items[idx].key);
        assert.equal(text(cardNode).split('比较范围不同').length - 1, 1, 'R1-B1: 单卡内仅显示一次状态词');
      }
      // 无 reason 时只渲染一次状态词且不渲染空原因区
      const diffSummaryNoReason = clone(diffSummaryData);
      diffSummaryNoReason.difference_summary.items[0].reason = null;
      diffSummaryNoReason.difference_summary.items[1].reason = null;
      const noReasonTree = expand(h(D.DifferenceSummary, { data: diffSummaryNoReason }));
      const noReasonMetric = nodes(noReasonTree).find(n => n.props && n.props['data-summary-metric'] === diffSummaryData.difference_summary.items[0].key);
      assert.equal(text(noReasonMetric).split('比较范围不同').length - 1, 1, 'Wave 2: DifferenceSummary 无原因时不重复渲染状态词');
      assert(!nodes(noReasonTree).some(n => n.props && n.props.className === 'rd-difference-summary-reasons'), 'R1-B1: 无原因时不渲染原因区');

      const partialRecData = clone(data);
      partialRecData.scope.batch_count = 5;
      partialRecData.scope.reference_state = 'available';
      partialRecData.recommendation.current_comparison = {
        ...clone(partialRecData.recommendation.current_comparison),
        reference: { kind: 'candidate', candidate_ref: first },
        benefits: [{
          metric_key: 'total_tardiness_hours', label: '总拖期', unit: '小时', precision: 2, source: 'delivery',
          state: 'comparable', value: -2, direction: 'better', reason: null,
          text: '总拖期减少 2 小时', scope: 'common_completed_batches', compared_batch_count: 3, supporting_refs: [],
        }],
        costs: [{
          metric_key: 'overdue_count', label: '超期批次', unit: '批', precision: 0, source: 'delivery',
          state: 'comparable', value: 1, direction: 'worse', reason: null,
          text: '超期增加 1 批', scope: 'common_completed_batches', compared_batch_count: 3, supporting_refs: [],
        }],
      };
      const bannerState = hooks(), bannerCtx = createSandbox({ react: bannerState.React });
      const recBannerMod = runFiles(bannerCtx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'RunDecisionMetrics.jsx', 'RunDecisionRecommendation.jsx'])('RunDecisionRecommendation.jsx');
      const recTree = bannerState.render(() => expand(recBannerMod.Panel({ data: partialRecData, onSelect() {}, onSupport() {} })));
      const collapsedSupplement = nodes(recTree).find(n => n.props && n.props.className === 'rd-recommend-tradeoff');
      assert(collapsedSupplement && text(collapsedSupplement).includes('（双方共同排齐 3 批内）'), 'Wave 2: 推荐折叠横幅对部分共同批收益/代价显式加注范围');
      const fullRecData = clone(partialRecData);
      fullRecData.recommendation.current_comparison.benefits[0].compared_batch_count = 5;
      fullRecData.recommendation.current_comparison.costs[0].compared_batch_count = 5;
      const fullRecTree = bannerState.render(() => expand(recBannerMod.Panel({ data: fullRecData, onSelect() {}, onSupport() {} })));
      assert(!text(fullRecTree).includes('（双方共同排齐 5 批内）'), 'Wave 2: 覆盖全部批次时不重复加注部分范围');
      const expandedTree = expand(h(RecommendationMod.TradeoffItems, { items: partialRecData.recommendation.current_comparison.benefits, batchCount: 5, onSupport() {} }));
      assert(text(expandedTree).includes('（双方共同排齐 3 批内）'), 'Wave 2: 展开取舍项共用部分共同批范围加注');
    }

    // 4. 同名资源编码消歧（OperationChain + BatchChain 资源筛选）与 PinActions 错误分支无死回调
    {
      const detState = hooks(), detCtx = createSandbox({ react: detState.React, stubs: { 'shared/session/query.js': defaultQueryStub } });
      const detMod = runFiles(detCtx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'WorkbenchPlanImpact.jsx', 'BatchContract.js', 'PointGanttModel.js', 'SegmentLaneModel.js', 'RunCandidateModel.js', 'RunOperationEffort.jsx', 'RunDecisionDetails.jsx'])('RunDecisionDetails.jsx');
      const m1 = '1'.repeat(48), m2 = '2'.repeat(48), o1 = '3'.repeat(48), s1 = '4'.repeat(48);
      const opData = detailsFixture('operations').data;
      opData.resource_business_codes = { [m1]: 'M1', [m2]: 'M2', [o1]: 'O1', [s1]: 'SUP1' };
      opData.filter_options.resources = [
        { kind: 'machine', ref: m1, label: '数控车床' },
        { kind: 'machine', ref: m2, label: '数控车床' },
      ];
      opData.items[0] = {
        ...opData.items[0],
        sequence: 1,
        process_label: '车削',
        piece_id: null,
        quantity: 3,
        before_state: { status: 'scheduled' },
        after_state: { status: 'scheduled' },
        start_delta_hours: 0,
        end_delta_hours: 0,
        constraints: {
          protected_at_admission: false,
          selected_retention_reason: null,
          reference_retention_reason: null,
          execution_state: 'unreported',
          data_quality: 'complete',
          known_completed_quantity: 0,
          remaining_quantity: 3,
          first_actual_start: null,
          confirmed_finish: null,
          reasons: [],
        },
        data_gaps: [],
        after: {
          row_ref: rowRef,
          source: 'internal',
          start: '2026-09-09T08:00:00',
          end: '2026-09-09T10:00:00',
          machine: { ref: m1, label: '数控车床' },
          operator: { ref: o1, label: '张工' },
          supplier: null,
          data_gaps: [],
          occupied_segments: [
            { role: 'actual', start: '2026-09-09T08:00:00', end: '2026-09-09T09:00:00', machine: { ref: m1, label: '数控车床' }, operator: { ref: o1, label: '张工' } },
            { role: 'planned', start: '2026-09-09T09:00:00', end: '2026-09-09T10:00:00', machine: { ref: m2, label: '数控车床' }, operator: { ref: o1, label: '张工' } },
          ],
        },
      };
      opData.items.push({
        ...clone(opData.items[0]),
        operation_ref: '5'.repeat(48),
        sequence: 2,
        process_label: '电镀',
        before: null,
        after: {
          row_ref: secondSegmentRef,
          source: 'external',
          start: '2026-09-09T10:00:00',
          end: '2026-09-10T10:00:00',
          machine: null,
          operator: null,
          supplier: { ref: s1, label: '华东外协' },
          data_gaps: [],
          occupied_segments: [],
        },
      });
      const chainText = text(expand(h(detMod.OperationChain, { data: opData, difference: false, onDrill() {} })));
      assert(chainText.includes('M1 · 数控车床') && chainText.includes('M2 · 数控车床'), 'Wave 2: OperationChain 同名设备与分段用 编码 · 名称 消歧');
      assert(chainText.includes('O1 · 张工') && chainText.includes('SUP1 · 华东外协'), 'Wave 2: OperationChain 人员与外协供应商带业务编码');
      // BatchList 错误态 PinActions 无死回调，stale=true 禁用行按钮
      const listData = detailsFixture('batches').data;
      listData.items[0] = {
        ...listData.items[0],
        part_no: 'P1',
        part_label: '零件',
        due_date: '2026-09-25',
        due_state: 'valid',
        due_issue: null,
        priority: 'normal',
        is_pinned: false,
        still_overdue: false,
        due_date_changed: false,
        attribution_kind: null,
        reason_code: null,
        operation_change_count: 1,
        operation_unknown_count: 0,
        delivery_comparable: true,
        finish_delta_hours: 0,
        after: {
          planned_finish: '2026-09-10T10:00:00',
          partial_planned_finish: null,
          delivery_source: 'planned',
          risk: 'on_time',
          delay_hours: null,
          operation_count: 1,
          scheduled_operation_count: 1,
          ordinary_unscheduled_operation_count: 0,
          deferred_operation_count: 0,
        },
      };
      const errListTree = expand(h(detMod.BatchList, {
        data: listData, difference: true, selectedRef: listData.items[0].batch_ref,
        onSelect() {}, onPinBatch() {}, onPinAndReplan() {}, pinBusy: false, stale: true,
        liveBatchState: { entries: new Map(), errors: new Set([listData.items[0].batch_ref]) },
      }));
      const errPinBtns = nodes(errListTree).filter(n => n.props && (n.props['data-decision-pin'] || n.props['data-decision-pin-replan']));
      assert(errPinBtns.length >= 2 && errPinBtns.every(n => n.props.disabled === true && n.props.onClick === undefined), 'Wave 2: PinActions 错误态禁用且无死 onClick 回调');
      const staleRowBtns = nodes(errListTree).filter(n => n.type === 'button' && n.props && n.props['aria-pressed'] !== undefined);
      assert(staleRowBtns.length >= 1 && staleRowBtns.every(n => n.props.disabled === true), 'Wave 2: BatchList 在 stale 期间禁用行点击');
    }

    // 5. 计算过程图 3 位精度与原值 title（选用真实连续小时类目标 min_tardiness）、无影响账单 aria-label、无死 data-sticky-key、策略卡 align-items: start
    {
      const controlled = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/unified_process_controlled.json'), 'utf8')).improvement;
      const tardinessObj = controlled.objectives.find(o => o.primary_metric_key === 'total_tardiness_hours');
      const tardinessFieldOrder = tardinessObj.score_fields.map(f => f.key);
      assert.deepEqual(tardinessFieldOrder, ['failed_ops', 'total_tardiness_hours', 'overdue_count', 'weighted_tardiness_hours', 'makespan_hours', 'changeover_count']);
      // 取首个有效、末次改善与最终三个分量已知的保存点。
      const precProgress = { ...clone(controlled.progress), points: clone(controlled.progress.points).filter(pt => [1, 7, 318].includes(pt.seq)) };
      assert.deepEqual(precProgress.points.map(pt => pt.flags), [['first_valid'], ['strict_improvement'], ['final']]);
      // 按 min_tardiness.score_fields 索引与 3 批规模构造自洽向量：[failed_ops, total_tardiness_hours, overdue_count, weighted_tardiness_hours, makespan_hours, changeover_count]
      const tardinessScores = [
        [0, 12.3456789, 2, 18.5, 16.0, 2],
        [0, 9.8765432, 1, 14.2, 15.0, 1],
        [0, 9.8765432, 1, 14.2, 15.0, 1],
      ];
      // 未安排工序为 0 的评分只属于完整评价范围：三个点都落在最终记录的 3 批全排齐范围。
      const completeScopeRef = controlled.progress.points.at(-1).scope_ref;
      assert.deepEqual([controlled.scopes[completeScopeRef].is_complete, controlled.scopes[completeScopeRef].complete_batch_count], [true, 3]);
      precProgress.points.forEach((pt, idx) => {
        pt.scope_ref = completeScopeRef;
        pt.search_objective = tardinessObj.name;
        pt.score = tardinessScores[idx];
        pt.primary_value = tardinessScores[idx][1];
      });
      const precState = hooks(), precCtx = createSandbox({ react: precState.React });
      const precChart = runFiles(precCtx, ['WorkbenchFormat.js', 'RunDecisionProcessChart.jsx'])('RunDecisionProcessChart.jsx');
      const precTree = precState.render(() => expand(precChart.Chart({
        progress: precProgress,
        objective: tardinessObj,
        scopes: controlled.scopes,
        consumedDecodes: controlled.budget.consumed_decodes,
        anchorSeq: controlled.candidate.first_found_seq,
        lastImprovementSeq: controlled.summary.last_improvement_seq,
      })));
      const summarySlot = nodes(precTree).find(n => n.props && n.props.className === 'rd-process-chart-summary');
      const strongs = nodes(summarySlot).filter(n => n.type === 'strong');
      assert(text(strongs[0]).includes('12.346') && strongs[0].props.title === '12.3456789', 'Wave 2: 过程图连续小时指标首值按 3 位精度显示且保留原值 title');
      assert(text(strongs[1]).includes('9.877') && strongs[1].props.title === '9.8765432', 'Wave 2: 过程图连续小时指标终值按 3 位精度显示且保留原值 title');
      const summaryText = text(summarySlot).replace(/\s+/g, ' ');
      assert(summaryText.includes('12.346 小时') && summaryText.includes('9.877 小时'), 'Wave 2: 过程图连续小时指标摘要带小时单位');
      const pointTitles = nodes(precTree).filter(n => n.type === 'circle').map(n => text(n).replace(/\s+/g, ''));
      assert(pointTitles[0].includes('观察值原数：12.3456789。') && pointTitles[1].includes('观察值原数：9.8765432。') && pointTitles[2].includes('观察值原数：9.8765432。'), 'Wave 2: 过程图悬停点与终点复用保留精确原值');
      // 纵轴窄域精度：真实改善只差百分之一小时（19.04 → 19.02）时，5 个纵轴刻度按需加小数位、文字互不相同；相差一微秒
      // （1 / 3600000000 小时）时值域余量下界兜住，刻度文字不超过 6 位小数。网格线与刻度文字共用同一组刻度值。
      const yAxisOf = values => {
        const progress = clone(precProgress);
        progress.points.forEach((pt, idx) => { pt.score[1] = values[idx]; pt.primary_value = values[idx]; });
        const tree = precState.render(() => expand(precChart.Chart({ progress, objective: tardinessObj, scopes: controlled.scopes, consumedDecodes: controlled.budget.consumed_decodes,
          anchorSeq: controlled.candidate.first_found_seq, lastImprovementSeq: controlled.summary.last_improvement_seq })));
        const spans = nodes(tree).find(n => n.props && n.props.className === 'rd-process-y-axis').children;
        const gridlines = nodes(tree).filter(n => n.props && n.props.className === 'rd-process-gridline');
        assert.equal(spans.length, gridlines.length);
        assert(spans.every((span, index) => Math.abs(parseFloat(span.props.style.top) - gridlines[index].props.y1 / 240 * 100) < 1e-9), '纵轴刻度文字与网格线落在同一组刻度值上');
        return spans.map(span => text(span));
      };
      assert.deepEqual(yAxisOf([19.04, 19.02, 19.02]), ['19.018', '19.024', '19.03', '19.036', '19.042'], '窄域刻度取 3 位小数后 5 个刻度互不相同');
      const microLabels = yAxisOf([19.04 + 1 / 3600000000, 19.04, 19.04]);
      assert.equal(new Set(microLabels).size, 5, '相差一微秒时 5 个纵轴刻度文字仍互不相同：' + microLabels.join(' / '));
      assert(microLabels.every(label => /^\d+(\.\d{1,6})?$/.test(label)), '相差一微秒时纵轴刻度不超过 6 位小数：' + microLabels.join(' / '));

      for (const fileName of ['RunDecisionDetails.jsx', 'RunDecisionPreparation.jsx', 'RunDecisionProcess.jsx', 'RunDecisionCompletion.jsx']) {
        const src = fs.readFileSync(path.join(app, fileName), 'utf8');
        assert(!src.includes('data-sticky-key'), 'Wave 2: ' + fileName + ' 不再包含无读者死属性 data-sticky-key');
        if (fileName === 'RunDecisionDetails.jsx') {
          assert(!src.includes('影响账单颜色档位'), 'Wave 2: RunDecisionDetails 移除覆盖可见标签的 aria-label="影响账单颜色档位"');
        }
        if (fileName === 'RunDecisionProcess.jsx' || fileName === 'RunDecisionCompletion.jsx') {
          assert(src.includes('data-wb-scroll-key'), 'Wave 2: ' + fileName + ' 保留导航读者所需的 data-wb-scroll-key');
        }
      }
      const css = fs.readFileSync(path.join(app, 'styles/34-run-result.css'), 'utf8');
      assert(/\.rd-candidate-grid\s*\{[^}]*align-items:\s*start/.test(css), 'Wave 2: .rd-candidate-grid 启用 align-items: start 避免卡片纵向联动拉长');
    }

    // 6. R2-B2 契约：双页签共享钉死资格、左栏筛选与顶栏刷新保锚稳态、跨视图差值主词与部分共同批括注
    {
      // 6a. 双页签共享钉死资格：交期与未排 -> 方案差异对已覆盖批次 0 次重复 /pin-actions；任一页签刷新升代后切回另一页同步反映新状态
      const shared = comparisonHarness();
      let livePinned = false;
      shared.net.decorateDetails = (section, value) => {
        if (section === 'batches') {
          const rows21 = make21Rows(value.data.items[0]);
          value.data.items = rows21.slice(0, 3);
          value.data.page = { number: 1, size: 20, total: 3, pages: 1, has_more: false };
        }
      };
      shared.net.liveBatches = replyLiveBatches(() => livePinned);
      const sp = shared.open({ run_ref: runRef, selected_candidate_ref: third, reference_candidate_ref: first, comparison_mode: 'candidates' });
      await sp.mounted.settle(); shared.answer(0); await sp.mounted.settle();
      assert.equal(shared.net.liveBatchQueries.length, 1, 'R2-B2: 交期页首开查 1 次 /pin-actions');
      // 切换到方案差异页签：同样 3 个批次均已在同代缓存中，0 次重复 /pin-actions
      const diffTab = sp.all().find(n => n.props && n.props.id === 'rd-tab-differences');
      sp.click(diffTab); await sp.mounted.settle();
      assert.equal(shared.net.liveBatchQueries.length, 1, 'R2-B2: 切到方案差异页签对已覆盖批次发 0 次重复 /pin-actions');
      // 在方案差异页点击刷新影响明细（模拟外部已钉死），统一升代后两页签同步更新为「解除钉死」
      livePinned = true;
      const diffPanel = () => sp.all().find(n => n.props && n.props['data-decision-panel'] === 'differences');
      const deliveryPanel = () => sp.all().find(n => n.props && n.props['data-decision-panel'] === 'delivery');
      const diffReloadBtn = sp.walk(diffPanel()).find(n => n.props && n.props['aria-label'] === '刷新影响明细');
      sp.click(diffReloadBtn); await sp.mounted.settle();
      assert.equal(shared.net.liveBatchQueries.length, 2, 'R2-B2: 方案差异页刷新推进共享代次重查 1 次 /pin-actions');
      assert.equal(sp.text(sp.walk(diffPanel()).find(n => n.props && n.props['data-decision-pin'] === b1)).trim(), '解除钉死', 'R2-B2: 方案差异页更新为解除钉死');
      // 切回交期与未排页签：立刻显示「解除钉死」且 0 次重复 /pin-actions
      const delivTab = sp.all().find(n => n.props && n.props.id === 'rd-tab-delivery');
      sp.click(delivTab); await sp.mounted.settle();
      assert.equal(shared.net.liveBatchQueries.length, 2, 'R2-B2: 切回交期页复用新代共享缓存发 0 次重复 /pin-actions');
      assert.equal(sp.text(sp.walk(deliveryPanel()).find(n => n.props && n.props['data-decision-pin'] === b1)).trim(), '解除钉死', 'R2-B2: 切回交期页同步显示解除钉死，不出现陈旧钉死按钮');
      sp.mounted.unmount();

      // 6b. 零调整下已解析锚点在左栏 change_kind 往返（all -> changed -> all）不卸载 <BatchChain>（0 次重发 /operations）；
      //     同窗顶栏 reload 后即使取消左栏批次读取，已解析锚点、右栏工序链与锚点钉死按钮仍保持可用
      const steady = comparisonHarness();
      steady.net.decorateDetails = (section, value, query) => {
        if (section === 'batches') {
          value.data.summary.operation_changes.changed_operation_count = { ...metric, value: 0, known_subtotal: 0, scope: 'full_admission', state: 'complete', member_unit: 'operation' };
          const rows21 = make21Rows(value.data.items[0]);
          value.data.items = query.change_kind === 'changed' ? [] : rows21.slice(0, 2);
          value.data.page = { number: 1, size: 20, total: value.data.items.length, pages: 1, has_more: false };
          value.data.selected_batch = query.selected_batch_ref ? rows21.find(r => r.batch_ref === query.selected_batch_ref) || null : null;
        }
      };
      steady.net.liveBatches = replyLiveBatches();
      const st = steady.open({ run_ref: runRef, selected_candidate_ref: third, reference_candidate_ref: first, comparison_mode: 'candidates', comparison_tab: 'differences' });
      await st.mounted.settle(); steady.answer(0); await st.mounted.settle();
      // 点击查看全部批次 -> 自动选中首行 b1 并打开右侧工序链
      const viewAllBtn = st.all().find(n => n.type === 'button' && st.text(n).trim() === '查看全部批次');
      st.click(viewAllBtn); await st.mounted.settle();
      const steadyOpCalls = () => steady.net.details.filter(c => c.section === 'operations');
      assert.equal(steadyOpCalls().length, 1, 'R2-B2: 零调整点查看全部批次后拉 1 次工序链');
      assert(st.all().some(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail' && st.text(n).includes('B-W2-01')));
      // 左栏变化类型切回 changed 再切回 all：右侧 <BatchChain> 保持挂载，0 次重复 /decision/operations
      const changeSelect = () => st.all().find(n => n.type === 'select' && n.props && n.props['aria-label'] === '影响明细变化类型');
      changeSelect().props.onChange({ target: { value: 'changed' } }); await st.mounted.settle();
      assert(st.all().some(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail' && st.text(n).includes('B-W2-01')), 'R2-B2: 左栏切回有明确变化不卸载已解析工序链');
      assert.equal(steadyOpCalls().length, 1, 'R2-B2: 左栏切回有明确变化 0 次重发 /decision/operations');
      changeSelect().props.onChange({ target: { value: 'all' } }); await st.mounted.settle();
      assert.equal(steadyOpCalls().length, 1, 'R2-B2: 左栏切回全部 0 次重发 /decision/operations');
      // 顶栏刷新：模拟左栏批次读取挂起并被用户取消，总览就绪后已解析锚点、右栏工序链与锚点钉死按钮仍可用
      steady.net.hold.add('batches');
      const topRefresh = st.all().find(n => n.props && n.props.id === 'rd-refresh');
      st.click(topRefresh); await st.mounted.settle(); steady.answer(1); await st.mounted.settle();
      const cancelBatchBtn = st.all().find(n => n.type === 'button' && st.text(n).trim() === '取消读取');
      assert(cancelBatchBtn, 'R2-B2: 左栏批次读取进行中提供取消按钮');
      st.click(cancelBatchBtn); await st.mounted.settle();
      const anchorChainAfterReload = st.all().find(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail');
      assert(anchorChainAfterReload && st.text(anchorChainAfterReload).includes('B-W2-01'), 'R2-B2: 顶栏刷新取消左栏读取后已解析锚点与右栏工序链仍可用');
      const anchorPinAfterTopReload = st.walk(anchorChainAfterReload).find(n => n.props && n.props['data-decision-pin'] === b1);
      assertPinAvailable(anchorPinAfterTopReload, 'R2-B2: 顶栏刷新取消左栏读取后锚点钉死按钮仍可用');
      st.mounted.unmount();

      // 6d. R3-B1 契约：右栏工序链刷新 & 工序导出 409 刷新推进共享钉死代次（左栏零重读）；
      //     21 批第 2 页左栏刷新不提前抢发 [anchor, b21]、回第 1 页一次查齐 [b1..b20]，左栏 paused 时右栏锚点仍可刷新钉死资格；
      //     零调整且无结案退出批时，选中 B-2 -> 切「有明确变化」-> 点空态「查看全部批次」保住 B-2 且 0 次额外 /decision/operations。
      {
        const r3 = comparisonHarness();
        let livePinned = false;
        r3.net.decorateDetails = (section, value, query) => {
          if (section === 'batches') {
            const pageNum = Number(query.page || 1);
            const rows21 = make21Rows(value.data.items[0]);
            value.data.items = pageNum === 2 ? rows21.slice(20) : rows21.slice(0, 20);
            value.data.page = { number: pageNum, size: 20, total: 21, pages: 2, has_more: pageNum === 1 };
            value.data.selected_batch = query.selected_batch_ref ? rows21.find(r => r.batch_ref === query.selected_batch_ref) || null : null;
          }
        };
        r3.net.liveBatches = replyLiveBatches(() => livePinned);
        r3.net.export = () => json(failure('snapshot_stale', '工序快照已变化，请刷新后重新核对。'), 409);
        const rp = r3.open({ run_ref: runRef, selected_candidate_ref: third, reference_candidate_ref: first, comparison_mode: 'candidates' });
        await rp.mounted.settle(); r3.answer(0); await rp.mounted.settle();
        const r3Batches = () => r3.net.details.filter(c => c.section === 'batches');
        const r3Ops = () => r3.net.details.filter(c => c.section === 'operations');
        assert.equal(r3Batches().length, 1);
        assert.equal(r3Ops().length, 1);
        assert.equal(r3.net.liveBatchQueries.length, 1);
        // 选中 B-W2-02，随后模拟外部已钉死 -> 点右栏「刷新选中批次工序链」：推 1 次 /pin-actions、更新左右栏按钮、左栏 /decision/batches 零重读
        rp.click(rp.all().find(n => n.type === 'button' && n.props && n.props['aria-label'] && n.props['aria-label'].includes('B-W2-02')));
        await rp.mounted.settle();
        assert.equal(r3Batches().length, 1);
        assert.equal(r3Ops().length, 2);
        livePinned = true;
        const rightRefreshBtn = rp.all().find(n => n.type === 'button' && n.props && n.props['aria-label'] === '刷新选中批次工序链');
        rp.click(rightRefreshBtn); await rp.mounted.settle();
        assert.equal(r3Batches().length, 1, 'R3-B1: 右栏刷新选中批次工序链不重读左栏 /decision/batches');
        assert.equal(r3Ops().length, 3, 'R3-B1: 右栏刷新重读 1 次 /decision/operations');
        assert.equal(r3.net.liveBatchQueries.length, 2, 'R3-B1: 右栏刷新推进 1 次共享 /pin-actions');
        const rightDetail = () => rp.all().find(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail');
        const leftRow = refVal => rp.all().find(n => n.type === 'tr' && n.props && n.props['data-decision-batch'] === refVal);
        const rightPinBtn = () => rp.walk(rightDetail()).find(n => n.props && n.props['data-decision-pin'] === b2);
        const leftPinBtn = () => rp.walk(leftRow(b2)).find(n => n.props && n.props['data-decision-pin'] === b2);
        assertPinAvailable(rightPinBtn(), 'R3-B1: 右栏刷新后工序链头部 PinActions 可用');
        assertPinAvailable(leftPinBtn(), 'R3-B1: 右栏刷新后左栏列表 PinActions 同步可用');
        assert.equal(rp.text(rightPinBtn()).trim(), '解除钉死', 'R3-B1: 右栏刷新后工序链头部更新为解除钉死');
        assert.equal(rp.text(leftPinBtn()).trim(), '解除钉死', 'R3-B1: 右栏刷新后左栏列表同步更新为解除钉死');
        // 工序导出遇 409 snapshot_stale 点「刷新后重新核对」：同样推进共享 /pin-actions 且左栏零重读
        livePinned = false;
        rp.click(rp.walk(rightDetail()).find(n => n.type === 'button' && rp.text(n).trim() === '导出工序变化'));
        await rp.mounted.settle();
        rp.click(rp.all().find(n => n.type === 'button' && rp.text(n).trim() === '下载 XLSX'));
        await rp.mounted.settle();
        const exportRefreshBtn = rp.all().find(n => n.type === 'button' && rp.text(n).trim() === '刷新后重新核对');
        assert(exportRefreshBtn, 'R3-B1: 工序导出 409 显示刷新后重新核对按钮');
        rp.click(exportRefreshBtn); await rp.mounted.settle();
        assert.equal(r3Batches().length, 1, 'R3-B1: 工序导出 409 刷新不重读左栏 /decision/batches');
        assert.equal(r3Ops().length, 4, 'R3-B1: 工序导出 409 刷新重读 1 次 /decision/operations');
        assert.equal(r3.net.liveBatchQueries.length, 3, 'R3-B1: 工序导出 409 刷新推进 1 次共享 /pin-actions');
        assertPinAvailable(rightPinBtn(), 'R3-B1: 工序导出 409 刷新后右栏 PinActions 恢复可用');
        assert.equal(rp.text(rightPinBtn()).trim(), '钉死', 'R3-B1: 工序导出 409 刷新后右栏更新为钉死');
        assert.equal(rp.text(leftPinBtn()).trim(), '钉死', 'R3-B1: 工序导出 409 刷新后左栏同步更新为钉死');
        // 翻到第 2 页 -> 挂起 /decision/batches -> 点左栏「刷新影响明细」：第 1 页返回前不抢发 [b2, b21] 或 [b2]，返回后仅发 1 次 [b1..b20]
        const nextBtn = rp.all().find(n => n.type === 'button' && n.props && n.props['aria-label'] === '当前交期与未排下一页');
        rp.click(nextBtn); await rp.mounted.settle();
        assert.equal(r3.net.liveBatchQueries.length, 4);
        assert.deepEqual(clone(r3.net.liveBatchQueries[3].batch_refs), [b21]);
        r3.net.hold.add('batches');
        rp.click(rp.all().find(n => n.type === 'button' && n.props && n.props['aria-label'] === '刷新影响明细'));
        await rp.mounted.settle();
        assert.equal(r3.net.liveBatchQueries.length, 4, 'R3-B1: 第 2 页点左栏刷新回第 1 页期间不提前抢发旧页 [b2, b21] 或单锚 [b2] 的 /pin-actions');
        r3.net.held.splice(0).forEach(fn => fn()); r3.net.hold.delete('batches');
        await rp.mounted.settle();
        assert.equal(r3.net.liveBatchQueries.length, 5, 'R3-B1: 第 1 页返回后仅发 1 次 /pin-actions');
        assert.deepEqual(clone(r3.net.liveBatchQueries[4].batch_refs), batchRefs21.slice(0, 20).sort(), 'R3-B1: 新代仅查第 1 页 20 批（含锚点 b2），零旧页 b21 泄漏且不拆包');
        assertPinAvailable(rightPinBtn(), 'R3-B1: 第 1 页查齐后右栏 PinActions 可用');
        // 左栏刷新挂起期间取消读取（paused=true）：不再等待列表，单独为右栏已解析锚点 b2 查 1 次 /pin-actions 并保持可用
        r3.net.hold.add('batches');
        rp.click(rp.all().find(n => n.type === 'button' && n.props && n.props['aria-label'] === '刷新影响明细'));
        await rp.mounted.settle();
        assert.equal(r3.net.liveBatchQueries.length, 5, 'R3-B1: 挂起未取消前不提前发 /pin-actions');
        rp.click(rp.all().find(n => n.type === 'button' && rp.text(n).trim() === '取消读取'));
        await rp.mounted.settle();
        assert.equal(r3.net.liveBatchQueries.length, 6, 'R3-B1: 左栏 paused 后为已解析锚点发起 1 次 /pin-actions');
        assert.deepEqual(clone(r3.net.liveBatchQueries[5].batch_refs), [b2], 'R3-B1: 左栏 paused 时仅查右栏锚点 b2');
        assertPinAvailable(rightPinBtn(), 'R3-B1: 左栏 paused 时右栏锚点 PinActions 正常可用');
        r3.net.held.splice(0).forEach(fn => fn()); r3.net.hold.delete('batches');
        rp.mounted.unmount();

        // 零调整且 closedOut === 0：选中 B-2 -> 切「有明确变化」-> 点空态「查看全部批次」，右栏保住 B-2 且 /decision/operations 保持 2 次（零额外重发）
        const keep = comparisonHarness();
        keep.net.decorateDetails = (section, value, query) => {
          if (section === 'batches') {
            value.data.summary.operation_changes.changed_operation_count = { ...metric, value: 0, known_subtotal: 0, scope: 'full_admission', state: 'complete', member_unit: 'operation' };
            value.data.summary.after.closed_out_batch_count = 0;
            const rows21 = make21Rows(value.data.items[0]);
            value.data.items = query.change_kind === 'changed' ? [] : rows21.slice(0, 2);
            value.data.page = { number: 1, size: 20, total: value.data.items.length, pages: 1, has_more: false };
            value.data.selected_batch = query.selected_batch_ref ? rows21.find(r => r.batch_ref === query.selected_batch_ref) || null : null;
          }
        };
        keep.net.liveBatches = replyLiveBatches();
        const kp = keep.open({ run_ref: runRef, selected_candidate_ref: third, reference_candidate_ref: first, comparison_mode: 'candidates', comparison_tab: 'differences' });
        await kp.mounted.settle(); keep.answer(0); await kp.mounted.settle();
        const keepOps = () => keep.net.details.filter(c => c.section === 'operations');
        // 首开无锚点空态 -> 点查看全部批次自动选 B-1（1 次 operations）
        kp.click(kp.all().find(n => n.type === 'button' && kp.text(n).trim() === '查看全部批次'));
        await kp.mounted.settle();
        assert.equal(keepOps().length, 1);
        // 点选 B-2（第 2 次 operations）
        kp.click(kp.all().find(n => n.type === 'button' && n.props && n.props['aria-label'] && n.props['aria-label'].includes('B-W2-02')));
        await kp.mounted.settle();
        assert.equal(keepOps().length, 2);
        assert.equal(keepOps().at(-1).query.batch_ref, b2);
        // 左栏切「有明确变化」进空态，右栏仍稳在 B-2
        kp.all().find(n => n.type === 'select' && n.props && n.props['aria-label'] === '影响明细变化类型').props.onChange({ target: { value: 'changed' } });
        await kp.mounted.settle();
        assert(kp.all().some(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail' && kp.text(n).includes('B-W2-02')), 'R3-B1: 切有明确变化空态时右栏仍稳在 B-2');
        assert.equal(keepOps().length, 2);
        // 点空态「查看全部批次」：保住右栏锚点 B-2，不跳回 B-1，零额外 /decision/operations
        kp.click(kp.all().find(n => n.type === 'button' && kp.text(n).trim() === '查看全部批次'));
        await kp.mounted.settle();
        assert(kp.all().some(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail' && kp.text(n).includes('B-W2-02')), 'R3-B1: 零调整无结案退出批时点空态查看全部批次保住右栏锚点 B-2');
        assert.equal(keepOps().length, 2, 'R3-B1: 保住右栏锚点 B-2，/decision/operations 保持 2 次零额外重发');
        const b2Row = kp.all().find(n => n.type === 'tr' && n.props && n.props['data-decision-batch'] === b2);
        assert(b2Row && b2Row.props['aria-selected'] === true, 'R3-B1: 查看全部批次恢复列表后 B-2 仍保持选中态');
        kp.mounted.unmount();

        // closedOut > 0 但新返回第 1 页不含结案行（如结案批在第 2 页），或左栏读取中点取消读取（paused）：
        // 点空态「查看全部批次」不提前抹空右栏锚点，读取中/取消/第 1 页无结案行均保住原右栏锚点 B-2 且 0 次额外 /decision/operations。
        const closedOffPage = comparisonHarness();
        closedOffPage.net.decorateDetails = (section, value, query) => {
          if (section === 'batches') {
            value.data.summary.operation_changes.changed_operation_count = { ...metric, value: 0, known_subtotal: 0, scope: 'full_admission', state: 'complete', member_unit: 'operation' };
            value.data.summary.after.closed_out_batch_count = 1;
            const rows21 = make21Rows(value.data.items[0]);
            rows21[20].after = { ...rows21[20].after, delivery_source: 'closed_out_actual' };
            const pageNum = Number(query.page || 1);
            value.data.items = query.change_kind === 'changed' ? [] : (pageNum === 2 ? rows21.slice(20) : rows21.slice(0, 20));
            value.data.page = { number: pageNum, size: 20, total: query.change_kind === 'changed' ? 0 : 21, pages: query.change_kind === 'changed' ? 1 : 2, has_more: query.change_kind !== 'changed' && pageNum === 1 };
            value.data.selected_batch = query.selected_batch_ref ? rows21.find(r => r.batch_ref === query.selected_batch_ref) || null : null;
          }
        };
        closedOffPage.net.liveBatches = replyLiveBatches();
        const cp = closedOffPage.open({ run_ref: runRef, selected_candidate_ref: third, reference_candidate_ref: first, comparison_mode: 'candidates', comparison_tab: 'differences', selected_batch_ref: b2 });
        await cp.mounted.settle(); closedOffPage.answer(0); await cp.mounted.settle();
        const cpOps = () => closedOffPage.net.details.filter(c => c.section === 'operations');
        assert.equal(cpOps().length, 1);
        assert(cp.all().some(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail' && cp.text(n).includes('B-W2-02')));
        // 挂起第 1 页返回：点击「查看全部批次」瞬间与读取中均不抹空右栏 B-2；点取消读取（paused）仍稳住 B-2 且 0 次额外 /operations
        closedOffPage.net.hold.add('batches');
        cp.click(cp.all().find(n => n.type === 'button' && cp.text(n).trim() === '查看全部批次'));
        await cp.mounted.settle();
        assert(cp.all().some(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail' && cp.text(n).includes('B-W2-02')), 'R3-B1: closedOut>0 点击查看全部批次读取期间不提前抹空右栏锚点 B-2');
        cp.click(cp.all().find(n => n.type === 'button' && cp.text(n).trim() === '取消读取'));
        await cp.mounted.settle();
        assert(cp.all().some(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail' && cp.text(n).includes('B-W2-02')), 'R3-B1: closedOut>0 点击查看全部批次后取消读取仍保住右栏锚点 B-2');
        assert.equal(cpOps().length, 1, 'R3-B1: 读取中取消不触发额外 /decision/operations');
        closedOffPage.net.held.splice(0).forEach(fn => fn()); closedOffPage.net.hold.delete('batches');
        // 切回有明确变化空态后再次点「查看全部批次」并让第 1 页（不含结案批，结案批在第 2 页）正常返回：仍保住原锚点 B-2 且 0 次额外 /operations
        cp.all().find(n => n.type === 'select' && n.props && n.props['aria-label'] === '影响明细变化类型').props.onChange({ target: { value: 'changed' } });
        await cp.mounted.settle();
        cp.click(cp.all().find(n => n.type === 'button' && cp.text(n).trim() === '查看全部批次'));
        await cp.mounted.settle();
        assert(cp.all().some(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail' && cp.text(n).includes('B-W2-02')), 'R3-B1: closedOut>0 但第 1 页不含结案行时保住原右栏锚点 B-2，不回落首行 B-1');
        assert.equal(cpOps().length, 1, 'R3-B1: closedOut>0 但第 1 页不含结案行时 0 次额外 /decision/operations');
        const cpB2Row = cp.all().find(n => n.type === 'tr' && n.props && n.props['data-decision-batch'] === b2);
        assert(cpB2Row && cpB2Row.props['aria-selected'] === true, 'R3-B1: 第 1 页无结案行时原锚点 B-2 在列表保持选中态');
        cp.mounted.unmount();

        // 6e. C4-1：跨页签选批与结案优先意图父级 Workspace 统一所有权契约
        const b3 = batchRefs21[2];
        const setupClosedOutWorkspace = ({ initialBatchRef = b2, deliveryOrder = [b2, b3], failDiffAll = () => false } = {}) => {
          const h = comparisonHarness();
          h.net.decorateDetails = (section, value, query) => {
            if (section === 'batches') {
              value.data.summary.operation_changes.changed_operation_count = { ...metric, value: 0, known_subtotal: 0, scope: 'full_admission', state: 'complete', member_unit: 'operation' };
              value.data.summary.after.closed_out_batch_count = 1;
              const rows = make21Rows(value.data.items[0]).slice(0, 3);
              rows[0].after = { ...rows[0].after, delivery_source: 'closed_out_actual' };
              const byRef = new Map(rows.map(r => [r.batch_ref, r]));
              const isDelivery = query.delivery_filter === 'attention';
              if (!isDelivery && query.change_kind === 'all' && failDiffAll()) throw new Error('diff-all-boom');
              value.data.items = isDelivery
                ? deliveryOrder.map(r => byRef.get(r))
                : (query.change_kind === 'changed' ? [] : [rows[1], rows[0], rows[2]]);
              value.data.page = { number: 1, size: 20, total: value.data.items.length, pages: 1, has_more: false };
              value.data.selected_batch = query.selected_batch_ref ? byRef.get(query.selected_batch_ref) || null : null;
            }
          };
          h.net.liveBatches = replyLiveBatches();
          const ctx = {
            run_ref: runRef, selected_candidate_ref: third, reference_candidate_ref: first,
            comparison_mode: 'candidates', comparison_tab: 'differences',
            ...(initialBatchRef ? { selected_batch_ref: initialBatchRef } : {}),
          };
          const ws = h.open(ctx);
          const diffPanel = () => ws.all().find(n => n.props && n.props['data-decision-panel'] === 'differences');
          const deliveryPanel = () => ws.all().find(n => n.props && n.props['data-decision-panel'] === 'delivery');
          const opsFor = refVal => h.net.details.filter(c => c.section === 'operations' && c.query.batch_ref === refVal);
          return { h, ws, diffPanel, deliveryPanel, opsFor };
        };
        // (1) 核心回归：differences 点查看全部批次 -> 切 delivery 显式选 B3 -> 切回 differences 放行响应 -> 仍保持 B3 且 0 次 B1 工序请求
        {
          const { h, ws, diffPanel, deliveryPanel, opsFor } = setupClosedOutWorkspace({ initialBatchRef: b2 });
          await ws.mounted.settle(); h.answer(0); await ws.mounted.settle();
          assert.equal(opsFor(b2).length, 1);
          h.net.hold.add('batches');
          ws.click(ws.walk(diffPanel()).find(n => n.type === 'button' && ws.text(n).trim() === '查看全部批次'));
          await ws.mounted.settle();
          assert.equal(h.net.held.length, 1, 'C4-1: differences 查看全部批次请求挂起在途');
          h.net.hold.delete('batches');
          ws.click(ws.all().find(n => n.props && n.props.id === 'rd-tab-delivery'));
          await ws.mounted.settle();
          ws.click(ws.walk(deliveryPanel()).find(n => n.type === 'button' && n.props && n.props['aria-label'] && n.props['aria-label'].includes('B-W2-03')));
          await ws.mounted.settle();
          assert.equal(opsFor(b3).length, 1, 'C4-1: delivery 显式点选 B3 提交新锚点');
          ws.click(ws.all().find(n => n.props && n.props.id === 'rd-tab-differences'));
          await ws.mounted.settle();
          h.net.held.splice(0).forEach(fn => fn());
          await ws.mounted.settle();
          const diffChain = ws.walk(diffPanel()).find(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail');
          assert(diffChain && ws.text(diffChain).includes('B-W2-03'), 'C4-1: 切回 differences 放行含结案批 B1 响应后仍保持 B3');
          const b3Row = ws.walk(diffPanel()).find(n => n.type === 'tr' && n.props && n.props['data-decision-batch'] === b3);
          assert(b3Row && b3Row.props['aria-selected'] === true, 'C4-1: differences 列表 B3 保持选中态');
          assert.equal(opsFor(b1).length, 0, 'C4-1: 跨页签选 B3 撤销待选意图，0 次 B1 工序请求');
          ws.mounted.unmount();
        }
        // (2) 仅切 delivery 浏览（未选批，delivery 被动 hydrate 既有锚点 B2）再切回 differences：同一差异查询仍完成结案优先意图，切到 B1
        {
          const { h, ws, diffPanel, opsFor } = setupClosedOutWorkspace({ initialBatchRef: b2 });
          await ws.mounted.settle(); h.answer(0); await ws.mounted.settle();
          h.net.hold.add('batches');
          ws.click(ws.walk(diffPanel()).find(n => n.type === 'button' && ws.text(n).trim() === '查看全部批次'));
          await ws.mounted.settle();
          h.net.hold.delete('batches');
          ws.click(ws.all().find(n => n.props && n.props.id === 'rd-tab-delivery'));
          await ws.mounted.settle();
          ws.click(ws.all().find(n => n.props && n.props.id === 'rd-tab-differences'));
          await ws.mounted.settle();
          h.net.held.splice(0).forEach(fn => fn());
          await ws.mounted.settle();
          const diffChain = ws.walk(diffPanel()).find(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail');
          assert(diffChain && ws.text(diffChain).includes('B-W2-01'), 'C4-1: 仅浏览 delivery 未选批再切回 differences，同一查询完成结案优先意图切至 B1');
          assert.equal(opsFor(b1).length, 1, 'C4-1: 完成结案优先意图后拉取 1 次 B1 工序链');
          assert.equal(opsFor(b1)[0].query.change_kind, 'all');
          assert.equal(opsFor(b1)[0].query.resource_ref, undefined);
          ws.mounted.unmount();
        }
        // (3) 无锚点时切 delivery 首屏自动选首行 B3 撤销挂起意图
        {
          const { h, ws, diffPanel, opsFor } = setupClosedOutWorkspace({ initialBatchRef: null, deliveryOrder: [b3, b2] });
          await ws.mounted.settle(); h.answer(0); await ws.mounted.settle();
          h.net.hold.add('batches');
          ws.click(ws.walk(diffPanel()).find(n => n.type === 'button' && ws.text(n).trim() === '查看全部批次'));
          await ws.mounted.settle();
          h.net.hold.delete('batches');
          ws.click(ws.all().find(n => n.props && n.props.id === 'rd-tab-delivery'));
          await ws.mounted.settle();
          assert.equal(opsFor(b3).length, 1, 'C4-1: 无锚点切 delivery 自动选首行 B3');
          ws.click(ws.all().find(n => n.props && n.props.id === 'rd-tab-differences'));
          await ws.mounted.settle();
          h.net.held.splice(0).forEach(fn => fn());
          await ws.mounted.settle();
          const diffChain = ws.walk(diffPanel()).find(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail');
          assert(diffChain && ws.text(diffChain).includes('B-W2-03'), 'C4-1: delivery 自动选首行 B3 已撤销结案意图，切回 differences 保持 B3');
          assert.equal(opsFor(b1).length, 0, 'C4-1: 无锚点 delivery 自动选首行撤销意图后 0 次 B1 工序请求');
          ws.mounted.unmount();
        }
        // (4) delivery 显式重选同一批 B2 亦撤销挂起意图
        {
          const { h, ws, diffPanel, deliveryPanel, opsFor } = setupClosedOutWorkspace({ initialBatchRef: b2 });
          await ws.mounted.settle(); h.answer(0); await ws.mounted.settle();
          h.net.hold.add('batches');
          ws.click(ws.walk(diffPanel()).find(n => n.type === 'button' && ws.text(n).trim() === '查看全部批次'));
          await ws.mounted.settle();
          h.net.hold.delete('batches');
          ws.click(ws.all().find(n => n.props && n.props.id === 'rd-tab-delivery'));
          await ws.mounted.settle();
          ws.click(ws.walk(deliveryPanel()).find(n => n.type === 'button' && n.props && n.props['aria-label'] && n.props['aria-label'].includes('B-W2-02')));
          await ws.mounted.settle();
          ws.click(ws.all().find(n => n.props && n.props.id === 'rd-tab-differences'));
          await ws.mounted.settle();
          h.net.held.splice(0).forEach(fn => fn());
          await ws.mounted.settle();
          const diffChain = ws.walk(diffPanel()).find(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail');
          assert(diffChain && ws.text(diffChain).includes('B-W2-02'), 'C4-1: delivery 重选同一批 B2 撤销结案意图，切回 differences 保持 B2');
          assert.equal(opsFor(b1).length, 0, 'C4-1: 重选同一批撤销意图后 0 次 B1 工序请求');
          ws.mounted.unmount();
        }
        // (5) differences 报错后重刷 / 顶栏刷新均撤销旧待选意图
        {
          let shouldFail = true;
          const { h, ws, diffPanel, opsFor } = setupClosedOutWorkspace({ initialBatchRef: b2, failDiffAll: () => shouldFail });
          await ws.mounted.settle(); h.answer(0); await ws.mounted.settle();
          ws.click(ws.walk(diffPanel()).find(n => n.type === 'button' && ws.text(n).trim() === '查看全部批次'));
          await ws.mounted.settle();
          shouldFail = false;
          ws.click(ws.walk(diffPanel()).find(n => n.type === 'button' && n.props && n.props['aria-label'] === '刷新影响明细'));
          await ws.mounted.settle();
          const diffChain = ws.walk(diffPanel()).find(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail');
          assert(diffChain && ws.text(diffChain).includes('B-W2-02'), 'C4-1: differences 报错后重刷不再消费旧结案意图，保持 B2');
          assert.equal(opsFor(b1).length, 0, 'C4-1: 报错撤销意图后 0 次 B1 工序请求');
          ws.mounted.unmount();
        }
        {
          const { h, ws, diffPanel, opsFor } = setupClosedOutWorkspace({ initialBatchRef: b2 });
          await ws.mounted.settle(); h.answer(0); await ws.mounted.settle();
          h.net.hold.add('batches');
          ws.click(ws.walk(diffPanel()).find(n => n.type === 'button' && ws.text(n).trim() === '查看全部批次'));
          await ws.mounted.settle();
          ws.click(ws.all().find(n => n.props && n.props.id === 'rd-refresh'));
          await ws.mounted.settle();
          h.net.hold.delete('batches');
          h.answer(1);
          await ws.mounted.settle();
          h.net.held.splice(0).forEach(fn => fn());
          await ws.mounted.settle();
          const diffChain = ws.walk(diffPanel()).find(n => n.type === 'section' && n.props && n.props.className === 'rd-batch-detail');
          assert(diffChain && ws.text(diffChain).includes('B-W2-02'), 'C4-1: 顶栏刷新撤销旧结案意图，保持 B2');
          assert.equal(opsFor(b1).length, 0, 'C4-1: 顶栏刷新撤销意图后 0 次 B1 工序请求');
          ws.mounted.unmount();
        }
      }

      // 6c. 跨视图差值主词（RunCandidateAnalysis）与部分共同排齐括注（DashboardCandidatePanels）
      const crossState = hooks(), crossCtx = createSandbox({ react: crossState.React });
      const crossRun = runFiles(crossCtx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'WorkbenchPlanImpact.jsx', 'RunCandidateModel.js', 'RunCandidateAnalysis.jsx', 'DashboardCandidatePanels.jsx']);
      const CandAnalysisMod = crossRun('RunCandidateAnalysis.jsx');
      const DashPanelsMod = crossRun('DashboardCandidatePanels.jsx');
      const baseAnalysis = {
        candidate_ref: third, batch_count: 2,
        baseline: { available: true, comparison_available: true, reason: null },
        operations: { operation_count: 2 },
        metrics: {
          overdue_count: { state: 'complete', value: 1, known_subtotal: 1, unknown_count: 0, total_count: 2, reason: null, due_eligible_count: 2, known_due_count: 2, unknown_due_count: 0, excluded_due_count: 0, invalid_due_count: 0, closed_out_batch_count: 0, completed_actual_batch_count: 0 },
          total_tardiness_hours: { state: 'complete', value: 4, known_subtotal: 4, unknown_count: 0, total_count: 2, reason: null, closed_out_batch_count: 0, completed_actual_batch_count: 0 },
          changed_operation_count: { state: 'complete', value: 0, known_subtotal: 0, unknown_count: 0, total_count: 2, reason: null },
          machine_change_count: { state: 'complete', value: 0, known_subtotal: 0, unknown_count: 0, total_count: 2, reason: null },
        },
        before_metrics: { overdue_count: { state: 'complete', value: 0, due_eligible_count: 2, known_due_count: 2, unknown_due_count: 0, excluded_due_count: 0, invalid_due_count: 0, closed_out_batch_count: 0, completed_actual_batch_count: 0 } },
        delivery_metric_deltas: {
          overdue_count: { state: 'different_coverage', value: null, direction: 'neutral', reason: { code: 'delivery_basis_changed', message: '交付依据或实绩时间不同' } },
          total_tardiness_hours: { state: 'different_coverage', value: null, direction: 'neutral', reason: null },
        },
      };
      const analysisTxt = text(expand(h(CandAnalysisMod.Overview, { data: baseAnalysis }))).replace(/\s+/g, '');
      assert(analysisTxt.includes('预计超期批次变化：比较范围不同·交付依据或实绩时间不同'), 'R2-B2: RunCandidateAnalysis 保留状态主词比较范围不同并拼原因');
      assert(analysisTxt.includes('总拖期（小时）变化：比较范围不同') && !analysisTxt.includes('总拖期（小时）变化：比较范围不同·'), 'R2-B2: RunCandidateAnalysis 无原因时仅写比较范围不同');
      const dashPartial = {
        baseline: { available: true },
        batch_refs: ['b1', 'b2', 'b3', 'b4', 'b5'],
        tradeoffs: {
          benefits: [{ metric_key: 'total_tardiness_hours', label: '总拖期', text: '总拖期减少 2 小时', scope: 'common_completed_batches', compared_batch_count: 3, sample_compared_batch_refs: [], supporting_refs: [] }],
          costs: [{ metric_key: 'overdue_count', label: '超期批次', text: '超期增加 1 批', scope: 'common_completed_batches', compared_batch_count: 5, sample_compared_batch_refs: [], supporting_refs: [] }],
          all_differences: [],
        },
      };
      const dashTradeoffTxt = text(expand(h(DashPanelsMod.Tradeoffs, { data: dashPartial }))).replace(/\s+/g, ' ');
      assert(dashTradeoffTxt.includes('总拖期减少 2 小时') && dashTradeoffTxt.includes('（双方共同排齐 3 批内）'), 'R2-B2: DashboardCandidatePanels 部分共同批收益附带括号说明');
      assert(!dashTradeoffTxt.includes('（双方共同排齐 5 批内）'), 'R2-B2: DashboardCandidatePanels 全量覆盖不重复加注');
    }

    // 7. P8 契约：五档筛选芯片替换下拉框 + 同分面 keep / 换分面清空不谎报 0 + 普通交期行换设备数 + A→B→A 切回不吞 + 过渡态推荐文案与已确认返回上下文
    {
      // 7a. RunDecisionDetails.Pane：无影响档位 <select>；点档位芯片在途保留同分面五档计数；改 delivery_filter 换分面在途清空计数不误显 0 批；普通交期行可比显换设备数、不可比不谎报 0。
      const p8State = hooks(), p8Waiting = [];
      const p8Ctx = createSandbox({
        react: p8State.React,
        stubs: {
          'RunDecisionAPI.js': { ...API, decisionDetails: (run, q, section) => new Promise(resolve => p8Waiting.push({ q: clone(q), section, resolve })) },
          'resource-contract.js': {},
        },
      });
      const p8Mod = runFiles(p8Ctx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'WorkbenchPlanImpact.jsx', 'shared/session/query.js', 'BatchContract.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunOperationEffort.jsx', 'RunDecisionDetails.jsx'])('RunDecisionDetails.jsx');
      const p8Props = { result: clone(summaryPayload), stale: false, section: 'delivery', query: {}, onQuery: v => { p8Props.query = v; }, ...detailPaneDefaults };
      let p8Tree;
      const p8Render = async () => { for (let i = 0; i < 3; i++) { p8Tree = p8State.render(() => expand(p8Mod.Pane(p8Props))); p8State.flush(); await turns(); } };
      await p8Render();
      assert(!nodes(p8Tree).some(n => n.type === 'label' && text(n).includes('影响档位') && nodes(n).some(c => c.type === 'select')), 'P8: 方案对比页退役影响档位 <select> 下拉框');
      const initStrip = nodes(p8Tree).find(n => n.props && n.props.className === 'wb-impact-summary');
      assert(initStrip && !text(initStrip).includes('0 批'), 'P8: 首次读取到达前汇总条不误显 0 批');
      const p8First = detailsFixture('batches', p8Waiting[0].q);
      p8First.data.impact_summary = { red: 2, orange: 1, yellow: 3, green: 4, neutral: 0 };
      p8First.data.items[0] = { ...p8First.data.items[0], color_tier: 'yellow', machine_change_count: 2, operation_changes_state: 'complete' };
      p8Waiting[0].resolve(p8First);
      await p8Render();
      assert(text(nodes(p8Tree).find(n => n.props && n.props.className === 'wb-impact-summary')).includes('新增超期 2 批'), 'P8: 渲染后端交付的五档计数');
      const mcBadge = nodes(p8Tree).find(n => n.props && n.props['data-impact-machine-changes']);
      assert(mcBadge && text(mcBadge) === '换设备 2 道' && mcBadge.props.className === 'rd-badge', 'P8/A5/B7: 直接消费可空 machine_change_count 并仅挂共享 .rd-badge');
      // A5：后端对不可比行直接返回 machine_change_count: null，可比零换设备返回 0；前端均不渲染「换设备」噪音徽章，也不保留前端二次门槛。
      for (const value of [null, 0]) {
        const hiddenData = clone(p8First.data);
        hiddenData.items[0].machine_change_count = value;
        const hiddenTree = expand(h(p8Mod.BatchList, { data: hiddenData, difference: false, selectedRef: null, onSelect() {}, onPinBatch() {}, onPinAndReplan() {}, pinBusy: false, stale: false, liveBatchState: { entries: new Map(), errors: new Set() } }));
        assert(!nodes(hiddenTree).some(n => n.props && n.props['data-impact-machine-changes']) && !text(hiddenTree).includes('换设备 0 道') && !text(hiddenTree).includes('换设备 2 道'),
          'P8/A5: machine_change_count=' + String(value) + ' 不渲染换设备徽章');
      }
      // 值班台逐批表不再以 delivery_comparable 吞掉合法 machine_change_count，且 machine_change_count: null 不渲染徽章。
      {
        const dashState = hooks(), dashCtx = createSandbox({ react: dashState.React });
        const dashRun = runFiles(dashCtx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'WorkbenchPlanImpact.jsx', 'DashboardCandidatePanels.jsx']);
        const DashMod = dashRun('DashboardCandidatePanels.jsx');
        const PlanImpactMod = dashRun('WorkbenchPlanImpact.jsx');
        assert.equal(PlanImpactMod.default, undefined, 'P8/B7: WorkbenchPlanImpact 移除冗余 default 导出');
        const side = { completion_state: 'complete', planned_finish: '2026-10-11T10:00:00', partial_planned_finish: null, scheduled_operation_count: 2, unscheduled_operation_count: 0, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, risk: 'on_time', delay_hours: 0, due_date: '2026-10-12', due_state: 'specified', due_issue: null, delivery_source: 'planned', priority: 'urgent' };
        const dashTree = expand(h(DashMod.Batches, {
          data: {
            baseline: { available: true },
            summary: { before: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, after: { closed_out_batch_count: 0, completed_actual_batch_count: 0 } },
            batches: [
              { batch_ref: '1'.repeat(48), batch_id: 'B-MC', part_label: '件1', color_tier: 'yellow', before: side, after: side, delay_delta_hours: null, delivery_comparable: false, machine_change_count: 3, is_pinned: true, still_overdue: false, due_date_changed: false, attribution_kind: 'plan_difference', reason_code: null },
              { batch_ref: '2'.repeat(48), batch_id: 'B-NULL', part_label: '件2', color_tier: 'neutral', before: side, after: side, delay_delta_hours: null, delivery_comparable: true, machine_change_count: null, is_pinned: false, still_overdue: false, due_date_changed: false, attribution_kind: null, reason_code: null },
            ],
          },
          selected: null,
          onSelect() {},
        }));
        const bMcRow = nodes(dashTree).find(n => n.props && n.props['data-comparison-batch'] === '1'.repeat(48));
        const bNullRow = nodes(dashTree).find(n => n.props && n.props['data-comparison-batch'] === '2'.repeat(48));
        assert(text(bMcRow).includes('换设备 3 道'), 'P8/A5: 值班台直接消费 machine_change_count，不受 delivery_comparable=false 误拦');
        assert(!text(bNullRow).includes('换设备'), 'P8/A5: 值班台 machine_change_count=null 不展示换设备徽章');
        assert(!nodes(bMcRow).some(n => n.props && typeof n.props.className === 'string' && /\b(rd-rush|rd-pinned|rd-overdue|rd-due-changed|rd-attribution|rd-reason|rd-machine-changes)\b/.test(n.props.className)),
          'P8/B7: ImpactBadges 已剥离 7 个无消费者纯装饰类名');
      }
      // 仅切换单个档位芯片（all -> red）：同分面身份不变，读取在途保留五档计数（含 新增超期 2 批）
      const redChip = nodes(p8Tree).find(n => n.type === 'button' && n.props && n.props['data-color-tier'] === 'red');
      redChip.props.onClick();
      await p8Render();
      const p8BatchReads = p8Waiting.filter(item => item.section === 'batches');
      assert.equal(p8BatchReads.length, 2);
      assert.equal(p8BatchReads[1].q.color_tier, 'red');
      const keepStrip = nodes(p8Tree).find(n => n.props && n.props.className === 'wb-impact-summary');
      assert(text(keepStrip).includes('新增超期 2 批'), 'P8: 仅切换档位在途通过 useQuery.keep 保留同分面五档计数');
      // 改 delivery_filter 换分面身份：新计数到达前清掉旧计数且不误显 0 批
      p8Props.query = { ...p8Props.query, delivery_filter: 'overdue' };
      await p8Render();
      const switchedStrip = nodes(p8Tree).find(n => n.props && n.props.className === 'wb-impact-summary');
      assert(!text(switchedStrip).includes('新增超期 2 批') && !text(switchedStrip).includes('0 批'), 'P8: 改筛选换分面身份后新计数到达前不保留旧数也不误显 0 批');
      p8State.unmount();

      // 7b. A→B→A 切回不吞 + 控件即时跟随最新 query 意图 + 过渡态推荐文案 + 返回上下文仅发布已确认范围
      const abaState = hooks(), abaPending = [], abaSnapshots = [];
      const abaCtx = createSandbox({
        react: abaState.React,
        stubs: {
          'WorkbenchPageContext.jsx': { useSnapshot: (val, active) => abaSnapshots.push({ val: clone(val), active: Boolean(active) }) },
          'RunDecisionAPI.js': { ...API, decisionSummary: (_r, q) => new Promise(resolve => abaPending.push({ q: clone(q), resolve })) },
          'RunDecisionDetails.jsx': { Pane: 'detail-pane' },
        },
      });
      const abaComp = runFiles(abaCtx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'RunDecisionMetrics.jsx', 'RunDecisionRecommendation.jsx', 'shared/session/query.js', 'RunDecisionComparison.jsx'])('RunDecisionComparison.jsx');
      let abaTree;
      const abaRender = async () => {
        for (let i = 0; i < 3; i++) {
          abaTree = abaState.render(() => expand(abaComp.Workspace({ ...workspaceDefaults, initialContext: { run_ref: runRef }, runHistoryReturn, onNavigate() {}, renderAdoption: () => null })));
          abaState.flush(); await turns();
        }
      };
      await abaRender();
      assert.equal(abaPending.length, 1);
      const mkSummary = (selRef, { official = false, attribution = 'plan_difference' } = {}) => {
        const res = clone(summaryPayload);
        res.data.scope = {
          ...comparisonScope({ selected_candidate_ref: selRef, ...(official ? { comparison_mode: 'admission_official', reference_candidate_ref: undefined } : {}) }),
          resource_refs: { machine: [], operator: [] }, batch_count: 1, operation_count: 1,
        };
        res.data.baseline = official
          ? { kind: 'admission_official', candidate_ref: null, baseline_ref: 'e'.repeat(48), version: 2, label: '正式计划第 2 版', state: 'available', source_candidate_ref: null }
          : { ...res.data.baseline, candidate_ref: res.data.scope.reference.candidate_ref };
        res.data.reference_attributions = {
          admission_official: attribution,
          [first]: selRef === first ? null : attribution,
          [recommended]: selRef === recommended ? null : attribution,
          [third]: selRef === third ? null : attribution,
        };
        return bindRecommendationScope(res);
      };
      abaPending[0].resolve(mkSummary(third, { official: true, attribution: 'site_deviation' }));
      await abaRender();
      assert.equal(abaSnapshots.at(-1).active, true, 'P8: 已确认结果发布返回上下文');
      const refOptions = () => {
        const sel = nodes(abaTree).find(n => n.type === 'select' && n.props && n.props['aria-label'] === '候选比较基准');
        return nodes(sel).filter(n => n.type === 'option').map(n => ({ value: n.props.value, text: text(n) }));
      };
      assert(refOptions().find(o => o.value === 'admission_official').text === '正式计划第 2 版（现场偏差）', 'A4: 已确认结果展示正式版标签与归因后缀');
      assert(refOptions().find(o => o.value === first).text.includes('（现场偏差）'), 'A4: 已确认结果展示候选对照归因后缀');
      // A(third) -> B(first) 在途：卡片不被 disabled 锁死、选中态跟随最新意图 B、撤下旧 referenceOptionSuffix/tradeoffs/Differences、保固定容器与主理由
      const cardBtn = ref => nodes(nodes(abaTree).find(n => n.props && n.props['data-decision-candidate'] === ref)).find(n => n.props && n.props.className === 'rd-candidate-choice');
      cardBtn(first).props.onClick();
      await abaRender();
      assert.equal(abaPending.length, 2);
      assert.equal(abaPending[1].q.selected_candidate_ref, first);
      assert.equal(cardBtn(first).props['aria-pressed'], true, 'P8: 过渡期候选卡片选中态跟随最新意图 B');
      assert.equal(cardBtn(third).props.disabled, false, 'P8: 过渡期候选卡片不因 loading 锁死，允许立即切回 A');
      assert.equal(abaSnapshots.at(-1).active, false, 'P8: 过渡态不发布未确认返回上下文');
      assert.equal(refOptions().find(o => o.value === 'admission_official').text, '相对正式计划', 'A4: 过渡态正式版选项退回通用标签且不拼旧归因后缀');
      assert(!refOptions().some(o => o.text.includes('现场偏差') || o.text.includes('方案差')), 'A4: 过渡态下拉选项不拼旧 referenceOptionSuffix');
      const recNode = () => nodes(abaTree).find(n => n.props && n.props['aria-label'] === '推荐方案与推荐理由');
      assert(text(nodes(recNode()).find(n => n.props && n.props.className === 'rd-recommend-cause')).includes(data.selection_basis.explanation.headline), 'P8: 过渡态保留固定推荐理由');
      assert(nodes(recNode()).some(n => n.type === 'details' && n.props && n.props.className === 'rd-recommend-evidence'), 'A4: 过渡态保留推荐详情容器不卸载');
      assert(!nodes(recNode()).some(n => n.props && n.props.className === 'rd-tradeoffs'), 'A4: 过渡态推荐详情隐藏旧 tradeoffs');
      assert(!nodes(recNode()).some(n => n.props && typeof n.props.className === 'string' && n.props.className.includes('rd-recommend-differences')), 'A4: 过渡态推荐详情隐藏旧差值表');
      assert(!text(recNode()).includes('双方工序都已排齐'), 'A4: 过渡态推荐详情隐藏旧共同批提示');
      assert(text(recNode()).includes('正在读取对照'), 'P8: 过渡态基准相关差值明标「正在读取对照」');
      // B 仍在途时立即切回 A(third)：绝不被旧 data.scope.selected_candidate_ref === third 吞掉！
      cardBtn(third).props.onClick();
      await abaRender();
      assert.equal(abaPending.length, 3, 'P8: A→B→A 切回必须发起回到 A 的新读取，绝不吞掉');
      assert.equal(abaPending[2].q.selected_candidate_ref, third);
      assert.equal(cardBtn(third).props['aria-pressed'], true, 'P8: 切回 A 后选中态立即回到 A');
      // 晚到的 B 返回必须被忽略，仍保持过渡态且不泄漏 B 的归因/差值
      abaPending[1].resolve(mkSummary(first, { official: false, attribution: 'plan_difference' }));
      await abaRender();
      assert.equal(cardBtn(third).props['aria-pressed'], true, 'A4: 晚到 B 被忽略，选中态保持最新意图 A');
      assert.equal(abaSnapshots.at(-1).active, false, 'A4: 晚到 B 被忽略，不提前发布返回上下文');
      assert(!nodes(recNode()).some(n => n.props && n.props.className === 'rd-tradeoffs'), 'A4: 晚到 B 被忽略，仍隐藏 tradeoffs');
      assert(!refOptions().some(o => o.text.includes('方案差') || o.text.includes('现场偏差')), 'A4: 晚到 B 被忽略，不泄漏 B 的归因后缀');
      // 最新 A 结果到位后，归因后缀、tradeoffs、差值表与返回上下文同批恢复
      abaPending[2].resolve(mkSummary(third, { official: true, attribution: 'plan_difference' }));
      await abaRender();
      assert.equal(abaSnapshots.at(-1).active, true, 'A4: 最新 A 到位后恢复发布返回上下文');
      assert.equal(refOptions().find(o => o.value === 'admission_official').text, '正式计划第 2 版（方案差）', 'A4: 最新结果到位后正式版标签与归因后缀同批恢复');
      assert(refOptions().find(o => o.value === first).text.includes('（方案差）'), 'A4: 最新结果到位后候选归因后缀同批恢复');
      assert(nodes(recNode()).some(n => n.props && n.props.className === 'rd-tradeoffs'), 'A4: 最新结果到位后 tradeoffs 同批恢复');
      assert(nodes(recNode()).some(n => n.props && typeof n.props.className === 'string' && n.props.className.includes('rd-recommend-differences')), 'A4: 最新结果到位后差值表同批恢复');
      assert(text(recNode()).includes('双方工序都已排齐'), 'A4: 最新结果到位后共同批提示同批恢复');
      abaState.unmount();
    }
    // B1-Sched UX Perfection: 指标表按 common 分层（主表 + 可折叠「更多指标」）、partial 横幅按 has_window_truncation 条件展示调期按钮、外协/零工时点展示保真。
    {
      const detailsTree = expand(h(D.Details, { data, selectedRef: third }));
      const coreTable = nodes(detailsTree).find(n => n.type === 'table' && n.props['aria-label'] === '全部候选核心指标比较');
      const moreDetails = nodes(detailsTree).find(n => n.type === 'details' && n.props['data-rd-more-metrics']);
      const coreKeys = nodes(coreTable).filter(n => n.props && n.props['data-metric-key']).map(n => n.props['data-metric-key']);
      const moreKeys = nodes(moreDetails).filter(n => n.props && n.props['data-metric-key']).map(n => n.props['data-metric-key']);
      assert.deepStrictEqual(coreKeys, data.metric_definitions.filter(d => d.common !== false).map(d => d.key), 'B1-Sched: 主指标表仅展示 common !== false 指标');
      assert.deepStrictEqual(moreKeys, data.metric_definitions.filter(d => d.common === false).map(d => d.key), 'B1-Sched: 更多指标折叠区承接 common === false 指标');
      assert(text(moreDetails).replace(/\s+/g, '').includes('更多指标·' + moreKeys.length + '项'), 'B1-Sched: 折叠标题展示更多指标数量');

      const DetailsMod = getBaseMod('RunDecisionDetails.jsx');
      const extWithSupplier = expand(h(DetailsMod.Arrangement, {
        row: { source: 'external', start: range_start, end: range_end, supplier: { ref: 'a'.repeat(48), label: '华东热处理' }, machine: null, operator: null, duration_seconds: 3600, data_gaps: [] },
        absent: false, state: { status: 'scheduled' }, codes: {},
      }));
      assert(text(extWithSupplier).includes('外协供应商：华东热处理') && !text(extWithSupplier).includes('设备：未记录'), 'B1-Sched: 外协工序显示供应商而不误报设备/人员未记录');
      const extNoSupplier = expand(h(DetailsMod.Arrangement, {
        row: { source: 'external', start: range_start, end: range_end, supplier: null, machine: null, operator: null, duration_seconds: 3600, data_gaps: [] },
        absent: false, state: { status: 'scheduled' }, codes: {},
      }));
      assert(text(extNoSupplier).includes('未指定外协供应商') && !text(extNoSupplier).includes('设备：未记录'), 'B1-Sched: 缺供应商的外协工序按共同执行主体说法显示未指定外协供应商');
      const zeroPoint = expand(h(DetailsMod.Arrangement, {
        row: { source: 'internal', start: range_start, end: range_start, machine: { ref: 'b'.repeat(48), label: '车床' }, operator: { ref: 'c'.repeat(48), label: '张三' }, duration_seconds: 0, occupied_segments: [], data_gaps: [] },
        absent: false, state: { status: 'scheduled' }, codes: {},
      }));
      assert(text(zeroPoint).includes('零工时工序'), 'B1-Sched: duration_seconds===0 明确标注零工时工序');

      // PartialReasonBanner：仅在选中 partial 候选且 has_window_truncation === true 时渲染「调整结束日期重新排产」按钮，直接消费归档 replan_input。
      for (const [hasTruncation, expectedBtn] of [[true, true], [false, false]]) {
        const partialPayload = clone(summaryPayload);
        const replanInput = {
          batch_refs: ['b'.repeat(48)],
          start_date: '2026-11-01',
          end_date: '2026-11-07',
          ready_check: true,
          material_strategy: 'stage',
          missing_resource_policy: 'auto_assign',
          completed_policy: 'preserve_actuals',
          hold_window: null,
          search_depth_tier: 'deep',
        };
        partialPayload.data.replan_input = replanInput;
        const target = partialPayload.data.candidates.find(c => c.candidate_ref === third);
        target.status = 'partial';
        target.unplanned_reason_summary = {
          has_window_truncation: hasTruncation,
          items: [{ code: hasTruncation ? 'schedule_window_exceeded' : 'fixed_successor_deadline_exceeded', label: hasTruncation ? '超出排产结束日期' : '受固定后道约束无法排入', operation_count: 2 }],
        };
        const navs = [], pState = hooks();
        const pCtx = createSandbox({
          react: pState.React,
          stubs: {
            'WorkbenchPageContext.jsx': { useSnapshot: () => {} },
            'RunDecisionAPI.js': { ...API, decisionSummary: async () => partialPayload },
            'RunDecisionDetails.jsx': { Pane: 'detail-pane' },
          },
        });
        const pComp = runFiles(pCtx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'RunDecisionMetrics.jsx', 'RunDecisionRecommendation.jsx', 'shared/session/query.js', 'RunDecisionComparison.jsx'])('RunDecisionComparison.jsx');
        let pTree;
        for (let i = 0; i < 3; i++) {
          pTree = pState.render(() => expand(pComp.Workspace({ ...workspaceDefaults, initialContext: { run_ref: runRef, candidate_ref: third }, onNavigate: (v, c) => navs.push({ v, c }) })));
          pState.flush(); await turns();
        }
        const banner = nodes(pTree).find(n => n.props && n.props['data-partial-reason-banner']);
        assert(banner, 'B1-Sched: partial 候选展示未排原因横幅');
        const adjustBtn = nodes(banner).find(n => n.props && n.props['data-adjust-end-date']);
        assert.equal(Boolean(adjustBtn), expectedBtn, 'B1-Sched: 仅 has_window_truncation 时渲染调整结束日期按钮');
        if (adjustBtn) {
          assert.equal(adjustBtn.props.disabled, false, 'B1-Sched: liveSelected 与 liveData.replan_input 就绪时可点击');
          adjustBtn.props.onClick();
          assert.equal(navs.at(-1).v, 'run');
          assert.deepEqual(
            Object.fromEntries(Object.entries(navs.at(-1).c).filter(([k]) => k !== 'return_to')),
            replanInput,
            'B1-Sched: 改期重排完整透传后端归档 replan_input'
          );
          assert.equal(navs.at(-1).c.return_to.view, 'analysis');
        }
        pState.unmount();
      }
      // R2 B2：读回过渡态（stale：read.result 为 null、仅留 read.shown）时，改期重排按钮保持禁用且不触发导航。
      {
        const stalePayload = clone(summaryPayload);
        stalePayload.data.replan_input = { batch_refs: ['b'.repeat(48)], start_date: '2026-11-01', end_date: '2026-11-07' };
        const staleTarget = stalePayload.data.candidates.find(c => c.candidate_ref === third);
        staleTarget.status = 'partial';
        staleTarget.unplanned_reason_summary = {
          has_window_truncation: true,
          items: [{ code: 'schedule_window_exceeded', label: '超出排产结束日期', operation_count: 1 }],
        };
        const staleNavs = [], sState = hooks();
        const sCtx = createSandbox({
          react: sState.React,
          stubs: {
            'WorkbenchPageContext.jsx': { useSnapshot: () => {} },
            // 方案对比摘要（keep 为排产编号）停在过渡展示态；完整指标、采用记录等子读取在本场景不发起。
            'shared/session/query.js': {
              useQuery: (load, deps, { keep } = {}) => keep === runRef
                ? { result: null, shown: stalePayload, loading: true, error: null, reload: () => {} }
                : { result: null, shown: null, loading: false, error: null, reload: () => {} },
            },
            'RunDecisionDetails.jsx': { Pane: 'detail-pane' },
          },
        });
        const sComp = runFiles(sCtx, ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'RunDecisionMetrics.jsx', 'RunDecisionRecommendation.jsx', 'RunDecisionComparison.jsx'])('RunDecisionComparison.jsx');
        const sTree = sState.render(() => expand(sComp.Workspace({ ...workspaceDefaults, initialContext: { run_ref: runRef, candidate_ref: third }, onNavigate: (v, c) => staleNavs.push({ v, c }) })));
        const staleBtn = nodes(sTree).find(n => n.props && n.props['data-adjust-end-date']);
        assert(staleBtn && staleBtn.props.disabled === true, 'R2 B2: 过渡展示态（!liveSelected）改期重排按钮必须禁用');
        staleBtn.props.onClick();
        assert.equal(staleNavs.length, 0, 'R2 B2: 过渡展示态点击改期重排按钮不得触发导航');
        sState.unmount();
      }
    }
  }
  console.log('decision comparison contract: unified candidates/formal scope, business-objective recommendation/completion, unified process read/export, single-leaf paging/export, decode-sequence curve segments, cancellation and original-viewer gantt return passed');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
