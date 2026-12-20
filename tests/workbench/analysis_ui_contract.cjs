'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const { routeFetch, file, browser, loadTransport } = require('./route_fetch.cjs');
const root = path.resolve(__dirname, '../..'), app = path.join(root, 'frontend/workbench/app');
const h = (type, props, ...children) => ({ type, props: props || {}, children: children.flat(Infinity).filter(x => x !== null && x !== false && x !== undefined) });
const react = { createElement: h, Fragment: 'fragment', createContext: () => ({}), useRef: value => ({ current: value }), useMemo: fn => fn(), useEffect: () => {}, useLayoutEffect: () => {}, useId: () => 'counts', useState: value => [typeof value === 'function' ? value() : value, () => {}] };
const controlMocks = { Button: 'button', Issues: 'issues', Pager: 'pager', EmptyState: 'empty-state', ErrorBox: 'error-box' };
let masterQueryState = { loading: false, error: null, result: null, shown: null };
const window = {
  __wbStubs: {
    'ResourceControls.jsx': controlMocks,
    'DashboardTimelineModel.js': { timeLabel: String },
    'DashboardTimeline.jsx': { default: 'dashboard-timeline' },
    'DashboardAnalysisAPI.js': { read: async () => null, isMachineTask: () => false },
    'shared/session/query.js': { useQuery: () => masterQueryState },
    'WorkbenchPageContext.jsx': { useSnapshot: () => {}, usePageLocate: () => ({ unlockSidebar() {} }) },
    'MasterOverviewAPI.js': {},
    'shared/network/transport.js': { saveBlob: () => {} },
    'WorkbenchReferences.jsx': { WorkbenchReference: 'reference', default: { WorkbenchReference: 'reference' } },
    'WorkbenchDetailPanel.jsx': 'detail-panel',
  },
};
const allCompileNames = [
  'WorkbenchTerms.js', 'WorkbenchFormat.js', 'WorkbenchPlanImpact.jsx',
  'ResourceControls.jsx', 'DashboardContract.js', 'DashboardEvidence.jsx', 'DashboardPanels.jsx', 'DashboardHistory.jsx',
  'MasterOverviewContract.js', 'MasterOverviewTable.jsx', 'MasterOverviewDetail.jsx', 'MasterOverviewWorkspace.jsx',
  'DashboardAnalysisPanels.jsx', 'DashboardCandidatePanels.jsx',
  'FieldContract.js', 'PointContract.js', 'PointGanttModel.js', 'PlanGanttModel.js', 'GanttPresentation.js', 'DashboardTimelineModel.js',
  'PointGantt.jsx', 'GanttPresentationUI.jsx', 'DashboardTimeline.jsx',
  'MasterOverviewAPI.js',
];
const compiledMap = new Map(
  compile({
    sources: allCompileNames.map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })),
    check_combined: false,
  }).outputs.map(out => [out.path, out.code])
);
// 值班台来源依据的按项词表与数值格式取自全站词表和 WorkbenchFormat。
const uiContext = vm.createContext({ React: react, window, Date });
for (const name of ['WorkbenchFormat.js', 'WorkbenchTerms.js']) vm.runInContext(compiledMap.get(name), uiContext, { filename: path.join(app, name) });
const names = ['ResourceControls.jsx', 'WorkbenchPlanImpact.jsx', 'DashboardContract.js', 'DashboardEvidence.jsx', 'DashboardPanels.jsx', 'DashboardCandidatePanels.jsx', 'DashboardAnalysisPanels.jsx', 'MasterOverviewContract.js', 'MasterOverviewTable.jsx', 'MasterOverviewDetail.jsx', 'MasterOverviewWorkspace.jsx'];
for (const name of names) {
  const mod = vm.runInContext(compiledMap.get(name), uiContext, { filename: path.join(app, name) });
  if (name === 'ResourceControls.jsx') {
    controlMocks.MetricValue = mod.MetricValue;
    window.__wbRuntime.setStub('ResourceControls.jsx', controlMocks);
  }
}
const DashboardPanels = window.__wbRuntime.getModule('DashboardPanels.jsx');
const UIAnalysisPanels = window.__wbRuntime.getModule('DashboardAnalysisPanels.jsx');
const APSMasterOverviewContract = window.__wbRuntime.getModule('MasterOverviewContract.js');
const { MasterOverviewWorkspace } = window.__wbRuntime.getModule('MasterOverviewWorkspace.jsx');
const DashboardEvidence = window.__wbRuntime.getModule('DashboardEvidence.jsx');
assert.equal(DashboardEvidence.Structure, undefined, 'DashboardEvidence 不再导出仅供测试的 Structure');
assert.equal(DashboardEvidence.display, undefined, 'DashboardEvidence 不再导出仅供测试的 display');
const MasterOverviewTable = window.__wbRuntime.getModule('MasterOverviewTable.jsx');
const MasterOverviewDetail = window.__wbRuntime.getModule('MasterOverviewDetail.jsx').default;
function expand(node) { if (!node || typeof node !== 'object') return node; if (typeof node.type === 'function') return expand(node.type({ ...node.props, children: node.children })); return { ...node, children: node.children.map(expand) }; }
function text(node) { if (node == null) return ''; if (typeof node !== 'object') return String(node); return node.children.map(text).join(' '); }
function nodes(node) { return !node || typeof node !== 'object' ? [] : [node, ...node.children.flatMap(nodes)]; }
const noop = () => {}, skeletons = tree => nodes(tree).filter(node => node.props.className === 'wb-metric-placeholder');
const values = tree => nodes(tree).filter(node => node.type === 'strong').map(text);
const dashboard = props => expand(h(DashboardPanels.Overview, { onCategory: noop, onAnalysis: noop, ...props }));
const firstDashboard = dashboard({ loading: true });
assert.deepEqual(values(firstDashboard), Array(7).fill(''), '首读数值区只展示占位，不先写未读取、未知或0');
assert.equal(skeletons(firstDashboard).length, 12, '七个值位及五个动态备注位均为静态骨架');
assert(skeletons(firstDashboard).every(node => node.props['aria-hidden'] === 'true'));
const dashboardData = { categories: Object.fromEntries(['delivery', 'actual', 'external', 'downtime', 'material'].map(key => [key, {
  state: 'loaded', risk_count: 0, closed_count: 0, known_risk_count: 0, awaiting_return_count: 0, overdue_count: 0, awaiting_confirmation_count: 0
}])) };
const analysisPending = dashboard({ data: dashboardData, analysisLoading: true });
assert.deepEqual(values(analysisPending), ['0', '', '0', '0', '0', '0', ''], '主请求完成后只保留分析请求的两个骨架');
assert.equal(skeletons(analysisPending).length, 2);
const firstFailure = dashboard({ error: new Error('read failed') });
assert.deepEqual(values(firstFailure), Array(7).fill('读取失败'));
assert.equal(skeletons(firstFailure).length, 0, '主请求失败也终止等待主请求的分析卡片骨架');
const analysisFailure = dashboard({ data: dashboardData, analysisError: new Error('analysis failed') });
assert.deepEqual(values(analysisFailure), ['0', '读取失败', '0', '0', '0', '0', '读取失败']);
const dashboardUnknown = dashboard({ data: { categories: { ...dashboardData.categories, external: { ...dashboardData.categories.external, risk_count: null } } },
  analysis: { issues: [], pressure: { count: 0 }, pending: { count: 0 } } });
assert.deepEqual(values(dashboardUnknown), ['0', '0', '0', '未知', '0', '0', '0'], '读取成功后的真实0与业务未知保留');
const dashboardUnavailablePressure = dashboard({ data: dashboardData, analysis: { issues: [], pressure: { state: 'unavailable', count: null, resource_count: null, unknown_resources: 2, zero_capacity_resources: 0 }, pending: { count: 0 } } });
assert(text(dashboardUnavailablePressure).includes('暂无法计算') && !text(dashboardUnavailablePressure).includes('日峰值占用率 ≥ 90%'), text(dashboardUnavailablePressure));
const dashboardLimitedPressure = dashboard({ data: dashboardData, analysis: { issues: [{ code: 'calendar_range_limit', message: '时间范围超过 180 天，班表未读取。' }], pressure: { state: 'partial', count: null, resource_count: 2, unknown_resources: 2, zero_capacity_resources: 0 }, pending: { count: 0 } } });
assert(text(dashboardLimitedPressure).includes('班表未读取 2 项') && !text(dashboardLimitedPressure).includes('可排时间未记录'), text(dashboardLimitedPressure));
const dashboardMissingCalendarPressure = dashboard({ data: dashboardData, analysis: { issues: [{ code: 'calendar_unavailable', message: '部分日期班表缺失。' }], pressure: { state: 'partial', count: null, resource_count: 2, unknown_resources: 1, zero_capacity_resources: 0 }, pending: { count: 0 } } });
assert(text(dashboardMissingCalendarPressure).includes('可排时间未记录 1 项') && !text(dashboardMissingCalendarPressure).includes('班表未读取'), text(dashboardMissingCalendarPressure));
// 任务缺资源身份时后端头条总数未知（partial、count null）：头条写“未知”，不能显示成 0。
const dashboardIdentityGapPressure = dashboard({ data: dashboardData, analysis: { issues: [], pressure: { state: 'partial', count: null, known_count: 1, resource_count: 2, unknown_resources: 0, zero_capacity_resources: 0 }, pending: { count: 0 } } });
assert.equal(values(dashboardIdentityGapPressure)[1], '未知');
// 资源压力明细只读本分区的分析读取：计划、时间范围、计算状态和班表状态都来自 analysis，不读值班台概览。
const renderUIPressure = (analysis, shownIssues = []) => {
  const ws = UIAnalysisPanels.Workspace({ data: { plan: analysis.plan }, snapshotRef: 'S'.repeat(32), category: 'pressure', selected: null, onSelect: noop, onCompare: noop, navigate: noop, ownedIssues: shownIssues });
  const sec = nodes(ws).find(node => node.props && node.props.section === 'pressure');
  return expand(sec.props.render(analysis, shownIssues, 'S'.repeat(32)));
};
const unavailablePressureTree = renderUIPressure({ plan: null, time_scope: null, pressure: { state: 'unavailable' }, resources: [], resource_common: null });
assert.equal(nodes(unavailablePressureTree).find(node => node.type === 'empty-state').props.title, '资源压力暂时无法计算。');
const knownPressureRows = text(renderUIPressure({ plan: { plan_ref: 'a'.repeat(48) }, time_scope: null, pressure: { state: 'partial' }, resource_common: { cohort: [1], calendar_state: 'partial' }, resources: [{ kind: 'machine', resource_ref: 'm'.repeat(48), label: '车床 M1', window_metrics: { state: 'partial', operation_count: 2, available_hours: null, occupied_hours: 3, span_occupied_hours: 3, utilization_ratio: null, overlap_span_hours: 1, overlap_hours: 1, outside_calendar_hours: 0, summed_load_hours: 4, span_summed_hours: 4, demand_ratio: null, unknown_days: 1, issues: [] } }] }));
assert(knownPressureRows.includes('排程冲突时长（小时）') && knownPressureRows.includes('安排跨度跨非工作时段（小时）') && !knownPressureRows.includes('班外占用') && knownPressureRows.includes('班内排程冲突') && knownPressureRows.includes('现场合法历史并行') && knownPressureRows.includes('车床 M1'), knownPressureRows);
assert(knownPressureRows.includes('同时看机上限') && knownPressureRows.includes('排程冲突时长按全时段存在排程冲突的时段覆盖计时（含班外）'), knownPressureRows);
assert(knownPressureRows.includes('使用本次读取的正式计划班表，包含 1 项设备、人员。'), knownPressureRows);
const spanFallbackTree = renderUIPressure({ plan: { plan_ref: 'a'.repeat(48) }, time_scope: null, pressure: { state: 'partial' }, resource_common: { cohort: [1], calendar_state: 'unavailable' }, resources: [{ kind: 'machine', resource_ref: 'm'.repeat(48), label: '车床 M2', window_metrics: { state: 'partial', operation_count: 2, available_hours: null, occupied_hours: null, span_occupied_hours: 5, utilization_ratio: null, overlap_span_hours: 1, overlap_hours: null, outside_calendar_hours: null, summed_load_hours: null, span_summed_hours: 6, demand_ratio: null, unknown_days: 2, issues: [{ code: 'calendar_fact_limit', message: '班表记录超限，未读取班表。' }, { code: 'resource_local_gap', message: '该设备当日班表缺口。' }] } }] });
const spanFallbackPressure = text(spanFallbackTree).replace(/\s+/g, ' ');
assert(spanFallbackPressure.includes('全时段 5') && spanFallbackPressure.includes('（全时段 6）') && spanFallbackPressure.includes('2 天班表未读取'), spanFallbackPressure);
assert(spanFallbackPressure.includes('本次未读取完整正式计划班表，包含 1 项设备、人员。') && !spanFallbackPressure.includes('使用本次读取的正式计划班表'), spanFallbackPressure);
const detailIssueNodes = nodes(spanFallbackTree).filter(node => node.type === 'issues');
assert.equal(detailIssueNodes.length, 1);
assert.deepEqual(detailIssueNodes[0].props.issues.map(i => i.code), ['resource_local_gap'], 'PressureDetails 过滤全窗超限通知，仅保留资源局部通知');
const masterScope = APSMasterOverviewContract.scope({});
const renderMaster = state => {
  masterQueryState = state;
  try {
    return expand(h(MasterOverviewWorkspace, { initialContext: {}, onNavigate: noop }));
  } finally {
    masterQueryState = { loading: false, error: null, result: null, shown: null };
  }
};
const masterMetricArea = tree => nodes(tree).filter(node => node.props && (node.props.className === 'wb-metrics mo-metrics' || node.props.className === 'wb-metrics mo-domains'));
const masterTabsArea = tree => nodes(tree).find(node => node.type === 'section' && node.props && node.props.className === 'mo-controls');
const firstMasterTree = renderMaster({ loading: true, error: null, result: null, shown: null });
const firstMasterStats = masterMetricArea(firstMasterTree);
assert.deepEqual(firstMasterStats.flatMap(values), Array(12).fill(''));
assert.equal(firstMasterStats.flatMap(skeletons).length, 20, '资料总览四个总数、八个类别及其备注全部采用同一占位规则');
const firstTabs = masterTabsArea(firstMasterTree);
assert.equal(skeletons(firstTabs).length, 2); assert(!text(firstTabs).includes('未读取'));
const masterFailureStats = masterMetricArea(renderMaster({ loading: false, error: new Error('read failed'), result: null, shown: null }));
assert.deepEqual(masterFailureStats.flatMap(values), Array(12).fill('读取失败')); assert.equal(masterFailureStats.flatMap(skeletons).length, 0);
const overview = { stats: { entities: 0, issues: 0, affected: 0, relations: 0 },
  domains: APSMasterOverviewContract.domains.map(([id]) => ({ id, count: 0, attention: 0, unknown: 0 })) };
const masterView = { list: { data: { scope: masterScope, rows: [], overview, page: { number: 1, pages: 1, total: 0, size: 20 }, default_op_type_category: 'internal' }, meta: { as_of: '2026-10-01T08:00:00', snapshot_ref: 's'.repeat(32) } }, restoredRow: null, restoredMissing: false, captured: null };
const masterRefreshingStats = masterMetricArea(renderMaster({ loading: true, error: null, result: null, shown: masterView }));
assert.deepEqual(masterRefreshingStats.flatMap(values), Array(12).fill('0')); assert.equal(masterRefreshingStats.flatMap(skeletons).length, 0, '刷新保留现有全局summary');
assert(masterRefreshingStats.filter(node => node.props['aria-busy'] === true).length === 2);
const masterLoadedStats = masterMetricArea(renderMaster({ loading: false, error: null, result: masterView, shown: masterView }));
assert.deepEqual(masterLoadedStats.flatMap(values), Array(12).fill('0')); assert.equal(masterLoadedStats.flatMap(skeletons).length, 0);
const sample = { kind: 'planned_delivery', plan_ref: 'a'.repeat(48), request_key: 'c'.repeat(48), code: 'qualification.empty',
  evaluation: { delay_days: 0, planned_finish: null }, requirements: [{ label: '原料', business_code: 'M-001', required_quantity: 0, available_quantity: null }] };
const tree = expand(h(DashboardEvidence.Evidence, { source: sample }));
const detailSection = nodes(tree).find(row => row.type === 'details');
assert.match(text(detailSection), /0/); assert.match(text(detailSection), /未知/); assert.match(text(detailSection), /原料/);
assert(!text(detailSection).includes('a'.repeat(48)), '完整引用不能进入普通可见字段');
assert(!text(detailSection).includes('c'.repeat(48)) && !text(detailSection).includes('qualification.empty'), '请求键与规则码只能进编号折叠区');
assert.match(text(detailSection), /M-001/); assert.match(text(detailSection), /正式计划交付推算/); assert(!text(detailSection).includes('planned_delivery'), '来源类型显示中文，不显示内部取值');
const references = nodes(detailSection).filter(row => row.type === 'reference');
assert(references.some(row => Object.values(row.props.entries || {}).includes('a'.repeat(48))), '完整引用必须保留在编号折叠区');
assert(references.some(row => Object.values(row.props.entries || {}).includes('c'.repeat(48))), '请求键必须保留在编号折叠区');
assert(!references.some(row => Object.values(row.props.entries || {}).includes('M-001')), '业务编号不是技术引用，不得折叠');
assert(!nodes(tree).some(row => row.type === 'pre'), '来源字段必须结构化呈现');
// 折叠编号区的项名一律中文：生产方输出的项按登记名显示，处置历史里旧来源带的未登记项按“其他记录项”依次编号。
const folded = expand(h(DashboardEvidence.Evidence, { source: { kind: 'registered_downtime_overlap', machine_ref: 'd'.repeat(48),
  time_basis: 'factory_local', retired_key: 1, another_retired_key: 2 } }));
const foldedDetail = nodes(folded).find(row => row.type === 'details');
const foldedNames = Object.keys(Object.assign({}, ...nodes(foldedDetail).filter(row => row.type === 'reference').map(row => row.props.entries || {})));
assert.equal(JSON.stringify(foldedNames.sort()), JSON.stringify(['其他记录项 1', '其他记录项 2', '时间计算方式', '设备编号'].sort()));
const page = { number: 3, pages: 8, total: 15, size: 2 }, onPage = () => {}, onSize = () => {};
const pager = DashboardPanels.Pager({ page, onPage, onSize });
assert.equal(pager.props.page, page, '恢复范围的页码与总数原样传入');
assert.deepEqual(Array.from(pager.props.sizes), [2, 10, 20, 50, 100], '服务端允许的历史size不可丢失');
assert.equal(pager.props.onSize, onSize);
const detailPage = MasterOverviewTable.Pager({ page: { number: 1, pages: 1, total: 0, size: 10 }, detail: true, onPage });
assert.deepEqual(Array.from(detailPage.props.sizes), [10]);
const masterPager = MasterOverviewTable.Pager({ page: { number: 1, pages: 1, total: 0, size: 20 }, onPage, onSize });
assert.deepEqual(Array.from(masterPager.props.sizes), [20, 50, 100]);
const onClose = () => {};
const item = { item_ref: 'b'.repeat(48), subject: '批次 B1', category: 'delivery', risk: { active: true, message: '预计晚交' }, handling: { status: 'new' }, source: {}, navigation: [] };
const detail = DashboardPanels.Detail({ item, onClose });
assert.equal(detail.type, 'detail-panel'); assert.equal(detail.props.detailKey, item.item_ref); assert.equal(detail.props.onClose, onClose);
assert(!MasterOverviewDetail({ selected: null }), '关闭后不遗留空详情列');
// Detail owns the latest facts, while the selected list row can retain an older read.
const staleSelection = { key: 'material-shortage', entity_ref: 'e'.repeat(48), title: '清单旧到料问题', evidence: '需求 10 件，已到料 2 件' };
const currentIssue = { issue_ref: 'material-shortage', title: '当前到料问题', evidence: '需求 10 件，已到料 5 件', rule: 'arrival', action: '维护', target: {} };
const currentDetail = expand(MasterOverviewDetail({ selected: staleSelection, section: 'issues', page: 1, autoFocus: true,
  result: { data: { entity: { business_code: 'M-001', label: '原料', domain: 'material', status: 'attention', filled_fields: 1, checked_fields: 1, checks_complete: true, target: {} },
    counts: { issues: 1, relations: 0, fields: 1 }, rows: [currentIssue], page: { number: 1, pages: 1, total: 1, size: 10 } } }, onSection: noop, onPage: noop, onBack: noop }));
assert(text(currentDetail).includes('需求 10 件，已到料 5 件'));
assert(!text(currentDetail).includes(staleSelection.evidence) && !text(currentDetail).includes(staleSelection.title), 'An older selected issue cannot contradict the current detail facts');
const missing = { issues: [{ code: 'no_official_plan', message: '当前没有正式计划' }], state: 'no_official_plan', evaluation_gaps: [], risk_count: null, known_risk_count: 0 };
const gaps = expand(DashboardPanels.Gaps({ categories: { delivery: missing, actual: missing, downtime: missing }, selected: 'all' }));
assert.equal(nodes(gaps).filter(node => node.type === 'issues').length, 1);
assert.equal(nodes(gaps).find(node => node.type === 'issues').props.issues.length, 1, '相同原因只出现一次');
assert.match(text(gaps), /交期风险/); assert.match(text(gaps), /执行偏差/); assert.match(text(gaps), /停机影响/);
let prevented = false, switched = false;
const tabs = MasterOverviewTable.Tabs({ values: [['issues', '待维护项', 2], ['entities', '实体清单', 5]], value: 'issues', onChange: () => { switched = true; }, label: '清单类型' });
tabs.children[0].props.onKeyDown({ key: 'ArrowLeft', altKey: true, preventDefault: () => { prevented = true; } });
assert.equal(prevented, false); assert.equal(switched, false, '浏览器返回快捷键不得被页签吞掉');
// 同一个取值在不同项里按各自的词表显示：齐套的 partial 是“部分齐套”，执行状态的 complete 是“已完工”，记录完整性的 complete 是“完整”；
// 物料数量按批次详情的口径显示全部小数，0.004 不能读成 0.00。这一段用真实的 WorkbenchFormat。
const realControls = { ...controlMocks };
const real = {
  __wbStubs: {
    'ResourceControls.jsx': realControls,
    'WorkbenchReferences.jsx': { WorkbenchReference: 'reference', default: { WorkbenchReference: 'reference' } },
  },
};
const realContext = vm.createContext({ React: react, window: real, Date });
for (const name of ['WorkbenchFormat.js', 'WorkbenchTerms.js', 'DashboardContract.js', 'DashboardEvidence.jsx']) vm.runInContext(compiledMap.get(name), realContext, { filename: path.join(app, name) });
const realFormat = real.__wbRuntime.getModule('WorkbenchFormat.js');
const realEvidence = real.__wbRuntime.getModule('DashboardEvidence.jsx');
const renderFact = source => {
  const rendered = expand(h(realEvidence.Evidence, { source }));
  const detail = nodes(rendered).find(row => row.type === 'details');
  const map = {};
  for (const div of nodes(detail).filter(row => row.type === 'div')) {
    const dt = div.children.find(c => c && c.type === 'dt');
    const dd = div.children.find(c => c && c.type === 'dd');
    if (dt && dd) map[text(dt)] = text(dd);
  }
  return map;
};
const show = (value, key, extra = {}) => Object.values(renderFact({ ...extra, [key]: value })).at(-1);
assert.equal(renderFact({ ready_status: 'partial' })['齐套状态'], '部分齐套');
assert.equal(renderFact({ execution_state: 'partial' })['执行状态'], '部分完成');
assert.equal(renderFact({ execution_state: 'complete', data_quality: 'complete' })['执行状态'], '已完工');
assert.equal(renderFact({ execution_state: 'complete', data_quality: 'complete' })['记录完整性'], '完整');
assert.equal(renderFact({ risk: 'on_time', delivery_source: 'planned' })['风险判断'], '预计按期');
assert.equal(renderFact({ delivery_source: 'planned' })['交付依据'], '计划安排');
assert.equal(renderFact({ delivery_source: 'completed_actual' })['交付依据'], '已完工固定');
assert.equal(renderFact({ delivery_source: 'closed_out_actual' })['交付依据'], '已结案退出');
assert.equal(renderFact({ risk: 'on_time', delivery_source: 'completed_actual' })['风险判断'], '实际按期');
assert.equal(renderFact({ risk: 'overdue', delivery_source: 'closed_out_actual' })['风险判断'], '实际超期');
assert.equal(renderFact({ required_quantity: 0.004 })['需求量'], '0.004');
assert.equal(renderFact({ available_quantity: 2.0005 })['可用量'], '2.0005');
assert.equal(renderFact({ overlap_hours: 1.5 })['停机重叠（小时）'], '1.50');
assert.equal(show(0, 'delay_hours'), '0');
assert.equal(show(0.002, 'effective_processing_hours'), '不到 0.01');
assert.equal(show(-0.002, 'delay_hours'), '-不到 0.01');
assert.equal(show(0.004, 'quota_processing_hours'), '不到 0.01');
{
  const tinyTree = expand(h(realEvidence.Evidence, {
    source: { effective_processing_hours: 0.002, delay_hours: -0.003, overlap_hours: 0, required_quantity: 0.004, unit: '小时' },
  }));
  const detail = nodes(tinyTree).find(row => row.type === 'details');
  const spans = nodes(detail).filter(node => node.type === 'span');
  const byTitle = Object.fromEntries(spans.filter(s => s.props && s.props.title !== undefined).map(s => [s.props.title, text(s)]));
  assert.deepEqual(byTitle, { '0.002': '不到 0.01', '-0.003': '-不到 0.01', '0': '0', '0.004': '0.004' }, '证据面板非零极小值按量级显示且通过 title 保真精确原值');
  const unitSpan = spans.find(s => text(s) === '小时');
  assert.equal(unitSpan.props.title, undefined, '非数值标量不附数字原值 title');
}
// 受控项按项取词；物料编号、名称、单位、停机原因这些自由文本恰好写成 internal、partial、yes 也照原值显示，不再按取值猜。
assert.deepEqual([['internal', 'business_code'], ['partial', 'label'], ['yes', 'unit'], ['merged', 'reason'], ['complete', 'message']].map(([value, key]) => show(value, key)),
  ['internal', 'partial', 'yes', 'merged', 'complete']);
assert.deepEqual([['yes', 'ready_status'], ['batch_readiness', 'kind'], ['registered_downtime_overlap', 'kind'], ['execution_projection', 'kind'],
  ['union_of_registered_downtime_intersections', 'basis'], ['not_currently_evaluated', 'basis'], ['incomplete', 'completion_state']].map(([value, key]) => show(value, key)),
  ['齐套', '批次齐套检查', '已登记停机与正式安排重叠', '现场报工记录', '已登记有效停机与安排重叠时段合并计算', '现在没有评估', '工序未排齐']);
assert.equal(show('new_kind', 'kind'), '其他取值');
const materials = text(expand(h(realEvidence.Evidence, { source: { requirements: [{ label: '原料', required_quantity: 0.004, ready_status: 'partial' }] } })));
assert.match(materials, /0\.004/); assert.match(materials, /部分齐套/); assert(!materials.includes('部分完成'), materials);
const actualEvidence = text(expand(h(realEvidence.Evidence, { source: { delivery_source: 'completed_actual', planned_finish: '2026-10-12T10:00:00', delay_hours: 2.5, delay_days: 1, risk: 'overdue' } })));
assert(actualEvidence.includes('报工确认完工') && actualEvidence.includes('实际超期小时') && actualEvidence.includes('实际超期天数') && actualEvidence.includes('实际超期'), actualEvidence);
assert(!actualEvidence.includes('预计完工') && !actualEvidence.includes('预计超期小时') && !actualEvidence.includes('预计超期天数'), actualEvidence);
// R9 MINOR 6：结案交付证据的 completion_state 显示「已结案退出」，且含 completion_state 时省去冗余的 schedule_complete 布尔行。
assert.equal(show('complete', 'completion_state', { delivery_source: 'closed_out_actual' }), '已结案退出');
assert.equal(show('complete', 'completion_state', { delivery_source: 'completed_actual' }), '已完工固定');
const closedOutEvidence = text(expand(h(realEvidence.Evidence, { source: { delivery_source: 'closed_out_actual', scheduled_operation_count: 0, completion_state: 'complete', schedule_complete: true, planned_finish: '2026-10-12T10:00:00', risk: 'on_time' } })));
assert(closedOutEvidence.includes('已结案退出') && !closedOutEvidence.includes('工序已排齐'), closedOutEvidence);
// R4-OD-3a & R6：通过公开 Evidence 完整渲染树验证标量字段直出 span 且嵌套对象/数组递归展开，不经 .type 穿透私有 Structure。
{
  const rendered = expand(h(realEvidence.Evidence, { source: sample }));
  const detailNode = nodes(rendered).find(node => node.type === 'details');
  const outerDl = nodes(detailNode).find(node => node.type === 'dl' && node.props && node.props.className === 'dy-source-facts');
  const topDds = outerDl.children.map(div => div.children.find(child => child && child.type === 'dd'));
  assert.equal(topDds[0].children[0].type, 'span', '已筛查标量属性直接渲染 span');
  assert.equal(text(topDds[0]), '正式计划交付推算');
  assert(nodes(topDds[1]).some(node => node.type === 'dl'), '嵌套对象属性继续递归展开为内层事实表');
  assert(nodes(topDds[2]).some(node => node.type === 'ol'), '嵌套数组属性继续递归展开为列表');
}
const note = text(expand(h(realEvidence.Evidence, { source: { kind: 'execution_deviation', execution_state: 'complete', data_quality: 'complete' } })));
assert.match(note, /执行状态：\s*已完工\s*·\s*记录完整性\s*：\s*完整/, note);
// MINOR 7 & R1-MIN-3：停机影响条目详情里的「停机时段依据」直接显示「登记时间」（不跌入「其他记录项」），且停机与重叠四端点保留秒与微秒精度。
const downtimeEvidenceText = text(expand(h(realEvidence.Evidence, { source: { kind: 'registered_downtime_overlap', plan_ref: 'a'.repeat(48), batch_ref: 'b'.repeat(48),
  downtimes: [{ downtime_ref: 'c'.repeat(48), start: '2026-10-12T08:00:00.100000', end: '2026-10-12T08:00:00.900000',
    overlap_start: '2026-10-12T08:00:00.200000', overlap_end: '2026-10-12T08:00:00.700000', reason_code: 'maintenance', reason: '保养', recorded_at: '2026-10-12T20:00:00' }] } })));
assert(downtimeEvidenceText.includes('登记时间') && downtimeEvidenceText.includes(realFormat.dateTime('2026-10-12T20:00:00', { seconds: true, fractions: true })) && !downtimeEvidenceText.includes('其他记录项'), downtimeEvidenceText);
for (const endpoint of ['2026-10-12 08:00:00.100000', '2026-10-12 08:00:00.900000', '2026-10-12 08:00:00.200000', '2026-10-12 08:00:00.700000']) {
  assert(downtimeEvidenceText.includes(endpoint), 'Missing microsecond endpoint ' + endpoint + ' in ' + downtimeEvidenceText);
}
assert(downtimeEvidenceText.includes('停机原因') && downtimeEvidenceText.includes('计划维护') && downtimeEvidenceText.includes('原因说明'), downtimeEvidenceText);
// R2-MAJ-1：按显式登记的时间与日期键集格式化，日期/时间开头的合法自由文本与编号 100% 原样显示、绝不抛 TypeError。
for (const [freeValue, freeKey] of [
  ['2026-11-29 08:00 设备出现异响', 'reason'],
  ['2026-11-29', 'reason'],
  ['2026-02-30', 'reason'],
  ['2026-11-29T08:00 补录缺口说明', 'message'],
  ['2026-11-29', 'message'],
  ['2026-11-29 08:00 特急件', 'label'],
  ['2026-11-29', 'business_code'],
  ['2026-02-30', 'business_code'],
  ['2026-11-29', 'unit'],
]) {
  assert.equal(show(freeValue, freeKey), freeValue, 'Free-text/code field must render verbatim: ' + freeKey);
}
assert.equal(show('2026-11-29', 'due_date'), '2026-11-29');
const datePrefixedDowntimeText = text(expand(h(realEvidence.Evidence, { source: {
  kind: 'registered_downtime_overlap', plan_ref: 'a'.repeat(48), batch_ref: 'b'.repeat(48),
  planned_start: '2026-11-29T08:00:00.125000', planned_end: '2026-11-29T08:00:00.875000',
  downtimes: [
    { downtime_ref: 'c'.repeat(48), start: '2026-11-29T08:00:00.100000', end: '2026-11-29T08:00:00.900000',
      overlap_start: '2026-11-29T08:00:00.125000', overlap_end: '2026-11-29T08:00:00.875000',
      reason_code: 'breakdown', reason: '2026-11-29 08:00 设备出现异响', recorded_at: '2026-11-29T08:05:00' },
    { downtime_ref: 'd'.repeat(48), start: '2026-11-29T08:10:00', end: '2026-11-29T08:20:00',
      overlap_start: '2026-11-29T08:10:00', overlap_end: '2026-11-29T08:20:00',
      reason_code: 'other', reason: '2026-11-29', recorded_at: '2026-11-29T08:25:00' },
  ],
  requirements: [{ label: '2026-11-29 08:00 棒材', business_code: '2026-11-29', unit: '2026-11-29', required_quantity: 1, available_quantity: 1, ready_status: 'yes' }],
  data_gaps: [{ code: 'gap_note', message: '2026-11-29 08:00 现场核对说明' }],
} })));
assert(datePrefixedDowntimeText.includes('2026-11-29 08:00 设备出现异响') && datePrefixedDowntimeText.includes('2026-11-29'), datePrefixedDowntimeText);
assert(datePrefixedDowntimeText.includes('2026-11-29 08:00:00.125000') && datePrefixedDowntimeText.includes('2026-11-29 08:00:00.875000'), datePrefixedDowntimeText);
// 停机来源按 downtime.py 的完整键集：原因说明为空、重排后超期未计算。摘要区与「完整来源依据」折叠区分开核对：
// 停机时段依据里原因说明写「未填写」、不写「未知」；重排后超期只在安排与执行时间里写「未知」；折叠区按同一词表各自显示。
const noDetailDowntimeTree = expand(h(realEvidence.Evidence, { source: { kind: 'registered_downtime_overlap', plan_ref: 'a'.repeat(48), task_ref: 'd'.repeat(48),
  operation_ref: 'e'.repeat(48), machine_ref: 'f'.repeat(48), planned_start: '2026-10-12T22:00:00', planned_end: '2026-10-13T01:00:00',
  downtimes: [{ downtime_ref: 'c'.repeat(48), start: '2026-10-12T23:00:00', end: '2026-10-13T00:00:00',
    overlap_start: '2026-10-12T23:00:00', overlap_end: '2026-10-13T00:00:00', reason_code: 'maintenance', reason: null, recorded_at: '2026-10-12T20:00:00' }],
  overlap_hours: 1, known_overlap_hours: 1, delay_after_reschedule_hours: null, basis: 'union_of_registered_downtime_intersections' } }));
const flat = node => text(node).replace(/\s+/g, ' ');
const evidenceSection = (tree, title) => nodes(tree).find(node => node.type === 'fragment' && node.children[0] && node.children[0].type === 'h4' && text(node.children[0]) === title);
const fullEvidence = tree => nodes(tree).find(node => node.type === 'details' && node.props.className === 'dy-evidence');
const downtimeFacts = flat(evidenceSection(noDetailDowntimeTree, '停机时段依据'));
assert(downtimeFacts.includes('停机原因 计划维护') && downtimeFacts.includes('原因说明 未填写') && !downtimeFacts.includes('未知'), downtimeFacts);
const downtimeSchedule = flat(evidenceSection(noDetailDowntimeTree, '安排与执行时间'));
assert(downtimeSchedule.includes('停机重叠（小时） 1') && downtimeSchedule.includes('重排后超期（小时） 未知') && !downtimeSchedule.includes('未填写'), downtimeSchedule);
const downtimeSummary = flat({ children: noDetailDowntimeTree.children.filter(node => node !== fullEvidence(noDetailDowntimeTree)) });
assert.equal(downtimeSummary.split('未填写').length - 1, 1, downtimeSummary); assert.equal(downtimeSummary.split('未知').length - 1, 1, downtimeSummary);
const downtimeFull = flat(fullEvidence(noDetailDowntimeTree));
assert(downtimeFull.includes('原因说明 未填写') && downtimeFull.includes('重排后超期（小时） 未知') && downtimeFull.includes('已登记有效停机与安排重叠时段合并计算'), downtimeFull);
// 数组型证据（物料需求、停机时段依据）与对象型证据一样带小标题，空列表也保留小标题。
const readinessTree = expand(h(realEvidence.Evidence, { source: { kind: 'batch_readiness', plan_ref: 'a'.repeat(48), batch_ref: 'b'.repeat(48), requirements: [] } }));
assert.equal(flat(evidenceSection(readinessTree, '物料需求')), '物料需求 无记录');
const evidenceTitles = tree => nodes({ children: tree.children.filter(node => node !== fullEvidence(tree)) }).filter(node => node.type === 'h4').map(text);
assert.deepEqual(evidenceTitles(noDetailDowntimeTree), ['安排与执行时间', '停机时段依据']);
// 值班台候选对比和影响批次：不足 0.01 的非零差值、超期时长写“不到 0.01”，不显示成 0；按期与计划详情同一叫法。
realControls.Modal = 'modal';
real.__wbRuntime.setStub('DashboardTimelineModel.js', { timeLabel: String });
real.__wbRuntime.setStub('DashboardTimeline.jsx', { default: 'dashboard-timeline' });
for (const name of ['WorkbenchPlanImpact.jsx', 'DashboardCandidatePanels.jsx', 'DashboardAnalysisPanels.jsx']) vm.runInContext(compiledMap.get(name), realContext, { filename: path.join(app, name) });
const P = real.__wbRuntime.getModule('DashboardCandidatePanels.jsx'), A = real.__wbRuntime.getModule('DashboardAnalysisPanels.jsx');
// R3-MIN-2：32 位十六进制物料编码与含 32 位十六进制模组号的维修备注在风险详情和处置历史原始依据中均原样可见、绝不被折进编号区。
{
  const hexMaterialCode = '0123456789abcdef0123456789abcdef';
  const hexRepairRemark = '更换控制板 0123456789abcdef0123456789abcdef 后恢复';
  realControls.EmptyState = 'empty-state';
  realControls.ErrorBox = 'error-box';
  realControls.Pager = 'pager';
  real.__wbRuntime.setStub('WorkbenchDetailPanel.jsx', ({ children }) => h('div', { 'data-detail-panel': true }, children));
  for (const name of ['DashboardPanels.jsx', 'DashboardHistory.jsx']) vm.runInContext(compiledMap.get(name), realContext, { filename: path.join(app, name) });
  const realPanels = real.__wbRuntime.getModule('DashboardPanels.jsx');
  const { DashboardHistory: RealDashboardHistory } = real.__wbRuntime.getModule('DashboardHistory.jsx');
  const baseHandling = {
    status: 'following', owner: '值班长', deadline: '2026-10-13', action: '现场核实',
    remark: '跟进核对', completed_at: null, completion_evidence: null, evidence_reference_text: null, evidence_ref: null,
  };
  const cases = [
    {
      label: '32 位十六进制物料编码',
      expectedText: hexMaterialCode,
      opaqueRef: 'f'.repeat(48),
      item: {
        item_ref: '1'.repeat(48), subject: '批次 B-HEX · 缺料', category: 'material',
        risk: { active: true, code: 'material_shortage', message: '关键模块库存不足' },
        handling: baseHandling, navigation: [],
        source: {
          kind: 'batch_readiness', plan_ref: 'a'.repeat(48), batch_ref: 'b'.repeat(48),
          requirements: [{
            material_ref: 'f'.repeat(48), business_code: hexMaterialCode, label: '主控模块',
            unit: '套', required_quantity: 2, available_quantity: 1, ready_status: 'no',
          }],
        },
      },
    },
    {
      label: '含 32 位十六进制模组号的维修备注',
      expectedText: hexRepairRemark,
      opaqueRef: 'c'.repeat(48),
      item: {
        item_ref: '2'.repeat(48), subject: 'B-DT · 车床', category: 'downtime',
        risk: { active: true, code: 'downtime_overlap', message: '计划安排与停机时段重叠' },
        handling: baseHandling, navigation: [],
        source: {
          kind: 'registered_downtime_overlap', plan_ref: 'a'.repeat(48), batch_ref: 'b'.repeat(48),
          planned_start: '2026-10-12T08:00:00', planned_end: '2026-10-12T09:00:00',
          downtimes: [{
            downtime_ref: 'c'.repeat(48), start: '2026-10-12T08:10:00', end: '2026-10-12T08:40:00',
            overlap_start: '2026-10-12T08:10:00', overlap_end: '2026-10-12T08:40:00',
            reason_code: 'breakdown', reason: hexRepairRemark, recorded_at: '2026-10-12T08:45:00',
          }],
          overlap_hours: 0.5, known_overlap_hours: 0.5, delay_after_reschedule_hours: null,
          basis: 'union_of_registered_downtime_intersections',
        },
      },
    },
  ];
  const assertVisibleNotFolded = (renderedTree, expectedText, opaqueRef, scene) => {
    const visibleText = text(renderedTree);
    assert(visibleText.includes(expectedText), `${scene} 正文必须原样展示 ${expectedText}`);
    const refNodes = nodes(renderedTree).filter(node => node.type === 'reference');
    assert(refNodes.some(node => Object.values(node.props.entries || {}).includes(opaqueRef)), `${scene} 真正的不透明引用仍须保留在编号区`);
    for (const refNode of refNodes) {
      assert(!String(refNode.props.value || '').includes(hexMaterialCode), `${scene} 不得经标量 WorkbenchReference 折叠业务值`);
      for (const val of Object.values(refNode.props.entries || {})) {
        assert(!String(val).includes(hexMaterialCode), `${scene} 不得将业务编号或维修备注折进 entries 编号区`);
      }
    }
  };
  for (const { label, expectedText, opaqueRef, item: riskItem } of cases) {
    const detailTree = expand(h(realPanels.Detail, { item: riskItem, onHandle: noop, onHistory: noop, navigate: noop, onClose: noop }));
    assertVisibleNotFolded(detailTree, expectedText, opaqueRef, `风险详情（${label}）`);
    let openHistorySource = '';
    const histReact = {
      ...react,
      useEffect: noop,
      useState: initial => {
        const val = typeof initial === 'function' ? initial() : initial;
        return val === '' ? [openHistorySource, next => { openHistorySource = next; }] : [val, noop];
      },
    };
    real.React = histReact; realContext.React = histReact;
    try {
      const histEntry = {
        history_ref: '3'.repeat(48), sequence: 1, action: 'update', reason: null,
        recorded_at: '2026-10-12T09:00:00', local_operator: '班长', receipt_ref: 'r'.repeat(32),
        before: { ...baseHandling, status: 'new' }, after: baseHandling,
        source_snapshot: {
          as_of: '2026-10-12T09:00:00', snapshot_ref: 's'.repeat(32),
          source: { risk: riskItem.risk, source: riskItem.source },
        },
      };
      const renderHistory = () => expand(h(RealDashboardHistory, {
        read: { shown: { data: { item: riskItem, history: { items: [histEntry], page: { number: 1, pages: 1, total: 1, size: 20 } } } }, loading: false, error: null },
        item: riskItem, selected: riskItem.item_ref, onPage: noop, onSelect: noop, rows: [riskItem], onHandle: noop, busy: false,
      }));
      const closedHistoryTree = renderHistory();
      nodes(closedHistoryTree).find(node => node.props && node.props['aria-label'] === '查看第 1 次原始依据').props.onClick();
      const openedHistoryTree = renderHistory();
      assertVisibleNotFolded(openedHistoryTree, expectedText, opaqueRef, `处置历史原始依据（${label}）`);
    } finally {
      real.React = react; realContext.React = react;
    }
  }
}
assert.deepEqual([0.004, -0.001, 0.0003].map(v => P.signed(v)), ['+不到 0.01', '-不到 0.01', '+不到 0.01']);
assert.deepEqual([0, 2, -0.5, null].map(v => P.signed(v)), ['0', '+2', '-0.50', '未知']);
assert.equal(P.number(0.004), '不到 0.01');
assert.equal(P.risk({ risk: 'overdue', delay_hours: 0.004 }), '预计超期不到 0.01 小时');
assert.equal(P.risk({ risk: 'overdue', delay_hours: 1.5 }), '预计超期 1.50 小时');
assert.equal(P.risk({ risk: 'on_time', delay_hours: 0 }), '预计按期');
assert.equal(P.risk({ risk: 'unknown', delay_hours: null }), '交付待确认');
assert.equal(P.risk({ risk: 'not_applicable', delay_hours: null }), '未指定交期');
assert.equal(P.risk({ risk: 'overdue', delay_hours: 0.004, delivery_source: 'completed_actual' }), '实际超期不到 0.01 小时');
assert.equal(P.risk({ risk: 'overdue', delay_hours: 1.5, delivery_source: 'closed_out_actual' }), '实际超期 1.50 小时');
assert.equal(P.risk({ risk: 'on_time', delay_hours: 0, delivery_source: 'completed_actual' }), '实际按期');
// OD 27：4 种定型风险枚举严格映射，拼写错码立即抛错，禁止静默回退为「交付待确认」。
assert.throws(() => P.risk({ risk: 'overdue_typo', delay_hours: 1 }), { name: 'RangeError', message: /未知的交付风险取值/ });
assert.throws(() => P.risk({ risk: '', delay_hours: 0 }), { name: 'RangeError', message: /未知的交付风险取值/ });
// R9 MINOR 6 & OD 27/28：通过公开 Workspace 入口验证影响批次表头实绩切词与共用风险/工时格式化。
const deliveryWs = A.Workspace({ data: { plan: { plan_ref: 'a'.repeat(48) } }, snapshotRef: 'S'.repeat(32), category: 'delivery', selected: null, onSelect: noop, onCompare: noop, navigate: noop, ownedIssues: [] });
const deliverySection = nodes(deliveryWs).find(node => node.props && node.props.section === 'delivery');
const actualDeliveryTable = text(expand(deliverySection.props.render({
  plan: { plan_ref: 'a'.repeat(48) },
  deliveries: [
    { batch_ref: '1'.repeat(48), batch_id: 'B1', part_label: '轴', due_date: '2026-10-12', due_state: 'specified', due_issue: null, delivery_source: 'completed_actual', completion_state: 'complete', planned_finish: '2026-10-12T10:00:00', risk: 'on_time', delay_hours: 0, priority: 'normal', unscheduled_operation_count: 0, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0 },
    { batch_ref: '2'.repeat(48), batch_id: 'B2', part_label: null, due_date: '2026-10-12', due_state: 'specified', due_issue: null, delivery_source: 'planned', completion_state: 'complete', planned_finish: '2026-10-13T00:00:10', risk: 'overdue', delay_hours: 0.004, priority: 'normal', unscheduled_operation_count: 0, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0 }
  ]
}))).replace(/\s+/g, ' ');
assert(actualDeliveryTable.includes('工序安排 / 完工时间') && !actualDeliveryTable.includes('工序安排 / 预计完工'), actualDeliveryTable);
assert(actualDeliveryTable.includes('实际按期') && actualDeliveryTable.includes('预计超期不到 0.01 小时') && actualDeliveryTable.includes('未知'), actualDeliveryTable);
// 值班台分析分区的动作锁：同一计划同一分区重读进行中（这次读取还没结果）屏上照常是上一次读回的 shown，不塌成空白；
// 这期间、以及外层值班台列表重读（disabled）期间，本节选批、对比候选与翻页一律锁住；本节读回且外层放开才解锁。
// 用首段上下文里的分析面板：它的 useQuery 按 masterQueryState 给出这次读取与展示值。
{
  const deliveryPage = { plan: { plan_ref: 'a'.repeat(48) }, issues: [], pagination: { number: 1, pages: 2, total: 21, size: 20 }, deliveries: [
    { batch_ref: '1'.repeat(48), batch_id: 'B1', part_label: '轴', due_date: '2026-10-12', due_state: 'specified', due_issue: null, delivery_source: 'planned', completion_state: 'complete', planned_finish: '2026-10-12T10:00:00', risk: 'on_time', delay_hours: 0, priority: 'normal', unscheduled_operation_count: 0 },
  ] };
  const settled = { data: deliveryPage, meta: { snapshot_ref: 'T'.repeat(32) } };
  const renderSection = (state, disabled) => {
    masterQueryState = state;
    try {
      const ws = UIAnalysisPanels.Workspace({ data: { plan: { plan_ref: 'a'.repeat(48) } }, snapshotRef: 'S'.repeat(32), category: 'delivery', selected: null, disabled, onSelect: noop, onCompare: noop, navigate: noop, ownedIssues: [] });
      return expand(nodes(ws).find(node => node.props && node.props.section === 'delivery'));
    } finally {
      masterQueryState = { loading: false, error: null, result: null, shown: null };
    }
  };
  const locks = tree => {
    const all = nodes(tree);
    return {
      shown: all.some(node => node.props['data-analysis-delivery'] === '1'.repeat(48)),
      compare: all.find(node => node.type === 'button' && text(node).includes('对比候选方案')).props.disabled,
      pick: all.find(node => node.type === 'button' && text(node).includes('B1')).props.disabled,
      pager: all.find(node => node.type === 'pager').props.busy,
    };
  };
  assert.deepEqual(locks(renderSection({ loading: false, error: null, result: settled, shown: settled }, false)), { shown: true, compare: false, pick: false, pager: false },
    '本节读回且外层放开：选批、对比候选与翻页可用');
  assert.deepEqual(locks(renderSection({ loading: true, error: null, result: null, shown: settled }, false)), { shown: true, compare: true, pick: true, pager: true },
    '同一分区重读进行中：屏上照常是上一次读回的批次，选批、对比候选与翻页锁住');
  assert.deepEqual(locks(renderSection({ loading: false, error: null, result: settled, shown: settled }, true)), { shown: true, compare: true, pick: true, pager: true },
    '外层值班台列表重读：本节已读回也一律锁住');
  // 本节刷新只在外层值班台列表重读期间禁用；本节读取出错、外层已读回时照常可点重试。
  const refresh = tree => nodes(tree).find(node => node.type === 'button' && node.props['aria-label'] === '刷新批次交付明细').props.disabled;
  assert.deepEqual([
    refresh(renderSection({ loading: false, error: null, result: settled, shown: settled }, false)),
    refresh(renderSection({ loading: false, error: null, result: settled, shown: settled }, true)),
    refresh(renderSection({ loading: false, error: new Error('批次交付明细暂时读不出来。'), result: null, shown: null }, false)),
  ], [false, true, false], '外层重读期间本节刷新禁用；本节出错而外层已读回时可点重试');
}
const candBatchesHeader = text(expand(h(P.Batches, { data: { summary: { before: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, after: { closed_out_batch_count: 1, completed_actual_batch_count: 0 } }, batches: [] }, selected: null, onSelect: noop }))).replace(/\s+/g, ' ');
assert(candBatchesHeader.includes('原安排 / 预计完工') && candBatchesHeader.includes('候选安排 / 完工时间'), candBatchesHeader);
// 排产时没有正式计划：原安排一侧是 facts/delivery_projection.py 的 DeliveryRequest.unbased（安排数未知、工序安排待确认），
// 按 baseline.available 写“比较基准缺失”，不当成工序安排待确认；候选一侧照常显示。
{
  const before = { completion_state: 'unknown', planned_finish: null, partial_planned_finish: null, scheduled_operation_count: null, unscheduled_operation_count: null,
    ordinary_unscheduled_operation_count: null, deferred_operation_count: null, risk: 'unknown', delay_hours: null, due_date: '2026-10-12', due_state: 'specified', due_issue: null, delivery_source: 'planned' };
  const after = { ...before, completion_state: 'complete', planned_finish: '2026-10-11T10:00:00', scheduled_operation_count: 2, unscheduled_operation_count: 0,
    ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, risk: 'on_time', delay_hours: 0 };
  const sides = { before: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, after: { closed_out_batch_count: 0, completed_actual_batch_count: 0 } };
  const row = { batch_ref: '7'.repeat(48), batch_id: 'B7', part_label: '轴', color_tier: 'neutral', before, after, delay_delta_hours: null };
  const batchTree = expand(h(P.Batches, { data: { baseline: { available: false }, summary: sides, batches: [row] }, selected: null, onSelect: noop }));
  const rowNode = nodes(batchTree).find(node => node.props['data-comparison-batch'] === row.batch_ref);
  assert.equal(rowNode.props['data-color-tier'], 'neutral');
  const badge = nodes(rowNode).find(node => node.type === 'span' && node.props['data-color-tier'] === 'neutral');
  assert(badge && badge.props.className === 'rd-badge rd-tier-neutral' && text(badge).trim() === '不可比或待排齐', '值班台逐批交期变化表渲染与决策页一致的四色影响档位徽章');
  const cells = rowNode.children.map(cell => text(cell).replace(/\s+/g, ' ').trim());
  assert.equal(cells[2], '比较基准缺失', cells.join(' | '));
  assert(cells[3].includes('工序已排齐'), cells.join(' | '));
  // 同一行的“原 / 候选交付判断”：原侧也写“比较基准缺失”，不写“交付待确认”；候选侧照常。
  assert.equal(cells[4], '比较基准缺失 / 预计按期', cells.join(' | '));
}
// 有比较基准时的逐批拖期变化（run/candidate_comparison.py 的 delivery_rows 交出 delivery_comparable）：两侧交付依据或实绩时间
// 不同写这一句；交期已清空写“未记录交期”；可比较的差值照常写数，都不写“未知”。
{
  const side = { completion_state: 'complete', planned_finish: '2026-10-11T10:00:00', partial_planned_finish: null, scheduled_operation_count: 2, unscheduled_operation_count: 0,
    ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, risk: 'on_time', delay_hours: 0, due_date: '2026-10-12', due_state: 'specified', due_issue: null, delivery_source: 'planned' };
  const cleared = { ...side, risk: 'unknown', delay_hours: null, due_date: null, due_state: 'invalid', due_issue: 'due_date_missing' };
  const sides = { before: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, after: { closed_out_batch_count: 0, completed_actual_batch_count: 1 } };
  const rows = [
    { batch_ref: '4'.repeat(48), batch_id: 'B4', part_label: '轴', color_tier: 'neutral', before: side, after: { ...side, delivery_source: 'completed_actual' }, delay_delta_hours: null, delivery_comparable: false },
    { batch_ref: '5'.repeat(48), batch_id: 'B5', part_label: '轴', color_tier: 'neutral', before: side, after: cleared, delay_delta_hours: null, delivery_comparable: true },
    { batch_ref: '6'.repeat(48), batch_id: 'B6', part_label: '轴', color_tier: 'red', before: side, after: { ...side, risk: 'overdue', delay_hours: 2 }, delay_delta_hours: 2, delivery_comparable: true },
  ];
  const tree = expand(h(P.Batches, { data: { baseline: { available: true }, summary: sides, batches: rows }, selected: null, onSelect: noop }));
  const deltas = rows.map(row => text(nodes(tree).find(node => node.props['data-comparison-batch'] === row.batch_ref).children[5]).trim());
  assert.deepEqual(deltas, ['交付依据或实绩时间不同', '未记录交期', '+2'], deltas.join(' | '));
  const tiers = rows.map(row => {
    const tr = nodes(tree).find(node => node.props['data-comparison-batch'] === row.batch_ref);
    const span = nodes(tr).find(node => node.type === 'span' && node.props['data-color-tier']);
    return [span.props.className, text(span).trim()];
  });
  assert.deepEqual(tiers, [
    ['rd-badge rd-tier-neutral', '不可比或待排齐'],
    ['rd-badge rd-tier-neutral', '不可比或待排齐'],
    ['rd-badge rd-tier-red', '新增超期'],
  ]);
}
// 值班台全部差值表：每行的原因只出现一次。“缺少可比较数值”与带原因的“不适用”正文已是“指标名：原因”，原因不另写；
// “两侧范围不同”的正文不含具体原因，原因写在正文下。行形状取自 run/decision_tradeoffs.py::tradeoff_entry。
// 两侧数值格只读这一侧自己的状态（reference_state / selected_state）：共同排齐集合为空时两侧都是“未知”
// （facts/common_completed_delivery.py 的 _summarize_common_completed），只有一侧确认零容量时只有那一侧写“不适用”。
{
  const entry = { unit: '批次', precision: 0, scope: 'common_completed_batches', source: 'archived_delivery', metric_version: 'decision-preparation-v4',
    metric_key: 'overdue_count', label: '超期批次', value: null, direction: 'neutral', compared_batch_count: 0, sample_compared_batch_refs: [], supporting_refs: [] };
  const empty = { code: 'common_completed_set_empty', message: '没有两份安排都已排齐工序的批次。' };
  const unspecified = { code: 'common_due_unspecified', message: '两份安排都已排齐工序的批次均未填写交期。' };
  const changed = { code: 'delivery_basis_changed', message: '交付依据或实绩时间不同' };
  const incomplete = { code: 'resource_evidence_incomplete', message: '归档班表、任务时间或资源身份缺项，显示可核对的已知小计。' };
  const ratio = { ...entry, unit: '%', precision: 1, scope: 'fixed_resource_window', source: 'archived_resource_calendar', metric_version: 'decision-resource-v6',
    metric_key: 'machine_utilization_ratio', label: '设备占用比例' };
  for (const [item, expected, sides] of [
    [{ ...entry, state: 'unavailable', reference_value: null, selected_value: null, reference_state: 'unavailable', selected_state: 'unavailable', reason: empty, text: '超期批次：' + empty.message }, '超期批次：' + empty.message, ['未知', '未知']],
    [{ ...entry, state: 'not_applicable', reference_value: null, selected_value: null, reference_state: 'not_applicable', selected_state: 'not_applicable', reason: unspecified, text: '超期批次：' + unspecified.message }, '超期批次：' + unspecified.message, ['不适用', '不适用']],
    [{ ...entry, state: 'not_applicable', reference_value: null, selected_value: null, reference_state: 'not_applicable', selected_state: 'not_applicable', reason: null, text: '超期批次在当前范围不适用。' }, '超期批次在当前范围不适用。', ['不适用', '不适用']],
    [{ ...entry, state: 'different_coverage', reference_value: 0, selected_value: 1, reference_state: 'complete', selected_state: 'complete', reason: changed, text: '超期批次的两侧评价范围不同，按各自范围列出。',
      compared_batch_count: 1, sample_compared_batch_refs: ['a'.repeat(48)] }, '超期批次的两侧评价范围不同，按各自范围列出。 ' + changed.message, ['0 批次', '1 批次']],
    [{ ...ratio, state: 'unavailable', reference_value: null, selected_value: null, reference_state: 'not_applicable', selected_state: 'unavailable', reason: incomplete, text: '设备占用比例：' + incomplete.message }, '设备占用比例：' + incomplete.message, ['不适用', '未知']],
  ]) {
    const tree = expand(h(P.Tradeoffs, { data: { baseline: { available: true }, tradeoffs: { benefits: [], costs: [], all_differences: [item] } } }));
    const row = nodes(tree).find(node => node.props['data-comparison-tradeoff'] === item.metric_key);
    assert.equal(text(row.children[3]), expected, item.state);
    // 比较范围计数与差值同一个集合：双方工序都已排齐的批次，不写“可对照”。
    const evidence = text(row.children[0]).replace(/\s+/g, ' ');
    assert(!evidence.includes('可对照') && evidence.includes(item.compared_batch_count ? '双方工序都已排齐 ' + item.compared_batch_count + ' 批，展示最多 3 个编号' : '比较范围与关联记录'), evidence);
    assert.deepEqual([1, 2].map(index => text(row.children[index]).trim()), sides, item.metric_key + ' ' + item.reference_state + '/' + item.selected_state);
  }
}
// R11 MINOR 5：ResourceDays 过滤全窗班表超限码，仅展示资源当日局部通知，不改写原始 day.issues。
{
  const dayIssues = [{ code: 'calendar_range_limit', message: '时间范围超过 180 天，班表未读取。' }, { code: 'calendar_fact_limit', message: '班表记录超限，未读取班表。' }, { code: 'day_local_gap', message: '当日班表缺口。' }];
  const savedIssues = JSON.stringify(dayIssues);
  const openReact = { ...react, useState: initial => [initial === false ? true : (typeof initial === 'function' ? initial() : initial), noop] };
  real.React = openReact; realContext.React = openReact;
  try {
    const pressureWs = A.Workspace({ data: { plan: { plan_ref: 'a'.repeat(48) } }, snapshotRef: 'S'.repeat(32), category: 'pressure', selected: null, onSelect: noop, onCompare: noop, navigate: noop, ownedIssues: [] });
    const pressureSec = nodes(pressureWs).find(node => node.props && node.props.section === 'pressure');
    const pressureTree = pressureSec.props.render({
      plan: { plan_ref: 'a'.repeat(48) }, time_scope: null, pressure: { state: 'partial' }, resource_common: null,
      resources: [{ kind: 'machine', resource_ref: 'm'.repeat(48), label: '车床 M1', window_metrics: { state: 'partial', operation_count: 1, available_hours: null, occupied_hours: null, span_occupied_hours: 1, utilization_ratio: null, overlap_span_hours: 0, overlap_hours: null, outside_calendar_hours: null, summed_load_hours: null, span_summed_hours: 1, demand_ratio: null, unknown_days: 1, issues: [] } }],
    }, [], 'S'.repeat(32));
    // Expand until we hit the nested Section(section === 'resource_days') before Section runs useQuery
    const findDaySection = node => {
      if (!node || typeof node !== 'object') return null;
      if (node.props && node.props.section === 'resource_days') return node;
      if (typeof node.type === 'function') return findDaySection(node.type({ ...node.props, children: node.children }));
      for (const child of node.children) { const found = findDaySection(child); if (found) return found; }
      return null;
    };
    const daySection = findDaySection(pressureTree);
    const renderedDays = expand(daySection.props.render({ pagination: { total: 1 }, resources: [{ days: [{ date: '2026-10-12', start: '2026-10-12T00:00:00', end: '2026-10-13T00:00:00', available_hours: null, occupied_hours: null, utilization_ratio: null, outside_calendar_hours: null, state: 'partial', issues: dayIssues }] }] }));
    const renderedDaysText = text(renderedDays).replace(/\s+/g, ' ');
    assert(renderedDaysText.includes('安排跨度跨非工作时段（小时）') && !renderedDaysText.includes('班外占用'), renderedDaysText);
    const dayIssueNodes = nodes(renderedDays).filter(node => node.type === 'issues');
    assert.equal(dayIssueNodes.length, 1);
    assert.deepEqual(dayIssueNodes[0].props.issues.map(i => i.code), ['day_local_gap'], 'ResourceDays 过滤全窗超限通知');
    assert.equal(JSON.stringify(dayIssues), savedIssues, '过滤不改写 DTO 原始 day.issues');
    // R21-A4：正式计划资源压力主表、详情与展开逐日共用非零量级格式，微小正工时（< 0.005 小时）分格均显示「不到 0.01」，绝不显示「0.00」。
    // 夹具对应两道真实短工序（一道跨班 0.001h 班外 + 0.001h 班内，另一道班内重叠 0.001h），满足 resource_projection.py 全部守恒不变量。
    const tinyPressureTree = pressureSec.props.render({
      plan: { plan_ref: 'a'.repeat(48) }, time_scope: null, pressure: { state: 'complete' }, resource_common: null,
      resources: [{
        kind: 'machine', resource_ref: 'm'.repeat(48), label: '车床 M-TINY',
        window_metrics: {
          state: 'complete', operation_count: 2, available_hours: 8, occupied_hours: 0.001, span_occupied_hours: 0.002,
          utilization_ratio: 0.000125, overlap_span_hours: 0.001, span_overlap_hours: 0.001, overlap_hours: 0.001,
          outside_calendar_hours: 0.001, summed_load_hours: 0.002, span_summed_hours: 0.003, demand_ratio: 0.00025,
          unknown_days: 0, issues: [],
        },
      }],
    }, [], 'S'.repeat(32));
    const tinyDaySection = findDaySection(tinyPressureTree);
    const expandWithoutNestedSection = node => {
      if (!node || typeof node !== 'object') return node;
      if (node.props && node.props.section === 'resource_days') return null;
      if (typeof node.type === 'function') return expandWithoutNestedSection(node.type({ ...node.props, children: node.children }));
      return { ...node, children: node.children.map(expandWithoutNestedSection) };
    };
    const tinyMainTree = expandWithoutNestedSection(tinyPressureTree);
    const tinyMainRow = nodes(tinyMainTree).find(node => node.type === 'tr' && node.props['data-resource-ref'] === 'm'.repeat(48));
    assert(tinyMainRow, 'Pressure 主表行存在');
    const tinyMainCells = tinyMainRow.children.slice(1, 6).map(cell => text(cell).trim());
    assert.deepEqual(tinyMainCells, ['8', '不到 0.01', '0.0%', '不到 0.01', '不到 0.01'], 'Pressure 主表行各小时列均按非零量级显示');
    assert(!tinyMainCells.some(cell => cell.includes('0.00')), tinyMainCells.join(' | '));
    const tinyDetailList = nodes(tinyMainRow).find(node => node.type === 'dl' && node.props.className === 'dy-facts');
    assert(tinyDetailList, 'PressureDetails 事实列表存在');
    const tinyDetailValues = nodes(tinyDetailList).filter(node => node.type === 'dd').map(node => text(node).trim());
    assert.deepEqual(tinyDetailValues.slice(0, 2), ['不到 0.01', '不到 0.01'], 'PressureDetails 班内工序累计与班内排程冲突均显示不到 0.01');
    assert(!tinyDetailValues.some(val => val.includes('0.00')), tinyDetailValues.join(' | '));
    const tinyDaysTree = expand(tinyDaySection.props.render({
      pagination: { total: 1 },
      resources: [{ days: [{ date: '2026-10-12', start: '2026-10-12T00:00:00', end: '2026-10-13T00:00:00', available_hours: 8, occupied_hours: 0.001, utilization_ratio: 0.000125, outside_calendar_hours: 0.001, state: 'complete', issues: [] }] }],
    }));
    const tinyDayRow = nodes(tinyDaysTree).find(node => node.type === 'tr' && node.props['data-resource-day'] === '2026-10-12');
    assert(tinyDayRow, 'ResourceDays 逐日行存在');
    const tinyDayCells = tinyDayRow.children.slice(1, 5).map(cell => text(cell).trim());
    assert.deepEqual(tinyDayCells, ['8', '不到 0.01', '0.0%', '不到 0.01'], 'ResourceDays 逐日行各小时列均按非零量级显示');
    assert(!tinyDayCells.some(cell => cell.includes('0.00')), tinyDayCells.join(' | '));
  } finally {
    real.React = react; realContext.React = react;
  }
}
// 交付/停机共用真实时间轴：跨日仍连续，零工时独立点轨，停机只标登记范围。
real.__wbRuntime.setStub('DashboardTimelineModel.js', undefined);
real.__wbRuntime.setStub('DashboardTimeline.jsx', undefined);
for (const name of ['FieldContract.js', 'PointContract.js', 'PointGanttModel.js', 'PlanGanttModel.js', 'GanttPresentation.js', 'DashboardTimelineModel.js'])
  vm.runInContext(compiledMap.get(name), realContext, { filename: path.join(app, name) });
const timelineReact = { ...react, useRef: value => ({ current: value }), useState: value => [typeof value === 'function' ? value() : value, noop],
  useMemo: fn => fn(), useEffect: noop, useLayoutEffect: noop };
realControls.TimelineZoom = 'timeline-zoom';
real.React = timelineReact;
realContext.React = timelineReact;
for (const name of ['PointGantt.jsx', 'GanttPresentationUI.jsx', 'DashboardTimeline.jsx']) vm.runInContext(compiledMap.get(name), realContext, { filename: path.join(app, name) });
const realTimelineModel = real.__wbRuntime.getModule('DashboardTimelineModel.js');
assert.strictEqual('number' in realTimelineModel, false, 'OD 31: DashboardTimelineModel 移除单行转发的 number 出口');
const realTimeline = real.__wbRuntime.getModule('DashboardTimeline.jsx').default;
const reference = id => String(id).padStart(48, '0'), stamp = (day, hour, minute = '00') => '2026-10-' + day + 'T' + hour + ':' + minute + ':00';
const planned = (id, machine, batch, start, end) => ({ task_ref: reference(id), operation_ref: reference(id + 20),
  batch_ref: reference(batch), batch_id: '批次 ' + batch, sequence: id * 10, process_label: '工序 ' + id,
  machine_ref: reference(machine), machine_label: '设备 ' + machine, operator_ref: reference(400 + id), operator_label: '人员 ' + (400 + id), source: 'internal', start, end, occupied_segments: [],
  span_hours: (Date.parse(end + 'Z') - Date.parse(start + 'Z')) / 3600000,
  ...(start === end ? { event_kind: 'point', duration_seconds: 0, occupies_resources: false } : {}) });
const timelineTasks = [
  planned(1, 200, 300, stamp(12, '22', '30'), stamp(12, '23', '30')),
  planned(2, 200, 301, stamp(12, '23', '30'), stamp(13, '00', '30')),
  planned(3, 200, 300, stamp(13, '01'), stamp(13, '01')),
  planned(4, 201, 302, stamp(12, '22'), stamp(12, '23')),
  { ...planned(5, 202, 303, stamp(13, '01'), stamp(13, '01')), machine_label: 'Lathe 2' },
];
const downtimeStop = { downtime_ref: reference(500), machine_ref: reference(200),
  start: stamp(12, '23'), end: stamp(13, '00'), recorded_at: stamp(12, '20'), reason_code: 'maintenance', reason: '保养' };
const historicStop = { downtime_ref: reference(501), machine_ref: reference(200),
  start: '2025-10-12T08:00:00', end: '2025-10-12T09:00:00', recorded_at: '2025-10-12T07:00:00', reason_code: 'maintenance', reason: '去年例行保养' };
const overlapStops = [
  { downtime_ref: reference(500), start: stamp(12, '23'), end: stamp(13, '00'),
    overlap_start: stamp(12, '23'), overlap_end: stamp(12, '23', '30'), reason_code: 'maintenance', reason: '保养', recorded_at: stamp(12, '20') },
  { downtime_ref: reference(500), start: stamp(12, '23'), end: stamp(13, '00'),
    overlap_start: stamp(12, '23', '30'), overlap_end: stamp(13, '00'), reason_code: 'maintenance', reason: '保养', recorded_at: stamp(12, '20') },
];
const timelineData = { time_scope: { range_start: stamp(12, '22'), range_end: stamp(13, '02') },
  tasks: timelineTasks,
  resources: [], resource_common: { cohort: [200, 201].map(id => ({ ref: reference(id), label: '设备 ' + id, kind: 'machine' })) },
  pagination: { section: 'timeline', number: 1, size: 20, total: 5, pages: 1 },
  overlaps: [], deliveries: [{ batch_ref: reference(300), risk: 'overdue' }, { batch_ref: reference(301), risk: 'on_time' }],
  downtimes: [] };
// 与 analysis_projection.py:214-221 一致：section === 'downtime' 仅返回正重叠时长（known_overlap_hours > 0）的计划任务与重叠源，不含零工时点工序。
const downtimeData = { time_scope: timelineData.time_scope,
  tasks: [timelineTasks[0], timelineTasks[1]],
  resources: [], resource_common: timelineData.resource_common,
  pagination: { section: 'downtime', number: 1, size: 20, total: 2, pages: 1 },
  overlaps: [timelineTasks[0], timelineTasks[1]].map((task, index) => ({
    task_ref: task.task_ref, batch_ref: task.batch_ref, batch_id: task.batch_id, process_label: task.process_label,
    source: { kind: 'registered_downtime_overlap', task_ref: task.task_ref, operation_ref: task.operation_ref,
      machine_ref: task.machine_ref, planned_start: task.start, planned_end: task.end,
      downtimes: [overlapStops[index]], overlap_hours: 0.5, known_overlap_hours: 0.5 }
  })),
  deliveries: timelineData.deliveries,
  downtimes: [historicStop, downtimeStop] };
// 值班台时间轴没有搜索：甘特事实直接取 SegmentLaneModel.laneFact，不拼正式计划甘特的搜索词；PlanGanttModel 的任务事实只供它自己的准备步骤。
assert.strictEqual('search' in realTimelineModel.prepare(timelineData).facts.items[0], false, '值班台时间轴的甘特事实不拼无用搜索词');
assert.strictEqual('taskFact' in real.__wbRuntime.getModule('PlanGanttModel.js'), false, 'PlanGanttModel.taskFact 收为模块内部函数');
const timelineBefore = JSON.stringify(timelineData), downtimeBefore = JSON.stringify(downtimeData), selectedBatches = [];
for (const [mode, sourceData] of [['delivery', timelineData], ['downtime', downtimeData]]) {
  const model = realTimelineModel.layoutPrepared(realTimelineModel.groupPrepared(realTimelineModel.prepare(sourceData)), 800);
  assert.equal(model.tasks.length, mode === 'delivery' ? 5 : 2);
  assert(model.rows.every(row => ['设备 200', '设备 201', 'Lathe 2'].includes(row.label)), '分页时间轴直接从任务列表收集设备名称，不回退为设备名称未填写');
  if (mode === 'delivery') {
    const pointOnlyRow = model.rows.find(row => row.id === reference(202));
    assert(pointOnlyRow && pointOnlyRow.point && pointOnlyRow.label === 'Lathe 2', '仅排零工时点工序、不在 resource_common.cohort 中的设备保留真实名称');
    assert(model.rows.some(row => row.point) && model.rows.filter(row => row.point).every(row => !('overlap' in row) && row.trackCount === 1), '点轨不带旧 overlap 标记且不产生分轨');
  } else {
    assert.equal(model.rows.length, 1, '设备 200 上两道序贯工序合为单轨，不制造同机冲突分轨');
    assert(model.rows.every(row => !row.point && !('overlap' in row) && row.trackCount === 1), '停机模式仅含正重叠时长工序，不含零工时点轨与分轨');
    assert.equal(realTimelineModel.wire(model.start), timelineData.time_scope.range_start, '历史停机登记不拉宽当前计划时间轴起点');
    assert.equal(realTimelineModel.wire(model.end), timelineData.time_scope.range_end, '历史停机登记不拉宽当前计划时间轴终点');
    assert.deepEqual(Array.from(model.windows.get(reference(200)), stop => stop.downtime_ref), [reference(500)], '历史停机登记不进入当前计划时间轴阴影');
  }
  const crossing = model.barLocations.get(real.__wbRuntime.getModule('SegmentLaneModel.js').barKey(reference(2), null)).item;
  assert.equal(crossing.end - crossing.start, 3600000, '跨午夜不折叠夜间');
  const timeline = expand(h(realTimeline, { data: sourceData, mode, selectedBatch: reference(300), onSelect: value => selectedBatches.push(value) }));
  assert(text(timeline).includes('本页关联'), '分页时间轴明确说明工序为当前页范围');
  const all = nodes(timeline), bands = all.filter(row => row.props.className === 'wb-gantt-axis-band');
  assert.equal(bands.length, 2); assert(bands.some(row => text(row).includes('10-13')), '跨日日期分层来自共用时间轴');
  const bar = all.find(row => row.props['data-analysis-task'] === reference(1));
  assert.equal(bar.props['data-delivery-risk'], 'overdue'); assert.equal(bar.props['aria-pressed'], true);
  assert(bar.props.style.width >= 100, '工序条宽度保持正常可辨认，不被历史停机压扁');
  // 条身纵向位置只来自 GanttPresentation.barBody.current（样式表不再写 .dy-analysis-bar 的 top / height），与画布命中同一份。
  const barBody = real.__wbRuntime.getModule('GanttPresentation.js').barBody.current;
  assert.deepEqual([bar.props.style.top, bar.props.style.height], [barBody.y, barBody.height]);
  assert.deepEqual([barBody.y, barBody.height], [7, 40]);
  assert(text(bar).includes('10 工序 1') && text(bar).includes('批次 300'), '任务主次文案不再只拼批次和工序');
  bar.props.onClick();
  if (mode === 'delivery') {
    const point = all.find(row => row.props['data-analysis-task'] === reference(3));
    assert.equal(point.props['data-point-at'], stamp(13, '01')); assert.match(point.props.className, /wb-point/);
    assert(text(timeline).includes('零工时工序'), '存在点轨时显示零工时图例');
  } else {
    assert(!text(timeline).includes('零工时工序'), '停机模式无点轨时不显示零工时图例');
  }
  const shadows = all.filter(row => row.props['data-downtime-ref']);
  assert.deepEqual(shadows.map(row => row.props['data-downtime-ref']), mode === 'downtime' ? [reference(500)] : []);
  assert(!text(timeline).includes('关键链') && !text(timeline).includes('初始计划'), '分析轴没有未经支持的链或基线含义');
}
assert.deepEqual(selectedBatches, [reference(300), reference(300)]);
// 值班台列表重读（disabled）：时间轴照常显示，点条、零工时点（含键盘逐条切换）、工序下拉与轨道点击（含重叠选单）四条选批入口都不可用。
{
  const locked = nodes(expand(h(realTimeline, { data: timelineData, mode: 'delivery', selectedBatch: reference(300), disabled: true, onSelect: value => selectedBatches.push(value) })));
  assert(text(locked[0]).includes('本页关联'), '列表重读期间时间轴照常显示');
  assert.equal(locked.find(row => row.props['data-analysis-task'] === reference(1)).props.disabled, true, '列表重读期间工序条不可点、不可键盘激活');
  assert.equal(locked.find(row => row.props['data-analysis-task'] === reference(3)).props.disabled, true, '列表重读期间零工时点不可点');
  assert.equal(locked.find(row => row.props['aria-label'] === '定位分析时间轴中的工序').props.disabled, true, '列表重读期间工序下拉不可选');
  const tracks = locked.filter(row => row.props.className === 'dy-timeline-track' && row.props.onMouseMove);
  assert(tracks.length > 0 && tracks.every(row => row.props.onClick === undefined), '列表重读期间轨道点击不选批、不开重叠选单');
  assert.deepEqual(selectedBatches, [reference(300), reference(300)], '列表重读期间没有新的选批');
}
// 值班台读整版当前正式计划：time_scope 是计划跨度，计划末端的零工时点（end_inclusive，后端照样读出）与正式计划完整视图同一口径上轴，
// 不被半开日期窗挡在轴外；有零工时点时时间轴两端留白，没有零工时点时时间轴就是计划跨度，停机窗按计划跨度挑。
{
  const SegmentLaneModel = real.__wbRuntime.getModule('SegmentLaneModel.js'), instant = real.__wbRuntime.getModule('PointGanttModel.js').instant;
  const scopeStart = instant(timelineData.time_scope.range_start), scopeEnd = instant(timelineData.time_scope.range_end);
  const endPoint = planned(7, 200, 305, timelineData.time_scope.range_end, timelineData.time_scope.range_end);
  const endPrepared = realTimelineModel.prepare({ ...timelineData, tasks: [...timelineTasks, endPoint] });
  assert.deepEqual([endPrepared.facts.range, endPrepared.facts.start, endPrepared.facts.end], [null, scopeStart, scopeEnd], '整版计划没有显式日期窗，跨度取计划跨度');
  const endModel = realTimelineModel.layoutPrepared(realTimelineModel.groupPrepared(endPrepared), 800);
  const endBar = endModel.barLocations.get(SegmentLaneModel.barKey(endPoint.task_ref, null));
  assert(endBar && endBar.item.start === scopeEnd && endModel.start < scopeStart && endModel.end > scopeEnd, '计划末端的零工时点画在留白后的时间轴内');
  // 只有一道零工时点的单点计划（计划跨度为零）：点同样上轴，时间轴围绕该点两端留白。
  const loneData = { ...timelineData, time_scope: { range_start: endPoint.start, range_end: endPoint.end }, tasks: [endPoint] };
  const lone = realTimelineModel.layoutPrepared(realTimelineModel.groupPrepared(realTimelineModel.prepare(loneData)), 800);
  assert(lone.barLocations.has(SegmentLaneModel.barKey(endPoint.task_ref, null)) && lone.start < scopeEnd && lone.end > scopeEnd, '单点计划的点同样上轴');
  // 没有零工时点：时间轴就是计划跨度本身。
  const bare = realTimelineModel.layoutPrepared(realTimelineModel.groupPrepared(realTimelineModel.prepare({ ...timelineData, tasks: [timelineTasks[0], timelineTasks[3]] })), 800);
  assert.deepEqual([bare.start, bare.end], [scopeStart, scopeEnd], '没有零工时点时时间轴就是计划跨度');
}
// 有实占段的工序逐段落到各段设备的泳道（SegmentLaneModel），设备清单与停机窗按展开后的设备建。
{
  const segment = (start, end, machine) => ({ start, end, machine: { ref: reference(machine), label: '设备 ' + machine }, operator: { ref: reference(406), label: '人员 406' } });
  const split = { ...planned(6, 200, 304, stamp(12, '22'), stamp(13, '00')), occupied_segments: [segment(stamp(12, '22'), stamp(12, '23'), 200), segment(stamp(12, '23'), stamp(13, '00'), 205)] };
  const splitData = { ...timelineData, tasks: [split], downtimes: [{ ...downtimeStop, downtime_ref: reference(502), machine_ref: reference(205) }] };
  const splitModel = realTimelineModel.layoutPrepared(realTimelineModel.groupPrepared(realTimelineModel.prepare(splitData)), 800);
  assert.equal(JSON.stringify(splitModel.rows.map(row => [row.label, row.items.map(item => item.segIndex)])), JSON.stringify([['设备 200', [0]], ['设备 205', [1]]]));
  assert.deepEqual(Array.from(splitModel.windows.get(reference(205)), stop => stop.downtime_ref), [reference(502)], '只出现在第二段的设备也有停机窗');
  const secondTitle = realTimelineModel.title(splitModel.rows[1].items[0], null, null);
  assert(secondTitle.includes('第 2 / 2 段实占：') && secondTitle.includes('设备：设备 205'), secondTitle);
  // 同一道工序三段都在设备 200：泳道生成时预计算一次 row.taskCount，渲染与悬停重绘不再扫描 SegmentLaneModel.taskCount。
  const SegmentLaneModel = real.__wbRuntime.getModule('SegmentLaneModel.js');
  const origTaskCount = SegmentLaneModel.taskCount;
  let taskCountCalls = 0;
  SegmentLaneModel.taskCount = (...args) => { taskCountCalls++; return origTaskCount(...args); };
  try {
    const thrice = { ...planned(7, 200, 305, stamp(12, '22'), stamp(13, '01')),
      occupied_segments: [[stamp(12, '22'), stamp(12, '23')], [stamp(12, '23'), stamp(13, '00')], [stamp(13, '00'), stamp(13, '01')]].map(([start, end]) => segment(start, end, 200)) };
    const thriceData = { ...timelineData, tasks: [thrice] };
    const thriceModel = realTimelineModel.layoutPrepared(realTimelineModel.groupPrepared(realTimelineModel.prepare(thriceData)), 800);
    assert.equal(thriceModel.rows[0].taskCount, 1, 'layoutPrepared 预计算每条泳道的 taskCount');
    taskCountCalls = 0;
    // Timeline 第一个初值为 null 的状态是悬停提示（其后是逐条切换到的段与重叠消歧列表，保持初值）。
    let hoverState = null, nullSlot = 0;
    const hoverReact = { ...timelineReact, useState: initial => {
      const val = typeof initial === 'function' ? initial() : initial;
      return val === null && nullSlot++ === 0 ? [hoverState, next => { hoverState = next; }] : [val, noop];
    } };
    real.React = hoverReact; realContext.React = hoverReact;
    const thriceTimeline = expand(h(realTimeline, { data: thriceData, mode: 'delivery', selectedBatch: null, onSelect: noop }));
    // thriceTimeline 内部 useMemo 跑了一次 prepare + groupPrepared + layoutPrepared（selectPrepared 1 次 + layoutPrepared 1 次 = 2 次）。
    const callsAfterInitial = taskCountCalls;
    const firstBar = nodes(thriceTimeline).find(row => row.props['data-analysis-task'] === thrice.task_ref);
    const thriceTrack = nodes(thriceTimeline).find(row => row.props.className === 'dy-timeline-track');
    // 条按钮不接指针，悬停由轨道按绘制几何命中（GanttPresentation.paintedBarsAt）：指针下是第 1 段，提示写这一段的完整信息。
    thriceTrack.props.onMouseMove({ clientX: firstBar.props.style.left + firstBar.props.style.width / 2, clientY: 20,
      currentTarget: { getBoundingClientRect: () => ({ left: 0, top: 0 }) }, target: { closest: () => null } });
    assert(hoverState && hoverState.text.includes('第 1 / 3 段实占：'), '轨道悬停命中第 1 段：' + JSON.stringify(hoverState));
    // 复用同一 data 引用触发悬停重绘（useMemo 命中缓存，仅 Timeline 渲染函数重跑）：SegmentLaneModel.taskCount 必须 0 次调用。
    const memoCache = new Map();
    let memoSlot = 0;
    const memoHoverReact = { ...hoverReact, useMemo: (fn, deps) => {
      const slot = memoSlot++, prev = memoCache.get(slot);
      if (prev && prev.deps.length === deps.length && prev.deps.every((d, i) => Object.is(d, deps[i]))) return prev.val;
      const val = fn(); memoCache.set(slot, { deps, val }); return val;
    } };
    real.React = memoHoverReact; realContext.React = memoHoverReact;
    memoSlot = 0; nullSlot = 0; expand(h(realTimeline, { data: thriceData, mode: 'delivery', selectedBatch: null, onSelect: noop }));
    taskCountCalls = 0;
    hoverState = { text: '悬停提示', x: 20, y: 30 };
    memoSlot = 0; nullSlot = 0;
    const hoveredTimeline = expand(h(realTimeline, { data: thriceData, mode: 'delivery', selectedBatch: null, onSelect: noop }));
    assert.equal(taskCountCalls, 0, '悬停重绘直接读取预计算的 row.taskCount，0 次扫描 SegmentLaneModel.taskCount');
    assert.equal(callsAfterInitial, 2, 'DashboardTimelineModel 直接复用 PlanGanttModel.layoutPrepared 的行级 taskCount，不额外复制行重算');
    const thriceRow = nodes(hoveredTimeline).find(row => row.props.className === 'dy-timeline-row');
    assert.equal(nodes(thriceRow).filter(row => row.props['data-analysis-task'] === thrice.task_ref).length, 3, '三段各画一条');
    assert.equal(text(nodes(thriceRow).find(row => row.props.className === 'dy-timeline-label').children[1]).replace(/\s+/g, ''), '1道安排', '泳道按工序计数，不把三段读成三道');
  } finally {
    SegmentLaneModel.taskCount = origTaskCount;
    real.React = timelineReact; realContext.React = timelineReact;
  }
}
// 条按钮不接指针：轨道按绘制几何（GanttPresentation.paintedBarsAt）取指针下的全部条，按选中身份（批次）去重。7 天轴 730px 下 1 分钟约 0.07px，
// 保底 1px 后相邻几分钟的条叠在同一像素：只有同一批次时点击直接打开这个批次；多个批次时悬停写重叠摘要，点击在指针附近列出各批次，选一项打开它的批次。
{
  const SegmentLaneModel = real.__wbRuntime.getModule('SegmentLaneModel.js');
  const minuteTask = (id, batch, day, minute) => planned(id, 200, batch, stamp(day, '08', String(minute).padStart(2, '0')), stamp(day, '08', String(minute + 1).padStart(2, '0')));
  const weekData = { ...timelineData, time_scope: { range_start: stamp(12, '00'), range_end: stamp(19, '00') },
    tasks: [minuteTask(11, 310, 13, 0), minuteTask(12, 310, 13, 1), minuteTask(13, 311, 13, 2), minuteTask(14, 312, 15, 0), minuteTask(15, 312, 15, 1)] };
  const weekModel = realTimelineModel.layoutPrepared(realTimelineModel.groupPrepared(realTimelineModel.prepare(weekData)), 730);
  const xOf = id => (weekModel.barLocations.get(SegmentLaneModel.barKey(reference(id), null)).item.start - weekModel.start) * 730 / (weekModel.end - weekModel.start);
  // 初值为 null 的状态依次是悬停提示、逐条切换到的段、重叠消歧列表。
  const slots = [], weekSelected = [];
  let nullSlot = 0, focusedBack = 0;
  const pickReact = { ...timelineReact, useId: () => 'pick', useState: initial => {
    const val = typeof initial === 'function' ? initial() : initial;
    if (val !== null) return [val, noop];
    const slot = nullSlot++;
    return [slots[slot] === undefined ? null : slots[slot], next => { slots[slot] = next; }];
  } };
  const renderWeek = () => { nullSlot = 0; return expand(h(realTimeline, { data: weekData, mode: 'delivery', selectedBatch: null, onSelect: value => weekSelected.push(value) })); };
  const at = x => ({ clientX: x, clientY: 40, currentTarget: { getBoundingClientRect: () => ({ left: 0, top: 0 }) }, target: { closest: () => null } });
  real.React = pickReact; realContext.React = pickReact;
  try {
    const weekTrack = nodes(renderWeek()).find(row => row.props.className === 'dy-timeline-track');
    weekTrack.props.onMouseMove(at(xOf(13) + .05));
    assert(slots[0].text.startsWith('此处重叠 2 条安排，点击后选择'), '同一像素上三条、两个批次：' + slots[0].text);
    // 条身纵向几何与绘制同一份（GanttPresentation.barBody.current，y=7、高 40）：指针在条身上方时不归条；落在停机阴影上保留停机提示，
    // 落在空白轨道上清除提示。
    const above = target => ({ ...at(xOf(13) + .05), clientY: 3, target: { closest: selector => selector === '.dy-downtime-window' ? target : null } });
    const overlapTip = slots[0];
    weekTrack.props.onMouseMove(above({}));
    assert.strictEqual(slots[0], overlapTip, '条身上方的停机阴影不被条的命中清掉提示');
    weekTrack.props.onMouseMove(above(null));
    assert.strictEqual(slots[0], null, '条身上方的空白轨道不命中条，清除提示');
    weekTrack.props.onMouseMove(at(xOf(13) + .05));
    weekTrack.props.onClick(at(xOf(15) + .05));
    assert.deepEqual(weekSelected, [reference(312)], '同一像素上两条都是一个批次，点击直接打开它');
    weekTrack.props.onClick(at(xOf(13) + .05));
    assert.deepEqual(Array.from(slots[2].options, option => option.label), ['批次 310 · 110 工序 11', '批次 311 · 130 工序 13'], '多个批次时列出各批次（每批次取指针下最早的一条）');
    slots[2] = { ...slots[2], trigger: { focus: () => focusedBack++ } };
    const options = nodes(renderWeek()).filter(row => row.props.role === 'option');
    options[1].props.onClick();
    assert.deepEqual([weekSelected, slots[2], focusedBack], [[reference(312), reference(311)], null, 1], '选一项打开它的批次，关闭列表并把焦点还给时间轴');
  } finally {
    real.React = timelineReact; realContext.React = timelineReact;
  }
}
const overlapPage = {
  ...downtimeData,
  pagination: { section: 'downtime', number: 2, size: 1, total: 2, pages: 2 },
  tasks: [timelineTasks[1]],
  overlaps: [downtimeData.overlaps[1]],
  deliveries: [timelineData.deliveries[1]],
  downtimes: [],
};
const overlapPrepared = realTimelineModel.prepare(overlapPage);
const overlapModel = realTimelineModel.layoutPrepared(realTimelineModel.groupPrepared(overlapPrepared), 800);
assert.equal(overlapModel.tasks.length, 1, '停机登记和重叠任务独立分页时，第 2 页登记列表为空仍保留本页重叠任务及阴影');
assert.deepEqual(Array.from(overlapModel.windows.get(reference(200)), stop => stop.downtime_ref), [reference(500)]);
const overlapTimeline = expand(h(realTimeline, { data: overlapPage, mode: 'downtime', selectedBatch: reference(301), onSelect: noop }));
const overlapShadows = nodes(overlapTimeline).filter(row => row.props['data-downtime-ref'] === reference(500));
const expectedRecorded = '登记时间：' + realTimelineModel.timeLabel(stamp(12, '20'));
assert.equal(overlapShadows.length, 1);
for (const shadow of overlapShadows) {
  assert(shadow.props['aria-label'].includes('停机：计划维护 · 保养') && shadow.props.title.includes('停机：计划维护 · 保养'), shadow.props.title);
  assert(shadow.props['aria-label'].includes(expectedRecorded) && shadow.props.title.includes(expectedRecorded), shadow.props.title);
  assert(!shadow.props['aria-label'].includes('未知') && !shadow.props.title.includes('未知'), shadow.props.title);
}
// 仅选停机原因未填原因说明时：时间轴显示「停机：计划维护」（不含「原因未填写」），登记依据显示「计划维护」与「原因说明 未填写」（不含「未知」）。
{
  const noDetailStop = { ...downtimeStop, machine_label: '设备 200', reason_code: 'maintenance', reason: null };
  const noDetailData = {
    ...downtimeData,
    overlaps: downtimeData.overlaps.map(row => ({
      ...row,
      source: { ...row.source, downtimes: row.source.downtimes.map(stop => ({ ...stop, reason_code: 'maintenance', reason: null })) }
    })),
    downtimes: [noDetailStop]
  };
  const noDetailTimeline = expand(h(realTimeline, { data: noDetailData, mode: 'downtime', selectedBatch: reference(300), onSelect: noop }));
  const noDetailShadow = nodes(noDetailTimeline).find(row => row.props['data-downtime-ref'] === reference(500));
  assert(noDetailShadow.props.title.startsWith('停机：计划维护\n') && !noDetailShadow.props.title.includes('原因未填写'), noDetailShadow.props.title);
  const ws = A.Workspace({ data: { plan: { plan_ref: reference(1) } }, snapshotRef: 'S'.repeat(32), category: 'downtime', selected: reference(300), onSelect: noop, onCompare: noop, navigate: noop, ownedIssues: [] });
  const downtimeSection = nodes(ws).find(node => node.props && node.props.section === 'downtime');
  const renderedDowntime = expand(downtimeSection.props.render({ ...noDetailData, plan: { plan_ref: reference(1) } }));
  const factsText = text(nodes(renderedDowntime).find(node => node.props && node.props['aria-label'] === '停机登记依据')).replace(/\s+/g, ' ');
  assert(factsText.includes('停机原因 计划维护') && factsText.includes('原因说明 未填写') && !factsText.includes('未知'), factsText);
}
// 2.1.1-C：微秒级停机（如 .100000 至 .900000）在时间轴阴影与停机登记依据中均保留秒与微秒精度，不坍缩为同一分钟。
{
  const microStop = { ...downtimeStop, machine_label: '设备 200', start: '2026-10-12T23:00:00.100000', end: '2026-10-12T23:00:00.900000', reason: '微秒点检' };
  const microData = { ...downtimeData, downtimes: [microStop], overlaps: [] };
  const microTimeline = expand(h(realTimeline, { data: microData, mode: 'downtime', selectedBatch: reference(300), onSelect: noop }));
  const microShadow = nodes(microTimeline).find(row => row.props['data-downtime-ref'] === reference(500));
  assert(microShadow.props.title.includes('2026-10-12 23:00:00.100000 至 2026-10-12 23:00:00.900000'), microShadow.props.title);
  const ws = A.Workspace({ data: { plan: { plan_ref: reference(1) } }, snapshotRef: 'S'.repeat(32), category: 'downtime', selected: reference(300), onSelect: noop, onCompare: noop, navigate: noop, ownedIssues: [] });
  const downtimeSection = nodes(ws).find(node => node.props && node.props.section === 'downtime');
  const renderedDowntime = expand(downtimeSection.props.render({ ...microData, plan: { plan_ref: reference(1) } }));
  const factsText = text(nodes(renderedDowntime).find(node => node.props && node.props['aria-label'] === '停机登记依据')).replace(/\s+/g, ' ');
  assert(factsText.includes('2026-10-12 23:00:00.100000 / 2026-10-12 23:00:00.900000'), factsText);
}
// A11：「直接重叠的工序」的原计划起止写到秒：只比停机早几十秒结束的工序也看得出为什么算重叠。
{
  const secondsData = { ...downtimeData, overlaps: downtimeData.overlaps.map(row => ({ ...row,
    source: { ...row.source, planned_start: '2026-10-12T08:30:10', planned_end: '2026-10-12T09:00:30' } })) };
  const ws = A.Workspace({ data: { plan: { plan_ref: reference(1) } }, snapshotRef: 'S'.repeat(32), category: 'downtime', selected: reference(300), onSelect: noop, onCompare: noop, navigate: noop, ownedIssues: [] });
  const downtimeSection = nodes(ws).find(node => node.props && node.props.section === 'downtime');
  const rendered = expand(downtimeSection.props.render({ ...secondsData, plan: { plan_ref: reference(1) } }));
  const overlapText = text(nodes(rendered).find(node => node.props && node.props['aria-label'] === '直接重叠工序'));
  assert(overlapText.includes('2026-10-12 08:30:10') && overlapText.includes('2026-10-12 09:00:30'), 'A11: 直接重叠的工序起止写到秒: ' + overlapText);
}
assert.equal(JSON.stringify(timelineData), timelineBefore, '展示和选择不改计划或停机数据');
assert.equal(JSON.stringify(downtimeData), downtimeBefore, '停机模式展示不改原始停机数据');
const titleModel = realTimelineModel.layoutPrepared(realTimelineModel.groupPrepared(realTimelineModel.prepare(timelineData)), 800);
const titled = (task, risk, source) => realTimelineModel.title(titleModel.rows.flatMap(row => row.items).find(item => item.task === task), risk, source);
assert(titled(timelineData.tasks[0], 'overdue', 'completed_actual').includes('批次交付：实际超期'));
assert(titled(timelineData.tasks[1], 'on_time', 'completed_actual').includes('批次交付：实际按期'));
assert(titled(timelineData.tasks[2], 'overdue', 'planned').includes('零工时工序，不占设备人员'));
const plannedLegendText = text(expand(h(realTimeline, { data: timelineData, mode: 'delivery', selectedBatch: reference(300), onSelect: noop })));
assert(plannedLegendText.includes('批次预计超期') && plannedLegendText.includes('预计按期'), plannedLegendText);
const actualTimelineData = { ...timelineData, deliveries: [{ batch_ref: reference(300), risk: 'overdue', delivery_source: 'completed_actual' }, { batch_ref: reference(301), risk: 'on_time', delivery_source: 'planned' }] };
const actualLegendText = text(expand(h(realTimeline, { data: actualTimelineData, mode: 'delivery', selectedBatch: reference(300), onSelect: noop })));
assert(actualLegendText.includes('批次超期') && actualLegendText.includes('批次按期') && !actualLegendText.includes('批次预计超期') && !actualLegendText.includes('预计按期'), actualLegendText);
// W4 R12 MINOR 3：7 天视口下 1 分钟正时长工序条与 1 分钟停机窗均保底至少 1px 可见宽，且保留真实宽度边框与文字阈值。
{
  const tinyTask = planned(90, 200, 300, '2026-10-13T08:00:00', '2026-10-13T08:01:00');
  const tinyStop = { downtime_ref: reference(590), machine_ref: reference(200),
    start: '2026-10-13T08:00:00', end: '2026-10-13T08:01:00', recorded_at: '2026-10-12T20:00:00', reason_code: 'maintenance', reason: '短停机' };
  const tinySpan = { range_start: '2026-10-12T00:00:00', range_end: '2026-10-19T00:00:00' };
  const tinyTimelineData = { ...timelineData, time_scope: tinySpan, tasks: [tinyTask],
    pagination: { section: 'downtime', number: 1, size: 20, total: 1, pages: 1 },
    overlaps: [], downtimes: [tinyStop] };
  const tinyTree = expand(h(realTimeline, { data: tinyTimelineData, mode: 'downtime', selectedBatch: null, onSelect: noop }));
  const tinyNodes = nodes(tinyTree);
  const tinyBar = tinyNodes.find(row => row.props['data-analysis-task'] === tinyTask.task_ref);
  assert.equal(tinyBar.props.style.width, 1, 'DashboardTimeline 正时长短工序条保底 1px 可见宽');
  const tinyFace = nodes(tinyBar).find(row => row.props.className === 'dy-analysis-bar-face');
  assert.equal(tinyFace.props.style.borderWidth, 0, '短工序条边框阈值仍读真实宽度');
  assert.equal(text(tinyFace).trim(), '', '短工序条文字阈值仍读真实宽度');
  const tinyShadow = tinyNodes.find(row => row.props['data-downtime-ref'] === tinyStop.downtime_ref);
  assert.equal(tinyShadow.props.style.width, 1, 'DashboardTimeline 短停机窗保底 1px 可见宽');
}
// hrs-2：值班台执行偏差明细与风险依据消费已有 basis=not_currently_evaluated，外协工时与超耗显示“不适用”，晚完工偏差保留。
{
  const extTaskRef = reference(701), intTaskRef = reference(702), planRef = reference(700);
  const actualWs = A.Workspace({
    data: { plan: { plan_ref: planRef } }, snapshotRef: 'S'.repeat(32), category: 'actual',
    selected: null, onSelect: noop, onCompare: noop, navigate: noop, ownedIssues: [],
  });
  const actualSec = nodes(actualWs).find(node => node.props && node.props.section === 'actual');
  const actualTree = expand(actualSec.props.render({
    plan: { plan_ref: planRef },
    tasks: [
      { task_ref: extTaskRef, operation_ref: reference(711), batch_id: 'B-EXT', process_label: '20 电镀' },
      { task_ref: intTaskRef, operation_ref: reference(712), batch_id: 'B-INT', process_label: '10 车削' },
    ],
    execution: [
      { source: { task_ref: extTaskRef, hours: { effective_processing_hours: null, quota_processing_hours: null, overrun: null, basis: 'not_currently_evaluated', setup_or_elapsed_hours_included: false } } },
      { source: { task_ref: intTaskRef, hours: { effective_processing_hours: null, quota_processing_hours: 2, overrun: null, basis: 'complete_report_processing_hours_vs_operation_unit_hours_times_target', setup_or_elapsed_hours_included: false } } },
    ],
  }));
  const bodyRows = nodes(actualTree).filter(node => node.type === 'tr' && node.children.some(child => child && child.type === 'td'));
  const extCells = bodyRows[0].children.map(text);
  const intCells = bodyRows[1].children.map(text);
  assert.deepEqual(extCells.slice(0, 4), ['B-EXT · 20 电镀', '不适用', '不适用', '不适用'], extCells.join(' | '));
  assert.deepEqual(intCells.slice(0, 4), ['B-INT · 10 车削', '2 小时', '未知', '暂无数据'], intCells.join(' | '));
  assert(!text(actualTree).includes('未知 小时'), '缺失工时不拼“未知 小时”');

  const extSource = {
    kind: 'execution_projection', plan_ref: planRef, task_ref: extTaskRef, operation_ref: reference(711), batch_id: 'B-EXT',
    planned_start: '2026-10-12T08:00:00', planned_end: '2026-10-12T10:00:00',
    first_actual_start: '2026-10-12T08:00:00', confirmed_finish: '2026-10-12T12:00:00',
    execution_state: 'complete', completion_basis: 'complete_reports', data_quality: 'complete', data_gaps: [],
    finish_deviation_minutes: 120, risk_codes: ['finish_late'], report_refs: [],
    hours: { effective_processing_hours: null, quota_processing_hours: null, overrun: null, basis: 'not_currently_evaluated', setup_or_elapsed_hours_included: false },
  };
  const evidenceTree = expand(h(realEvidence.Evidence, { source: extSource }));
  const facts = new Map(nodes(evidenceTree).filter(n => n.type === 'div' && n.children[0]?.type === 'dt').map(n => [text(n.children[0]), text(n.children[1])]));
  assert.equal(facts.get('有效加工小时'), '不适用');
  assert.equal(facts.get('定额加工小时'), '不适用');
  assert.equal(facts.get('是否超耗'), '不适用');
  assert.equal(facts.get('完工偏差（分钟）'), '120');

  // 部分未知工时保真：已知超耗但存在待补报工时，有效加工小时保持 null 并在对照表与证据面板如实展示「已知小计 X 小时（另有 N 条待补）」，
  // 合法 0 小计与全未知待补同样不混淆，且不把 known_effective_processing_hours / unknown_hour_reports 塞进「其他记录项」。
  const partialOverrunRef = reference(703), zeroKnownRef = reference(704), allUnknownRef = reference(705);
  const partialTree = expand(actualSec.props.render({
    plan: { plan_ref: planRef },
    tasks: [
      { task_ref: partialOverrunRef, operation_ref: reference(713), batch_id: 'B-P1', process_label: '10 铣削' },
      { task_ref: zeroKnownRef, operation_ref: reference(714), batch_id: 'B-P2', process_label: '20 磨削' },
      { task_ref: allUnknownRef, operation_ref: reference(715), batch_id: 'B-P3', process_label: '30 钻孔' },
    ],
    execution: [
      { source: { task_ref: partialOverrunRef, hours: { effective_processing_hours: null, known_effective_processing_hours: 12.5, unknown_hour_reports: 1, quota_processing_hours: 10, overrun: true, basis: 'reported_processing_hours_vs_frozen_plan_quota', setup_or_elapsed_hours_included: false } } },
      { source: { task_ref: zeroKnownRef, hours: { effective_processing_hours: null, known_effective_processing_hours: 0, unknown_hour_reports: 2, quota_processing_hours: 4, overrun: null, basis: 'reported_processing_hours_vs_frozen_plan_quota', setup_or_elapsed_hours_included: false } } },
      { source: { task_ref: allUnknownRef, hours: { effective_processing_hours: null, known_effective_processing_hours: null, unknown_hour_reports: 2, quota_processing_hours: 4, overrun: null, basis: 'reported_processing_hours_vs_frozen_plan_quota', setup_or_elapsed_hours_included: false } } },
    ],
  }));
  const partialRows = nodes(partialTree).filter(node => node.type === 'tr' && node.children.some(child => child && child.type === 'td')).map(tr => tr.children.map(text));
  assert.deepEqual(partialRows[0].slice(0, 4), ['B-P1 · 10 铣削', '10 小时', '已知小计 12.50 小时（另有 1 条待补）', '已确认超耗'], partialRows[0].join(' | '));
  assert.deepEqual(partialRows[1].slice(0, 4), ['B-P2 · 20 磨削', '4 小时', '已知小计 0 小时（另有 2 条待补）', '暂无数据'], partialRows[1].join(' | '));
  assert.deepEqual(partialRows[2].slice(0, 4), ['B-P3 · 30 钻孔', '4 小时', '未知（另有 2 条待补）', '暂无数据'], partialRows[2].join(' | '));

  const partialEvidenceTree = expand(h(realEvidence.Evidence, {
    source: {
      kind: 'execution_projection', plan_ref: planRef, task_ref: partialOverrunRef, operation_ref: reference(713), batch_id: 'B-P1',
      planned_start: '2026-10-12T08:00:00', planned_end: '2026-10-12T10:00:00',
      execution_state: 'partial', completion_basis: null, data_quality: 'incomplete', data_gaps: [],
      finish_deviation_minutes: null, risk_codes: ['processing_hours_overrun'], report_refs: [],
      hours: { effective_processing_hours: null, known_effective_processing_hours: 12.5625, unknown_hour_reports: 1, quota_processing_hours: 10, overrun: true, basis: 'reported_processing_hours_vs_frozen_plan_quota', setup_or_elapsed_hours_included: false },
    },
  }));
  const partialEvidenceText = text(partialEvidenceTree);
  assert(partialEvidenceText.includes('已知小计 12.56 小时（另有 1 条待补）'), partialEvidenceText);
  assert(!partialEvidenceText.includes('其他记录项'), 'known_effective_processing_hours 与 unknown_hour_reports 不得跌入其他记录项');
  const subtotalSpans = nodes(partialEvidenceTree).filter(node => node.type === 'span' && text(node).includes('已知小计 12.56 小时（另有 1 条待补）'));
  assert(subtotalSpans.length >= 1 && subtotalSpans.every(node => node.props.title === '12.5625'), '已知工时小计悬停 title 保留精确十进制原值');
  const zeroSubtotalTree = expand(h(realEvidence.Evidence, {
    source: {
      kind: 'execution_projection', plan_ref: planRef, task_ref: zeroKnownRef, operation_ref: reference(714), batch_id: 'B-P2',
      hours: { effective_processing_hours: null, known_effective_processing_hours: 0, unknown_hour_reports: 2, quota_processing_hours: 4, overrun: null, basis: 'reported_processing_hours_vs_frozen_plan_quota', setup_or_elapsed_hours_included: false },
    },
  }));
  const zeroSpans = nodes(zeroSubtotalTree).filter(node => node.type === 'span' && text(node).includes('已知小计 0 小时（另有 2 条待补）'));
  assert(zeroSpans.length >= 1 && zeroSpans.every(node => node.props.title === '0'), '合法 0 小时小计同样保留精确 title');
  const extEvidenceTree = expand(h(realEvidence.Evidence, {
    source: {
      kind: 'execution_projection', plan_ref: planRef, task_ref: allUnknownRef, operation_ref: reference(715), batch_id: 'B-P3',
      hours: { effective_processing_hours: null, known_effective_processing_hours: null, unknown_hour_reports: 0, quota_processing_hours: null, overrun: null, basis: 'not_currently_evaluated', setup_or_elapsed_hours_included: false },
    },
  }));
  const extSpans = nodes(extEvidenceTree).filter(node => node.type === 'span' && text(node) === '不适用');
  assert(extSpans.length >= 1 && extSpans.every(node => node.props.title === undefined), '纯外协不适用不产生数字 title');
}
console.log('analysis UI source evidence contracts passed');

async function currentMasterDownloadCount() {
  // Fetch-level answer: the real MasterOverviewAPI and transport check the attachment, CSV bytes, backend filename and the two business headers.
  let headerCount = '3';
  const token = 'S'.repeat(32), filename = '基础资料待维护项.csv';
  const downloadWindow = {};
  const fetch = routeFetch({ 'GET /api/workbench/v1/master-overview/export': () => file(Uint8Array.from([0xef, 0xbb, 0xbf, 0x61]), 'text/csv; charset=utf-8',
    { 'Content-Disposition': "attachment; filename*=UTF-8''" + encodeURIComponent(filename), 'X-Workbench-Snapshot-Ref': token, 'X-Workbench-Row-Count': headerCount }) });
  const downloadContext = vm.createContext({ window: downloadWindow }); browser(downloadContext, fetch); loadTransport(downloadContext);
  vm.runInContext(compiledMap.get('MasterOverviewAPI.js'), downloadContext, { filename: path.join(app, 'MasterOverviewAPI.js') });
  const api = downloadContext.__wbRuntime.getModule('MasterOverviewAPI.js'), validScope = APSMasterOverviewContract.scope({}), first = await api.export(validScope, token);
  assert.equal(first.count, 3, '下载条数采用本次响应，不再依赖上次列表数量'); assert.equal(first.filename, filename, '文件名取后端附件头');
  assert.equal(fetch.calls.at(-1).query.snapshot_ref, token);
  headerCount = '0';
  assert.equal((await api.export(validScope, token)).count, 0, '当前筛选允许下载空清单');
  headerCount = '-1';
  await assert.rejects(api.export(validScope, token), /导出范围/);
}
currentMasterDownloadCount().catch(error => { console.error(error); process.exitCode = 1; });
