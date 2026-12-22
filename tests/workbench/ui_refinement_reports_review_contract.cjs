'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const root = path.resolve(__dirname, '../..'), base = path.join(root, 'frontend/workbench/app');
const React = { createElement: (type, props, ...children) => ({ type, props: props || {}, children }), Fragment: 'fragment', createContext: () => ({}) };
const workbenchFormatStub = {
  number: (value) => value == null ? '未知' : String(value),
  // 与真 WorkbenchFormat.dateTime 一样：格式不对就抛错，不静默原样返回。
  dateTime: value => { if (value == null) return '未知'; if (!/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/.test(value)) throw new TypeError('无法显示：日期时间格式不正确。'); return value.replace('T', ' '); },
  hours: value => String(value) + ' 小时'
};
const workbenchTermsStub = { report_actions: {}, outcomes: { unavailable: '此功能尚未开通。' },
  arrangement_executors: { supplier: '外协供应商', unassigned_supplier: '未指定外协供应商', not_applicable: '不适用' } };
const controlMocks = { Issues: function Issues() {} };
// 已落定的读取：当前结果就是展示值（useQuery 在 result 非空时 shown === result）。
const settledQuery = result => ({ loading: false, error: null, result, shown: result });
const WorkbenchReference = function WorkbenchReference() {};
const context = {
  React,
  AbortController,
  window: {
    React,
    __wbStubs: {
      'ResourceControls.jsx': controlMocks,
      'WorkbenchFormat.js': workbenchFormatStub,
      'WorkbenchTerms.js': workbenchTermsStub,
      'DashboardContract.js': { categories: { external: '外协', actual: '现场' } },
      'WorkbenchReferences.jsx': { WorkbenchReference, default: { WorkbenchReference } },
    },
  },
};
vm.createContext(context);
const files = ['shared/session/async-action.js', 'ResourceControls.jsx', 'ReportEvidence.jsx', 'ArrangementExecutor.js', 'ReportTable.jsx', 'ReportControls.jsx', 'CalibrationControls.jsx', 'DashboardPanels.jsx', 'ReportAPI.js', 'ReportDetail.jsx', 'ReportWorkspace.jsx', 'ReportCatalog.jsx', 'ReviewChartViews.jsx', 'ReviewCharts.jsx'];
const built = compile({
  sources: files.map(file => ({ path: file, code: fs.readFileSync(path.join(base, file), 'utf8') })), check_combined: true });
for (const output of built.outputs) {
  if (['ReportAPI.js', 'ReportDetail.jsx', 'ReportWorkspace.jsx', 'ReportCatalog.jsx', 'ReviewCharts.jsx'].includes(output.path)) continue;
  const mod = vm.runInContext(output.code, context, { filename: path.join(base, output.path) });
  if (output.path.endsWith('ResourceControls.jsx')) {
    controlMocks.MetricValue = mod.MetricValue;
    context.__wbRuntime.setStub('ResourceControls.jsx', controlMocks);
  }
}
const E = context.__wbRuntime.getModule('ReportEvidence.jsx'), T = context.__wbRuntime.getModule('ReportTable.jsx');
const ReportControls = context.__wbRuntime.getModule('ReportControls.jsx');
const CalibrationControls = context.__wbRuntime.getModule('CalibrationControls.jsx');
const DashboardPanels = context.__wbRuntime.getModule('DashboardPanels.jsx');
assert.equal(E.noFeedback({ production_reports: 0 }), true);
for (const summary of [{ production_reports: 1 }, { production_reports: null }, {}, null]) assert.equal(E.noFeedback(summary), false);
assert.equal(T.text(0), '0'); assert.equal(T.text(null), '未知');
const missing = E.actualValue(null, true);
assert.equal(missing.props['aria-label'], '暂无现场数据');
assert.equal(missing.children.join(''), '—');
assert.equal(E.actualValue(0, true), '0'); assert.equal(E.actualValue(null, false), '未知');
function nodes(value) {
  if (Array.isArray(value)) return value.flatMap(nodes);
  return value && typeof value === 'object' ? [value, ...nodes(value.children)] : [];
}
function visibleText(value) {
  if (Array.isArray(value)) return value.map(visibleText).join('');
  if (value && typeof value === 'object') return value.type === WorkbenchReference ? '' : visibleText(value.children);
  return value == null ? '' : String(value);
}
const calls = [];
controlMocks.Pager = () => null;
const reportPage = ReportControls.Page({ page: { number: 2, size: 10, pages: 4, total: 31 }, onChange: patch => calls.push(patch) });
assert.deepEqual(Array.from(reportPage.props.sizes), [10, 20, 50]);
reportPage.props.onSize(20); reportPage.props.onPage(3);
assert.equal(JSON.stringify(calls), '[{"page":1,"size":20},{"page":3}]');
const calibration = CalibrationControls.Page({ page: { number: 1, size: 37, pages: 2, total: 40 }, onChange() {} });
assert.deepEqual(Array.from(calibration.props.sizes), [10, 20, 37, 50]); assert.equal(calibration.props.pages, 2);
const categories = {
  external: {
    issues: [],
    unknown_count: 5,
    evaluation_gap_groups: [
      { kind: 'completed_unregistered', label: '已完工未见外协单', unit: '道', count: 2 },
      { kind: 'receipt_source_gap', label: '已登记外协单来源待核对', unit: '单', count: 3 },
    ],
    evaluation_gaps: [
      { source_ref: 'u1', kind: 'completed_unregistered', subject: '表处理（外协）（OP（2026）_0）', code: 'outsourcing_unregistered', message: '请补充物流登记。', operation: { code: 'OP（2026）_0', name: '表处理（外协）' } },
      { source_ref: 'u2', kind: 'completed_unregistered', subject: '热处理（OP（2026）_1）', code: 'supplier_missing', message: '未指定外协供应商，请补充供应商。', operation: { code: 'OP（2026）_1', name: '热处理' } },
      { source_ref: 'a', kind: 'receipt_source_gap', subject: '批次 A', code: 'association_missing', message: '关联资料缺失，请联系维护人员。' },
      { source_ref: 'b', kind: 'receipt_source_gap', subject: '批次 B', code: 'association_missing', message: '关联资料缺失，请联系维护人员。' },
      { source_ref: 'd', kind: 'receipt_source_gap', subject: '批次 D', code: 'other_missing', message: '关联资料缺失，请联系维护人员。' },
    ],
  },
  actual: { issues: [], unknown_count: 1, evaluation_gaps: [
    { source_ref: 'e', subject: '批次 E · 工序 50', code: 'unreported', message: '暂无报工记录。' }
  ] }
};
const before = JSON.stringify(categories);
const grouped = DashboardPanels.Gaps({ categories, selected: 'external' });
const groupNodes = nodes(grouped), groupText = visibleText(grouped);
assert.equal(groupNodes.filter(node => node.props && node.props['data-gap-source']).length, 5, 'Every affected record remains in the table');
assert.equal(groupNodes.filter(node => node.props && node.props['data-gap-kind']).length, 2, 'External gaps split by authoritative evaluation_gap_groups');
assert.equal(groupNodes.filter(node => node.type === 'p').length, 4, 'Only matching code and message inside same kind share one explanation');
assert(groupText.includes('外协暂无法评估 · 已完工未见外协单 2 道 · 已登记外协单来源待核对 3 单'), groupText);
assert(!groupText.includes('5 项'), 'External gaps never collapse mixed units into generic 项');
assert(groupText.includes('工序编号') && groupText.includes('工序名称') && groupText.includes('相关记录'));
assert(groupText.includes('OP（2026）_0') && groupText.includes('表处理（外协）'), 'Use separate source fields without parsing display punctuation');
assert(!groupText.includes('表处理（外协）（OP（2026）_0）'), 'Unregistered operation rows do not repeat the combined subject');
for (const gap of categories.external.evaluation_gaps.filter(g => g.kind === 'receipt_source_gap')) assert(groupText.includes(gap.subject));
assert(!groupText.includes('批次 E'));
assert.equal((groupText.match(/关联资料缺失，请联系维护人员。/g) || []).length, 2);
assert.equal(JSON.stringify(categories), before, 'Grouping must not alter source facts or counts');
assert(groupNodes.filter(node => node.type === 'details').every(node => !node.props.open), 'Start collapsed');
const allGapsTree = DashboardPanels.Gaps({ categories, selected: 'all' });
assert.equal(nodes(allGapsTree).filter(node => node.props && node.props['data-gap-source']).length, 6);
assert(visibleText(allGapsTree).includes('现场暂无法评估 · 1 项'));
const onlyOpsCategories = {
  external: {
    issues: [],
    unknown_count: 2,
    evaluation_gap_groups: [{ kind: 'completed_unregistered', label: '已完工未见外协单', unit: '道', count: 2 }],
    evaluation_gaps: categories.external.evaluation_gaps.filter(g => g.kind === 'completed_unregistered'),
  },
};
const onlyOpsText = visibleText(DashboardPanels.Gaps({ categories: onlyOpsCategories, selected: 'external' }));
assert(onlyOpsText.includes('已完工未见外协单 2 道') && !onlyOpsText.includes('已登记外协单来源待核对'), onlyOpsText);
const overviewTree = DashboardPanels.Overview({ data: null, analysis: null, loading: false, onCategory() {}, onAnalysis() {} });
const scopeByCard = Object.fromEntries(
  nodes(overviewTree).filter(node => node.props && node.props['data-overview-scope'])
    .map(node => [node.props['data-overview-scope'], visibleText(node)])
);
assert.deepEqual(scopeByCard, {
  delivery: '当前正式计划',
  pressure: '当前正式计划',
  actual: '当前正式计划',
  external: '当前正式计划 · 已登记外协单',
  downtime: '当前正式计划',
  material: '全库活跃批次',
  pending: '全库活跃',
}, 'Overview seven cards explicitly state each card scope');
const extRegTree = DashboardPanels.ExternalRegistration({
  summary: { receipt_count: 2, current_receipt_count: 1, awaiting_return_count: 1, overdue_count: 0, returned_count: 0, awaiting_confirmation_count: 0, unregistered_count: 2, source_gap_count: 1, known_risk_count: 0, risk_count: null, unregistered_due_items: [] },
  navigate() {},
});
const extCountKeys = nodes(extRegTree).filter(node => node.props && node.props['data-external-count']).map(node => node.props['data-external-count']);
assert.deepEqual(extCountKeys, ['receipt_count', 'current_receipt_count', 'awaiting_return_count', 'overdue_count', 'returned_count', 'awaiting_confirmation_count'], 'ExternalRegistration drops duplicate gap counts already owned by Gaps');
context.__wbRuntime.setStub('shared/ui/Metric.jsx', { MetricStrip: function MetricStrip() {}, Metric: function Metric() {} });
workbenchFormatStub.percent = value => String(value);
for (const count of [0, 18]) {
  const metrics = T.Metrics({topic:'delivery',summary:{production_reports:0,completion_rate:0,on_time_rate:0,
    confirmed_due:0,due:18,due_on_time:0,late_open:count,median_finish_minutes:null,finish_sample:0}});
  const late = nodes(metrics).find(node => node.props.label === '超时未确认完成');
  assert.equal(late.props.value, count);
  assert.equal(late.props.unit, '道');
  assert.equal(late.props.helper, '超过计划完工时间 10 分钟');
  assert.equal(late.props.tone, count ? 'warning' : undefined);
}
const operationDetail = { operation_ref: 'a'.repeat(48), production_report_count: 0, unknown_record_count: 0,
  known_completed_quantity: null, remaining_quantity: 5, effective_processing_hours: null,
  known_effective_processing_hours: 0, unknown_hour_events: 0 };
const narrowDetail = { ok: true, meta: { source: 'production', snapshot_ref: 'same-snapshot' },
  data: { plan: { is_current_official: true }, detail: { operation: operationDetail, records: [] } } };
context.__wbRuntime.setStub('shared/network/transport.js', {
  read: async () => narrowDetail,
  types: { csv: 'text/csv', xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' },
});
vm.runInContext(built.outputs.find(o => o.path === 'ReportAPI.js').code, context, { filename: path.join(base, 'ReportAPI.js') });
const ReportAPI = context.__wbRuntime.getModule('ReportAPI.js');
assert.equal('validate' in ReportAPI, false, 'ReportAPI 不再暴露测试专用 validate 转发');
// R3 MINOR 11: ReportTable.Table 由真实调用方显式传入表格标题，无未定义标题。
{
  const explicitTable = nodes(T.Table({
    title: '设备利用率汇总',
    data: { topic: 'utilization', columns: [{ key: 'name', label: '名称' }], rows: [{ name: 'M1' }] },
    emptyState: { title: '', hint: '' },
  }));
  const tableEl = explicitTable.find(n => n.type === T.Grid && n.props.caption === '设备利用率汇总');
  assert(tableEl, '标准表格 Grid 收到显式标题');
  assert.equal(tableEl.props.label, '报表明细表格');
}
const states = [];
let cursor = 0, readState = null;
Object.assign(React, {
  useState(initial) {
    const index = cursor++;
    if (!(index in states)) states[index] = typeof initial === 'function' ? initial() : initial;
    return [states[index], next => { states[index] = typeof next === 'function' ? next(states[index]) : next; }];
  },
  useReducer(reducer, initial) {
    const index = cursor++;
    if (!(index in states)) states[index] = initial;
    return [states[index], action => { states[index] = reducer(states[index], action); }];
  },
  useRef(initial) {
    const index = cursor++;
    if (!(index in states)) states[index] = { current: initial };
    return states[index];
  },
  useMemo(factory, dependencies) {
    const index = cursor++, old = states[index];
    if (!old || dependencies.some((value, at) => !Object.is(value, old.dependencies[at]))) states[index] = { dependencies, value: factory() };
    return states[index].value;
  },
  useEffect() {},
  useLayoutEffect() {}
});
Object.assign(workbenchTermsStub, {
  current_official: '当前正式计划',
  historical_official: '历史正式计划',
  plan_version: value => '第 ' + value + ' 版',
  data_as_of: value => '数据截至 ' + value
});
controlMocks.EmptyState = function EmptyState() { return null; };
// 其他报表只桩掉组件本身，报表中心与它共用的单步动作原语 useAsyncAction 取真实模块。
const reportCatalogStub = function ReportCatalog() { return null; };
let lastSnapshot = null;
context.__wbRuntime.setStubs({
  'WorkbenchCaption.jsx': { useCaption() {} },
  'WorkbenchPageContext.jsx': { useSnapshot(value, enabled) { if (enabled) lastSnapshot = value; }, usePageLocate: () => ({ unlockSidebar() {} }) },
  'ReviewCharts.jsx': function ReviewCharts() { return null; },
  'ReportDetail.jsx': function ReportDetail() { return null; },
  'ReportCatalog.jsx': { default: reportCatalogStub },
});
let lastQueryDeps = null, queryRuns = 0, lastQueryLoad = null;
context.__wbRuntime.setStub('shared/session/query.js', {
  useQuery: (load, deps) => {
    lastQueryLoad = load;
    if (!lastQueryDeps || deps.length !== lastQueryDeps.length || deps.some((value, index) => !Object.is(value, lastQueryDeps[index]))) {
      lastQueryDeps = deps;
      queryRuns++;
    }
    return readState;
  },
});
vm.runInContext(built.outputs.find(o => o.path === 'ReportWorkspace.jsx').code, context, { filename: path.join(base, 'ReportWorkspace.jsx') });
const { ReportWorkspace } = context.__wbRuntime.getModule('ReportWorkspace.jsx');
function renderReportWorkspace(props) {
  cursor = 0;
  let node = ReportWorkspace(props);
  while (node && typeof node.type === 'function') node = node.type(node.props);
  return node;
}
readState = {
  loading: false, error: null,
  result: {
    meta: { as_of: '2026-10-01T08:00:00', snapshot_ref: 'snap-1' },
    data: {
      plan: { plan_ref: 'a'.repeat(48), display_name: '正式计划', is_current_official: true, version: 1 },
      scope: { source: 'production' }, topic: 'delivery',
      summary: { production_reports: 1, completion_rate: 1, on_time_rate: 1, confirmed_due: 1, due: 1, due_on_time: 1, late_open: 0, median_finish_minutes: 0, finish_sample: 1 },
      choices: {}, rows: [],
      page: { number: 1, size: 20, pages: 2, total: 25, sort: [{ field: 'planned_end', direction: 'asc' }] },
      data_gaps: ['缺口一'], exports: { url: '/api/export' }
    }
  }
};
readState.shown = readState.result;
const loadedState = readState;
const initialReportTree = nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav() {} }));
const runsAfterInitial = queryRuns;
renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav() {} });
assert.equal(queryRuns, runsAfterInitial, '未改条件重绘时不重复发起报表查询');
initialReportTree.find(node => node.type === ReportControls.Scope).props.onChange(ReportAPI.scope({ source: 'production' }));
const afterSameScopeTree = nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav() {} }));
assert.equal(queryRuns, runsAfterInitial + 1, '首页以相同筛选条件再次点筛选查询时，按新提交的 scope 身份重新发起查询');
afterSameScopeTree.find(node => node.type === 'details' && node.props.className === 'rw-catalog').props.onToggle({ currentTarget: { open: true } });
const reopenedReportTree = nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav() {} }));
const initialPager = reopenedReportTree.find(node => node.type === ReportControls.Page);
assert(initialPager && initialPager.props.busy === false);
initialPager.props.onChange({ page: 2 });
// 同专题翻页：主表按专题 keep，同一专题连续读取期间 shown 保留上一次读回的结果、result 为空（useQuery 的真实语义）。
readState = { loading: true, error: null, result: null, shown: loadedState.result };
const pagingTree = nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav() {} }));
const pagingSort = pagingTree.find(node => node.type === ReportControls.Sort);
const limitationsDetails = pagingTree.find(node => node.type === 'details' && node.props.className === 'rw-limitations');
const catalogDetails = pagingTree.find(node => node.type === 'details' && node.props.className === 'rw-catalog');
assert(pagingSort && pagingSort.props.state.page === 2, 'Sort remains mounted with updated page state while loading');
assert(limitationsDetails && catalogDetails && catalogDetails.props.open === true, 'Details shells remain mounted and preserve open state while loading');
// 其他报表绑父报表最近一次落定的读取：父报表读取期间（含主表专题保留值已清空）子表沿用那次读取的范围与票，只随 parentBusy 锁住。
const catalogBinding = tree => { const node = tree.find(item => item.type === reportCatalogStub); return node && { snapshot: node.props.snapshot, parentBusy: node.props.parentBusy }; };
assert.deepEqual(catalogBinding(initialReportTree), { snapshot: 'snap-1', parentBusy: false });
assert.deepEqual(catalogBinding(pagingTree), { snapshot: 'snap-1', parentBusy: true }, '同票翻页读取期间子表沿用同一张票并锁住');
// 第 2 页读回后换专题：keep 换了，shown 随之清空。
readState = settledQuery({ ...loadedState.result, data: { ...loadedState.result.data, page: { ...loadedState.result.data.page, number: 2 } } });
nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav() {} })).find(node => node.type === ReportControls.Tabs).props.onChange('records');
readState = { loading: true, error: null, result: null, shown: null };
const loadingReportTree = nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav() {} }));
const loadingPager = loadingReportTree.find(node => node.type === ReportControls.Page);
assert(loadingPager && loadingPager.props.busy === true && loadingPager.props.page.number === 1 && loadingPager.props.page.size === 20, 'Pager remains mounted while loading the new topic');
assert.deepEqual(catalogBinding(loadingReportTree), { snapshot: 'snap-1', parentBusy: true }, '主表没有展示保留值的读取期间，子表照样沿用最近一次落定的票并锁住');
const limitationsNote = tree => visibleText(nodes(tree.find(node => node.type === 'details' && node.props.className === 'rw-limitations')).find(node => node.type === 'p'));
assert.equal(limitationsNote(loadingReportTree), '正在读取统计说明与待补资料。', '还没有展示值的读取期间才说正在读取');
// R8（表 A）：同一专题翻页读取期间，主表、指标条和图表继续画上一次读回的结果（shown），主表不卸载、标忙；
// 翻页、排序、换专题、导出、图表钻取一律消费当前结果（result），读取期间全部禁用。
{
  const byType = (tree, type) => tree.find(node => node.type === type);
  const loadedTable = byType(reopenedReportTree, T.Table), keptTable = byType(pagingTree, T.Table);
  assert(loadedTable && loadedTable.props.busy === false, '读回稳定态主表可操作');
  assert(keptTable && keptTable.props.data === loadedState.result.data && keptTable.props.busy === true, '同专题翻页读取期间主表照画 shown 并标忙');
  assert(byType(pagingTree, T.Metrics), '同专题翻页读取期间指标条照画 shown');
  assert.equal(byType(pagingTree, controlMocks.EmptyState), undefined, '有 shown 时不叠加整块读取空态');
  assert.equal(byType(reopenedReportTree, ReportControls.Sort).props.disabled, false);
  assert.equal(byType(pagingTree, ReportControls.Sort).props.disabled, true, '读取期间排序禁用');
  assert.equal(byType(reopenedReportTree, ReportControls.Tabs).props.disabled, false);
  assert.equal(byType(pagingTree, ReportControls.Tabs).props.disabled, true, '读取期间换专题禁用');
  const keptPager = byType(pagingTree, ReportControls.Page);
  assert(keptPager.props.busy === true && keptPager.props.page === loadedState.result.data.page, '读取期间分页条锁住并显示 shown 的分页');
  const exportButton = tree => tree.find(node => node.type === ReportControls.Button && node.props.transfer === 'export');
  assert.equal(exportButton(reopenedReportTree).props.disabled, false);
  assert.equal(exportButton(pagingTree).props.disabled, true, '读取期间导出禁用');
  const charts = tree => tree.find(node => node.type && node.type.name === 'ReviewCharts');
  assert(charts(pagingTree).props.data === loadedState.result.data && charts(pagingTree).props.disabled === true && charts(pagingTree).props.loading === false,
    '图表照画 shown，钻取与资源筛选禁用');
  assert.equal(charts(reopenedReportTree).props.disabled, false);
  assert.equal(byType(loadingReportTree, T.Table), undefined, '没有 shown 时不画旧表');
  assert(byType(loadingReportTree, controlMocks.EmptyState), '没有 shown 时画读取空态');
}
pagingTree.find(node => node.props && node.props['aria-label'] === '刷新报表').props.onClick();
assert.deepEqual(catalogBinding(nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav() {} }))), { snapshot: 'snap-1', parentBusy: true },
  '原地刷新读取期间子表沿用最近一次落定的票并锁住');
// 工序详情的「查看现场记录」：计划和任务都按行上的跳转身份打开（批次结案退出的工序是它最后排入的那份计划），
// 不回退到报表所选的当前正式计划。
// 报表按计划基准筛的完工日期和资源不带进目标页：目标页按（计划、任务、工序）在整份计划里定位这一道工序，
// 带过去会把按排程行定位的这道工序筛掉、找不到任务；原报表筛选完整留在 return_to 里，返回时照原样恢复。
Object.assign(context, { document: { querySelector: () => null }, pageYOffset: 0 });
const reportFilter = { source: 'production', plan_finish_date_from: '2026-09-09', plan_finish_date_to: '2026-09-09', resource_type: 'machine', resource_ref: 'f'.repeat(48) };
readState = { ...loadedState, result: { ...loadedState.result, data: { ...loadedState.result.data, scope: reportFilter } } };
readState.shown = readState.result;
const navigations = [], onNav = (...args) => navigations.push(args);
const listedTree = nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav }));
const closedOutRow = { operation_ref: 'c'.repeat(48), task_ref: 'd'.repeat(48), task_plan_ref: 'e'.repeat(48) };
listedTree.find(node => node.props && node.props.onDetail).props.onDetail(closedOutRow.operation_ref);
const detailNode = nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav }))
  .find(node => node.props && node.props.onOpenOperation);
detailNode.props.onOpenOperation(closedOutRow.operation_ref, closedOutRow, 'field');
assert.equal(navigations.length, 1);
const [navTarget, navContext] = navigations[0];
assert.equal(navTarget, 'field');
assert.equal(navContext.plan_ref, closedOutRow.task_plan_ref);
assert.equal(navContext.task_ref, closedOutRow.task_ref);
assert.equal(JSON.stringify(navContext.scope), JSON.stringify({ plan_ref: closedOutRow.task_plan_ref }), 'The field record is located by plan, task and operation only');
assert.notEqual(navContext.plan_ref, loadedState.result.data.plan.plan_ref);
assert.equal(navContext.return_to.view, 'reports');
assert.equal(JSON.stringify(navContext.return_to.context.scope), JSON.stringify(reportFilter), 'Returning restores the full report filter');
const reportRef = 'b'.repeat(48);
detailNode.props.onOpenOperation(closedOutRow.operation_ref, closedOutRow, 'fieldgantt', reportRef);
const [ganttTarget, ganttContext] = navigations[1];
assert.equal(ganttTarget, 'fieldgantt'); assert.equal(ganttContext.report_ref, reportRef); assert.equal(ganttContext.task_ref, closedOutRow.task_ref);
assert.equal(JSON.stringify(ganttContext.scope), JSON.stringify({ plan_ref: closedOutRow.task_plan_ref, task_ref: closedOutRow.task_ref }), 'The actual gantt binds the single source task scope');
assert.equal(JSON.stringify(ganttContext.return_to.context.scope), JSON.stringify(reportFilter));
detailNode.props.onOpenOperation(closedOutRow.operation_ref, closedOutRow, 'fieldgantt');
const [plainGanttTarget, plainGanttContext] = navigations[2];
assert.equal(plainGanttTarget, 'fieldgantt'); assert.equal(plainGanttContext.report_ref, undefined);
assert.equal(JSON.stringify(plainGanttContext.scope), JSON.stringify({ plan_ref: closedOutRow.task_plan_ref, task_ref: closedOutRow.task_ref }));
// 父报表刷新期间已打开的工序详情：子读取绑正在显示的那次结果（shown）的范围、专题与票，不带父表的页码与排序——
// 刷新在途 shown 不变，详情的读取身份不变、不闪断，只随父级在途锁住；父报表读回新票才按新票重读。
{
  const detailOf = () => nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav })).find(node => node.props && node.props.onOpenOperation);
  const settledDetail = detailOf(), refreshedResult = readState.result;
  assert.equal(JSON.stringify(settledDetail.props.input), JSON.stringify({ ...ReportAPI.requestScope(reportFilter), topic: 'delivery', snapshot_ref: 'snap-1' }),
    '详情读取只绑所显示结果的范围、专题与票');
  assert.equal(settledDetail.props.busy, false);
  nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav })).find(node => node.props && node.props['aria-label'] === '刷新报表').props.onClick();
  readState = { loading: true, error: null, result: null, shown: refreshedResult };
  const refreshingDetail = detailOf();
  assert(refreshingDetail && refreshingDetail.props.operationRef === closedOutRow.operation_ref, '父报表刷新期间同一道工序的详情照常挂着');
  assert.equal(JSON.stringify(refreshingDetail.props.input), JSON.stringify(settledDetail.props.input), '刷新在途：详情读取身份不变，不重读、不闪断');
  assert.equal(refreshingDetail.props.busy, true, '刷新在途：详情随父级在途锁住');
  readState = settledQuery({ ...refreshedResult, meta: { ...refreshedResult.meta, snapshot_ref: 'snap-2' } });
  const reloadedDetail = detailOf();
  assert.equal(reloadedDetail.props.input.snapshot_ref, 'snap-2', '父报表读回新票：详情按新票重读');
  assert.equal(reloadedDetail.props.busy, false);
  readState = { ...loadedState, result: { ...loadedState.result, data: { ...loadedState.result.data, scope: reportFilter } } };
  readState.shown = readState.result;
}
// 同一工序两条逐次报工（合法 records/event_time 夹具）：打开哪一条就只标哪一条，
// 快照与下钻 return_to 持久化 selectedReport，返回恢复后精准保留第 2 条身份；无 selectedReport 时不误标首条；关闭详情后清除。
{
  const rows = [0, 1].map(index => ({ ...closedOutRow, projection_index: index, report_ref: String(index + 1).repeat(48), report_no: 'R' + index }));
  const recordsPage = { ...loadedState.result.data.page, sort: [{ field: 'event_time', direction: 'asc' }] };
  readState = settledQuery({ ...loadedState.result, data: { ...loadedState.result.data, topic: 'records', page: recordsPage, rows } });
  const mountRecords = (initialContext = { topic: 'records' }) => {
    states.length = 0;
    lastSnapshot = null;
    navigations.length = 0;
    return () => nodes(renderReportWorkspace({ initialContext, onNav }));
  };
  const reportRows = tree => {
    const table = tree.find(node => node.type === T.Table);
    const grid = T.Table(table.props);
    return nodes(T.Grid(grid.props)).filter(node => node.type === 'tr' && node.props.key !== undefined);
  };
  const buttons = tree => nodes(reportRows(tree)).filter(node => node.type === ReportControls.Button);
  const render = mountRecords();
  buttons(render())[1].props.onClick();
  const opened = render();
  assert.deepEqual(reportRows(opened).map(row => !!row.props['data-selected']), [false, true]);
  assert.deepEqual(buttons(opened).map(button => button.props['aria-expanded']), [false, true]);
  assert.equal(lastSnapshot.topic, 'records');
  assert.equal(lastSnapshot.table.sort, 'event_time');
  assert.equal(lastSnapshot.selected, closedOutRow.operation_ref);
  assert.equal(lastSnapshot.selectedReport, rows[1].report_ref, '页面快照持久化所选报工身份');
  opened.find(node => node.props && node.props.onOpenOperation).props.onOpenOperation(closedOutRow.operation_ref, closedOutRow, 'field');
  const returnContext = navigations[0][1].return_to.context;
  assert.equal(returnContext.selected, closedOutRow.operation_ref);
  assert.equal(returnContext.selectedReport, rows[1].report_ref, '下钻 return_to.context 保留 selectedReport');
  // 从下钻返回后，按 return_to.context 重新挂载，精准标中第 2 条报工而非落回第 1 条。
  const renderRestored = mountRecords(returnContext);
  const restored = renderRestored();
  assert.deepEqual(reportRows(restored).map(row => !!row.props['data-selected']), [false, true], '返回恢复精准保留第 2 条报工高亮');
  assert.deepEqual(buttons(restored).map(button => button.props['aria-expanded']), [false, true]);
  // 关闭详情后同时清除 selected 与 selectedReport。
  restored.find(node => node.props && node.props.onOpenOperation).props.onClose();
  const closed = renderRestored();
  assert.deepEqual(reportRows(closed).map(row => !!row.props['data-selected']), [false, false]);
  assert.equal(lastSnapshot.selected, null);
  assert.equal('selectedReport' in lastSnapshot, false, '关闭详情后快照不再携带 selectedReport');
  // 仅带 selected、不带 selectedReport 恢复 records 专题：详情按工序打开，但不擅自标中第 1 条报工。
  const opOnly = mountRecords({ topic: 'records', selected: closedOutRow.operation_ref })();
  assert.deepEqual(reportRows(opOnly).map(row => !!row.props['data-selected']), [false, false], '无 selectedReport 时不误标首条报工');
  assert(opOnly.find(node => node.props && node.props.onOpenOperation), '工序详情抽屉仍按 selected 正常打开');
  // 非法 selectedReport 准入拒绝（缺少 selected / selected 为 null / 非 48 位 ref）。
  for (const badCtx of [
    { topic: 'records', selectedReport: rows[1].report_ref },
    { topic: 'records', selected: null, selectedReport: rows[1].report_ref },
    { topic: 'records', selected: closedOutRow.operation_ref, selectedReport: 'bad-ref' },
  ]) {
    const badTree = mountRecords(badCtx)();
    assert(badTree.find(node => node.type === ReportControls.ErrorBox && node.props.error), '非法 selectedReport 显式报错: ' + JSON.stringify(badCtx));
  }
}
// 两处导出共用的读树工具：导出按钮、状态提示文字、错误框里的错误；turns 让已结束的导出跑完它的后续。
controlMocks.ErrorBox = function ErrorBox() { return null; };
workbenchTermsStub.download_started = name => '已交给浏览器下载：' + name;
const turns = async () => { for (let index = 0; index < 5; index++) await Promise.resolve(); };
const exportButton = tree => tree.find(node => node.type === ReportControls.Button && node.props.transfer === 'export');
const notice = tree => tree.filter(node => node.type === 'p' && node.props.role === 'status').map(visibleText).join('');
const shownError = tree => tree.find(node => node.type === controlMocks.ErrorBox).props.error;
const pendingDownloads = downloads => ({ ...ReportAPI.default, download: (url, input) => new Promise((resolve, reject) => downloads.push({ url, input, resolve, reject })) });
// 报表中心的导出：导出中状态与完成、失败提示只归发起它的那次查询。换专题、刷新、换范围都放弃在途导出——旧导出不占住导出按钮，
// 结束时不写提示，也不复位之后新发起导出的导出中状态；翻页不改导出范围，在途导出照常结束并提示当前筛选的条数。
async function workspaceExportOwnership() {
  const downloads = [];
  context.__wbRuntime.setStub('ReportAPI.js', pendingDownloads(downloads));
  states.length = 0; readState = loadedState;
  const render = () => nodes(renderReportWorkspace({ initialContext: {}, onNav() {} }));
  let tree = render();
  exportButton(tree).props.onClick(); tree = render();
  assert.equal(downloads[0].url, '/api/export');
  assert.equal(downloads[0].input.snapshot_ref, 'snap-1');
  assert.equal(exportButton(tree).props.busy, true, '发起导出后显示导出中');
  tree.find(node => node.type === ReportControls.Tabs).props.onChange('records');
  const delivery = loadedState.result.data;
  readState = { ...loadedState, result: { ...loadedState.result, data: { ...delivery, topic: 'records', page: { ...delivery.page, sort: [{ field: 'event_time', direction: 'asc' }] } } } };
  readState.shown = readState.result; tree = render();
  assert.equal(exportButton(tree).props.busy, false, '换专题后旧导出不占住导出按钮');
  exportButton(tree).props.onClick(); tree = render();
  downloads[0].resolve({ filename: '工序完成情况.csv', bytes: 1 }); await turns(); tree = render();
  assert.equal(notice(tree), '', '旧专题的导出完成不写进新专题');
  assert.equal(exportButton(tree).props.busy, true, '旧导出结束不复位新发起导出的导出中状态');
  tree.find(node => node.props && node.props['aria-label'] === '刷新报表').props.onClick(); tree = render();
  assert.equal(exportButton(tree).props.busy, false, '刷新后旧导出不占住导出按钮');
  downloads[1].reject(new Error('刷新前的导出失败')); await turns(); tree = render();
  assert.equal(shownError(tree), null, '刷新前的导出失败不写进刷新后的报表');
  exportButton(tree).props.onClick(); tree = render();
  tree.find(node => node.type === ReportControls.Scope).props.onChange({ source: 'production', batch_ref: 'b'.repeat(48) }); tree = render();
  assert.equal(exportButton(tree).props.busy, false, '换范围后旧导出不占住导出按钮');
  downloads[2].resolve({ filename: '旧范围.csv', bytes: 1 }); await turns(); tree = render();
  assert.equal(notice(tree), '', '旧范围的导出完成不写进新范围');
  exportButton(tree).props.onClick(); tree = render();
  tree.find(node => node.type === ReportControls.Page).props.onChange({ page: 2 }); tree = render();
  assert.equal(exportButton(tree).props.busy, true, '翻页不放弃在途导出');
  downloads[3].resolve({ filename: '报工记录.csv', bytes: 1 }); await turns(); tree = render();
  assert.equal(notice(tree), '已交给浏览器下载：报工记录.csv（当前筛选全部 25 项）。', '留在原查询时导出完成照常提示');
  assert.equal(exportButton(tree).props.busy, false, '导出完成复位导出中状态');
  const problem = new Error('报表导出失败');
  exportButton(tree).props.onClick(); downloads[4].reject(problem); await turns(); tree = render();
  assert.equal(notice(tree), '', '再次导出先撤下上一次的完成提示');
  assert.equal(shownError(tree), problem, '留在原查询时导出失败照常提示');
  assert.equal(exportButton(tree).props.busy, false, '导出失败复位导出中状态');
  // 409 snapshot_stale 锁死当前快照导出，切换导出格式不解开旧票锁，刷新后解锁。
  const staleErr = Object.assign(new Error('报表快照已过期'), { code: 'snapshot_stale', status: 409 });
  exportButton(tree).props.onClick(); tree = render();
  const formatSelect = tree.find(node => node.type === 'select' && node.props['aria-label'] === '导出格式');
  assert.equal(formatSelect.props.disabled, true, '导出进行中禁用格式切换');
  downloads[5].reject(staleErr); await turns(); tree = render();
  assert.equal(exportButton(tree).props.disabled, true, 'snapshot_stale 后锁死导出按钮');
  tree.find(node => node.type === 'select' && node.props['aria-label'] === '导出格式').props.onChange({ target: { value: 'xlsx' } });
  tree = render();
  assert.equal(exportButton(tree).props.disabled, true, '切换导出格式不解除旧快照锁');
  tree.find(node => node.props && node.props['aria-label'] === '刷新报表').props.onClick(); tree = render();
  assert.equal(exportButton(tree).props.disabled, false, '刷新报表后解除旧快照锁');
}
// 其他报表的 XLSX 导出：导出中状态与完成、失败提示只归发起它的那次查询。切到别的报表或改筛选条件再查询后，旧导出不占住导出按钮，
// 结束时也不把提示写进新查询、不复位之后新发起导出的导出中状态；留在原查询时完成与失败都照常提示并复位导出中状态。
async function catalogExportOwnership() {
  context.__wbRuntime.setStub('ReportCatalog.jsx', undefined);
  vm.runInContext(built.outputs.find(o => o.path === 'ReportCatalog.jsx').code, context, { filename: path.join(base, 'ReportCatalog.jsx') });
  const { default: Catalog } = context.__wbRuntime.getModule('ReportCatalog.jsx'), downloads = [];
  states.length = 0; cursor = 0;
  context.__wbRuntime.setStub('ReportAPI.js', pendingDownloads(downloads));
  context.__wbRuntime.setStub('shared/session/query.js', { useQuery: (load, [kind]) => settledQuery({
    meta: { snapshot_ref: 'catalog-' + kind },
    data: { columns: [{ key: 'batch_label', label: '批次' }], data_gaps: [], scope: { source: 'production' }, rows: [], page: { number: 1, size: 10, total: 3, sort: [{ field: 'batch_label', direction: 'asc' }] } }
  }) });
  states.length = 0;
  const render = () => { cursor = 0; return nodes(Catalog({ scope: { source: 'production', plan_ref: 'a'.repeat(48) }, snapshot: 'snap-1' })); };
  const choose = (tree, kind) => tree.find(node => node.props && node.props['aria-label'] === '其他报表').props.onChange({ target: { value: kind } });
  let tree = render();
  exportButton(tree).props.onClick(); tree = render();
  assert.equal(downloads[0].url, '/api/workbench/v1/reports/overdue/export');
  assert.equal(exportButton(tree).props.busy, true, '发起导出的报表显示导出中');
  choose(tree, 'downtime'); tree = render();
  assert.equal(exportButton(tree).props.busy, false, '切到别的报表后旧导出不占住新报表的导出按钮');
  downloads[0].resolve({ filename: '超期批次.xlsx', bytes: 1 }); await turns(); tree = render();
  assert.equal(notice(tree), '', '旧报表的导出完成不写进新报表');
  assert.equal(exportButton(tree).props.busy, false);
  exportButton(tree).props.onClick(); tree = render(); choose(tree, 'utilization');
  downloads[1].reject(new Error('停机影响导出失败')); await turns(); tree = render();
  assert.equal(shownError(tree), null, '旧报表的导出失败不写进新报表');
  assert.equal(exportButton(tree).props.busy, false);
  exportButton(tree).props.onClick(); tree = render();
  assert.equal(downloads[2].url, '/api/workbench/v1/reports/utilization/export');
  downloads[2].resolve({ filename: '资源负荷.xlsx', bytes: 1 }); await turns(); tree = render();
  assert.equal(notice(tree), '已交给浏览器下载：资源负荷.xlsx（完整范围）。', '留在原报表时导出完成照常提示');
  assert.equal(exportButton(tree).props.busy, false, '导出完成复位导出中状态');
  const problem = new Error('资源负荷导出失败');
  exportButton(tree).props.onClick(); downloads[3].reject(problem); await turns(); tree = render();
  assert.equal(shownError(tree), problem, '留在原报表时导出失败照常提示');
  assert.equal(exportButton(tree).props.busy, false, '导出失败复位导出中状态');
  const search = tree => tree.find(node => node.props && node.props['aria-label'] === '搜索报表结果').props.onClick();
  search(tree); tree = render();
  assert.equal(shownError(tree), null, '改筛选条件再查询撤下上一次导出的失败提示');
  exportButton(tree).props.onClick(); tree = render(); search(tree); tree = render();
  assert.equal(exportButton(tree).props.busy, false, '改筛选条件后旧导出不占住导出按钮');
  exportButton(tree).props.onClick(); tree = render();
  downloads[4].resolve({ filename: '旧筛选.xlsx', bytes: 1 }); await turns(); tree = render();
  assert.equal(notice(tree), '', '旧筛选的导出完成不写进新筛选');
  assert.equal(exportButton(tree).props.busy, true, '旧导出结束不复位新发起导出的导出中状态');
  downloads[5].resolve({ filename: '资源负荷.xlsx', bytes: 1 }); await turns(); tree = render();
  assert.equal(notice(tree), '已交给浏览器下载：资源负荷.xlsx（完整范围）。');
  assert.equal(exportButton(tree).props.busy, false);
  const catalogStale = Object.assign(new Error('其他报表快照已过期'), { code: 'snapshot_stale', status: 409 });
  exportButton(tree).props.onClick(); downloads[6].reject(catalogStale); await turns(); tree = render();
  assert.equal(exportButton(tree).props.disabled, true, '其他报表遇 snapshot_stale 锁死导出按钮');
  tree.find(node => node.props && node.props['aria-label'] === '刷新其他报表').props.onClick(); tree = render();
  assert.equal(exportButton(tree).props.disabled, false, '刷新其他报表后解除旧快照锁');
}
// 其他报表 → 正式执行复盘绑父报表的票：父级点「刷新报表」的读取期间子表沿用原票、导出锁住，读回后换新票。旧票的在途导出不锁住新票的导出按钮，
// 结束时完成与失败提示都不写进新票，上一张票已有的完成提示也不带到新票；同票翻页不换票，在途导出照常结束并提示。
async function catalogReviewTicketOwnership() {
  const Catalog = context.__wbRuntime.getModule('ReportCatalog.jsx').default, downloads = [];
  let ticket = 'snap-1';
  context.__wbRuntime.setStub('ReportAPI.js', pendingDownloads(downloads));
  context.__wbRuntime.setStub('shared/session/query.js', { useQuery: () => settledQuery({
    meta: { snapshot_ref: ticket },
    data: { columns: [{ key: 'batch_label', label: '批次' }], data_gaps: [], scope: { source: 'production' }, rows: [], page: { number: 1, size: 10, total: 3, sort: [{ field: 'batch_label', direction: 'asc' }] } }
  }) });
  states.length = 0;
  let parentBusy = false;
  const render = () => { cursor = 0; return nodes(Catalog({ scope: { source: 'production', plan_ref: 'a'.repeat(48) }, snapshot: ticket, parentBusy })); };
  // 父级刷新：读取期间沿用原票并标 parentBusy，读回后换成新票。返回读取期间导出按钮是否锁住。
  const refresh = next => { parentBusy = true; const locked = exportButton(render()).props.disabled; parentBusy = false; ticket = next; return locked; };
  let tree = render();
  tree.find(node => node.props && node.props['aria-label'] === '其他报表').props.onChange({ target: { value: 'official-review' } }); tree = render();
  exportButton(tree).props.onClick(); tree = render();
  assert.equal(downloads[0].url, '/api/workbench/v1/reports/official-review/export');
  assert.equal(downloads[0].input.snapshot_ref, 'snap-1');
  tree.find(node => node.type === ReportControls.Page).props.onChange({ page: 2 }); tree = render();
  assert.equal(exportButton(tree).props.busy, true, '同票翻页不放弃在途导出');
  downloads[0].resolve({ filename: '正式执行复盘.xlsx', bytes: 1 }); await turns(); tree = render();
  assert.equal(notice(tree), '已交给浏览器下载：正式执行复盘.xlsx（完整范围）。', '同票翻页后导出完成照常提示');
  assert.equal(refresh('snap-2'), true, '父级刷新读取期间子表导出锁住');
  tree = render();
  assert.equal(notice(tree), '', '上一张票的导出完成提示不带到新票');
  exportButton(tree).props.onClick(); tree = render();
  assert.equal(downloads[1].input.snapshot_ref, 'snap-2');
  assert.equal(refresh('snap-3'), true); tree = render();
  assert.equal(exportButton(tree).props.busy, false, '父级刷新换票后旧票的导出不锁住新票的导出按钮');
  downloads[1].resolve({ filename: '旧票.xlsx', bytes: 1 }); await turns(); tree = render();
  assert.equal(notice(tree), '', '旧票的导出完成不写进新票');
  assert.equal(exportButton(tree).props.busy, false);
  exportButton(tree).props.onClick(); tree = render(); refresh('snap-4'); tree = render();
  downloads[2].reject(new Error('旧票导出失败')); await turns(); tree = render();
  assert.equal(shownError(tree), null, '旧票的导出失败不写进新票');
  exportButton(tree).props.onClick(); tree = render();
  assert.equal(downloads[3].input.snapshot_ref, 'snap-4');
  assert.equal(exportButton(tree).props.busy, true);
  downloads[3].resolve({ filename: '新票.xlsx', bytes: 1 }); await turns(); tree = render();
  assert.equal(notice(tree), '已交给浏览器下载：新票.xlsx（完整范围）。', '留在新票时导出完成照常提示');
  assert.equal(exportButton(tree).props.busy, false);
}
// 其他报表的父子票门控（真实 ReportCatalog，只替换读取原语，读取身份经 useQuery 的 load 交出的请求核对）：
// 同一报表翻页、重读期间照画上一次结果（shown）不塌高，排序、翻页与导出只认当前结果（result），读取中或没有当前结果时一律锁住；
// 父报表重读期间（parentBusy）子表沿用原票不重读、照画已读回的那页，排序、翻页与导出锁住；
// 父报表读回新票当拍回到第 1 页：正式执行复盘按新票读取，普通报表放弃子表旧票重读一次，不拿旧票翻页或导出。
async function catalogTicketGateContract() {
  const Catalog = context.__wbRuntime.getModule('ReportCatalog.jsx').default, asked = [];
  let ticket = 'p1', state = null, last = null;
  context.__wbRuntime.setStub('ReportAPI.js', { ...pendingDownloads([]), catalog: (kind, input) => { asked.push({ kind, input: { ...input } }); return new Promise(() => {}); } });
  context.__wbRuntime.setStub('shared/session/query.js', { useQuery: (load, dependencies, options) => { last = { load, dependencies, options }; return state; } });
  const result = (number, snapshot) => ({ meta: { snapshot_ref: snapshot }, data: { columns: [{ key: 'batch_label', label: '批次' }], data_gaps: [], scope: { source: 'production' },
    rows: [{ batch_ref: 'b'.repeat(48), batch_label: 'B' + number }], page: { number, size: 10, pages: 3, total: 25, sort: [{ field: 'batch_label', direction: 'asc' }] } } });
  const reading = shown => ({ loading: true, error: null, result: null, shown });
  let parentBusy = false;
  const render = () => { cursor = 0; return nodes(Catalog({ scope: { source: 'production', plan_ref: 'a'.repeat(48) }, snapshot: ticket, parentBusy })); };
  const request = () => { last.load(new AbortController().signal); return asked.at(-1); };
  const pager = tree => tree.find(node => node.type === ReportControls.Page);
  const sortSelects = tree => tree.filter(node => node.type === 'select' && ['报表排序列', '报表排序方向'].includes(node.props['aria-label']));
  const table = tree => tree.find(node => node.type === T.Table);
  states.length = 0;
  state = settledQuery(result(1, 'c1'));
  let tree = render();
  assert.equal(pager(tree).props.busy, false); assert.equal(exportButton(tree).props.disabled, false);
  assert(sortSelects(tree).every(node => node.props.disabled === false), '普通报表读回后排序可用');
  pager(tree).props.onChange({ page: 2 });
  state = reading(state.result); tree = render();
  assert.equal(JSON.stringify(request().input), JSON.stringify({ source: 'production', plan_ref: 'a'.repeat(48), page: 2, size: 10, snapshot_ref: 'c1' }), '同票翻页钉住当前结果的子表票');
  assert.equal(last.options.keep, 'overdue', '同一报表的读取保留上一次结果');
  assert(table(tree) && table(tree).props.data === state.shown.data && table(tree).props.busy === true, '同报表翻页读取期间照画上一次结果并标忙，不塌高');
  assert(pager(tree).props.busy === true && pager(tree).props.page === state.shown.data.page, '读取期间分页条锁住并显示保留结果的分页');
  assert(sortSelects(tree).every(node => node.props.disabled === true), '读取期间排序锁住');
  assert.equal(exportButton(tree).props.disabled, true, '读取期间导出锁住');
  state = settledQuery(result(2, 'c1')); tree = render();
  parentBusy = true; tree = render();
  assert.equal(request().input.page, 2, '父报表重读期间沿用原票：普通报表保持当前查看状态，不抢发新请求');
  assert(table(tree) && table(tree).props.data === state.result.data, '父报表重读期间照画已读回的那页');
  assert(pager(tree).props.busy === true && exportButton(tree).props.disabled === true && sortSelects(tree).every(node => node.props.disabled === true),
    '父报表重读期间翻页、排序与导出锁住');
  parentBusy = false; ticket = 'p2'; state = reading(state.result); tree = render();
  assert.equal(JSON.stringify(request().input), JSON.stringify({ source: 'production', plan_ref: 'a'.repeat(48), page: 1, size: 10 }), '父报表读回新票：普通报表回到第 1 页、放弃子表旧票');
  assert.equal(exportButton(tree).props.disabled, true); assert.equal(pager(tree).props.busy, true);
  const refreshIdentity = last.dependencies;
  state = settledQuery(result(1, 'c2')); tree = render();
  assert.equal(JSON.stringify(last.dependencies), JSON.stringify(refreshIdentity), '同票读回后不再换读取身份');
  // 正式执行复盘：查看状态锚在父报表的票上。
  tree.find(node => node.type === 'select' && node.props['aria-label'] === '其他报表').props.onChange({ target: { value: 'official-review' } });
  state = settledQuery(result(1, 'p2')); tree = render();
  assert.equal(last.options.keep, 'official-review', '换报表种类不沿用上一种报表的保留结果');
  pager(tree).props.onChange({ page: 2 });
  state = reading(state.result); tree = render();
  assert.equal(JSON.stringify(request().input), JSON.stringify({ source: 'production', plan_ref: 'a'.repeat(48), page: 2, size: 10, snapshot_ref: 'p2', topic: 'delivery' }), '正式执行复盘同票翻页带父报表的票');
  assert.equal(exportButton(tree).props.disabled, true, '翻页读取期间导出锁住');
  state = settledQuery(result(2, 'p2')); tree = render();
  assert.equal(exportButton(tree).props.disabled, false);
  parentBusy = true; tree = render();
  assert.equal(request().input.page, 2, '父报表重读期间正式执行复盘不换票、不重读');
  assert(pager(tree).props.busy === true && pager(tree).props.page.number === 2, '父报表重读期间分页锁住、照画已读回的那页');
  assert.equal(exportButton(tree).props.disabled, true, '父报表重读期间导出锁住，不拿旧票导出');
  parentBusy = false;
  ticket = 'p3'; state = reading(null); tree = render();
  assert.equal(JSON.stringify(request().input), JSON.stringify({ source: 'production', plan_ref: 'a'.repeat(48), page: 1, size: 10, snapshot_ref: 'p3', topic: 'delivery' }), '新票落定当拍回到第 1 页按新票读取');
  assert.equal(pager(tree).props.busy, true); assert.equal(exportButton(tree).props.disabled, true, '新票读取期间分页与导出锁住');
  state = settledQuery(result(1, 'p3')); tree = render();
  assert.equal(pager(tree).props.busy, false); assert.equal(exportButton(tree).props.disabled, false, '新票读回后放开');
  // 两把锁：本表读取失败、父报表已落定时，换报表种类、提交统计起止日、搜索（含回车）、刷新与出错重试都放开，
  // 没有当前结果时排序、翻页与导出照样锁住；父报表重读期间或本表读取进行中，发起新查询一律锁住。
  const by = (view, label) => view.find(node => node.props && node.props['aria-label'] === label);
  const retry = view => view.find(node => node.type === ReportControls.Button && visibleText(node) === '刷新报表');
  const queryOpen = view => ['其他报表', '搜索报表结果', '刷新其他报表'].map(label => Boolean(by(view, label).props.disabled)).concat(retry(view) ? [Boolean(retry(view).props.disabled)] : []);
  const enter = view => { const before = last.dependencies; by(view, '搜索报表').props.onKeyDown({ key: 'Enter' }); render(); return last.dependencies.some((value, index) => !Object.is(value, before[index])); };
  by(tree, '其他报表').props.onChange({ target: { value: 'utilization' } });
  const failed = { loading: false, error: new Error('资源负荷读取失败'), result: null, shown: null };
  state = failed; tree = render();
  assert.deepEqual(queryOpen(tree), [false, false, false, false], '本表读取失败、父报表已落定：换报表种类、搜索、刷新与重试都可用');
  assert.equal(Boolean(by(tree, '读取报表范围').props.disabled), false, '本表读取失败时统计起止日照样能提交');
  assert(pager(tree).props.busy === true && exportButton(tree).props.disabled === true && sortSelects(tree).every(node => node.props.disabled === true), '没有当前结果：排序、翻页与导出锁住');
  assert.equal(enter(tree), true, '本表读取失败时回车照样按新条件重新查询');
  state = failed; parentBusy = true; tree = render();
  assert.deepEqual(queryOpen(tree), [true, true, true, true], '父报表重读期间换报表种类、搜索、刷新与重试一律锁住');
  assert.equal(Boolean(by(tree, '读取报表范围').props.disabled), true, '父报表重读期间统计起止日不能提交');
  assert.equal(enter(tree), false, '父报表重读期间回车不发起新查询');
  parentBusy = false; state = reading(null); tree = render();
  assert.deepEqual(queryOpen(tree).slice(0, 3), [true, true, true], '本表读取进行中换报表种类、搜索与刷新锁住');
  assert.equal(enter(tree), false, '本表读取进行中回车不发起新查询');
}
// M5：其他报表绑父报表最近一次落定的读取（真实 ReportWorkspace + 真实 ReportCatalog，只替换读取原语；
// 父子读取按依赖首项区分：父报表首项是范围对象，其他报表首项是报表种类）。父报表切专题或原地刷新的读取期间，
// 目录一直挂着、照画已读回的那页，报表种类、搜索条件和页码原地不动，排序、翻页与导出锁住；读回同一张票时目录不重查、页码保留；
// 读回新票回到第 1 页，普通报表不带子表旧票，报表种类与搜索条件保留。父报表读取失败撤下目录，换范围放弃所绑读取。
async function catalogFollowsSettledParentContract() {
  const Catalog = context.__wbRuntime.getModule('ReportCatalog.jsx').default, asked = [], planRef = 'a'.repeat(48);
  let parent = null, child = null, childLoad = null, childIdentity = null, childReads = 0;
  context.__wbRuntime.setStub('ReportAPI.js', { ...ReportAPI.default, catalog: (kind, input) => { asked.push({ kind, input: { ...input } }); return new Promise(() => {}); } });
  context.__wbRuntime.setStub('shared/session/query.js', { useQuery: (load, dependencies) => {
    if (typeof dependencies[0] !== 'string') return parent;
    childLoad = load;
    if (!childIdentity || dependencies.some((value, index) => !Object.is(value, childIdentity[index]))) { childIdentity = dependencies; childReads++; }
    return child;
  } });
  const parentResult = (topic, snapshot) => ({ meta: { as_of: '2026-10-01T08:00:00', snapshot_ref: snapshot }, data: { ...loadedState.result.data, topic,
    scope: { source: 'production', plan_ref: planRef }, page: { ...loadedState.result.data.page, sort: [{ field: ReportAPI.sorts[topic][0], direction: 'asc' }] } } });
  const childResult = (number, snapshot) => ({ meta: { snapshot_ref: snapshot }, data: { columns: [{ key: 'batch_label', label: '批次' }], data_gaps: [], scope: { source: 'production' },
    rows: [{ batch_ref: 'b'.repeat(48), batch_label: 'B' + number }], page: { number, size: 10, pages: 3, total: 25, sort: [{ field: 'batch_label', direction: 'asc' }] } } });
  const reading = shown => ({ loading: true, error: null, result: null, shown });
  // 目录的 hook 状态排在页面之后：和 React 一样，卸载或换 key 时丢弃，重新挂载从头开始。
  let mountedKey = null;
  const render = () => {
    cursor = 0;
    let node = ReportWorkspace({ initialContext: { catalogOpen: true }, onNav() {} });
    while (node && typeof node.type === 'function') node = node.type(node.props);
    const page = nodes(node), element = page.find(item => item.type === Catalog);
    const key = element ? 'key:' + element.props.key : null;
    if (key !== mountedKey) states.length = cursor;
    mountedKey = key;
    return { page, element, catalog: element ? nodes(Catalog(element.props)) : [] };
  };
  const childRequest = () => { childLoad(new AbortController().signal); return asked.at(-1).input; };
  const by = (tree, label) => tree.find(item => item.props && item.props['aria-label'] === label);
  const pager = view => view.catalog.find(item => item.type === ReportControls.Page);
  const locked = view => pager(view).props.busy === true && exportButton(view.catalog).props.disabled === true
    && ['报表排序列', '报表排序方向'].every(label => by(view.catalog, label).props.disabled === true);
  const unchangedChoice = view => by(view.catalog, '其他报表').props.value === 'overdue' && by(view.catalog, '搜索报表').props.value === 'B';
  states.length = 0;
  parent = settledQuery(parentResult('delivery', 'snap-1')); child = settledQuery(childResult(1, 'c1'));
  let view = render();
  assert(view.element && view.element.props.snapshot === 'snap-1' && view.element.props.parentBusy === false, '父报表落定后目录绑这次读取的票');
  assert.equal(JSON.stringify(view.element.props.scope), JSON.stringify({ source: 'production', plan_ref: planRef }), '目录绑这次读取的范围（含所读计划）');
  // 用户在目录里搜索，再翻到第 2 页。
  by(view.catalog, '搜索报表').props.onChange({ target: { value: 'B' } }); view = render();
  by(view.catalog, '搜索报表结果').props.onClick(); child = reading(child.result); view = render();
  child = settledQuery(childResult(1, 'c1')); view = render();
  pager(view).props.onChange({ page: 2 }); child = reading(child.result); view = render();
  child = settledQuery(childResult(2, 'c1')); view = render();
  assert.equal(JSON.stringify(childRequest()), JSON.stringify({ source: 'production', plan_ref: planRef, query: 'B', page: 2, size: 10, snapshot_ref: 'c1' }));
  assert.equal(locked(view), false);
  const settledReads = childReads, secondPage = child.result.data;
  // 切专题：主表换专题清空保留值，目录不卸载、照画第 2 页，只锁动作；读回同一张票时不重查、页码保留。
  view.page.find(item => item.type === ReportControls.Tabs).props.onChange('records');
  parent = reading(null); view = render();
  assert(view.element, '切专题读取期间目录不卸载');
  assert(view.element.props.snapshot === 'snap-1' && view.element.props.parentBusy === true, '切专题读取期间目录沿用上一次落定的票并锁住');
  assert.equal(childReads, settledReads, '切专题读取期间目录不重查');
  assert.equal(view.catalog.find(item => item.type === T.Table).props.data, secondPage, '切专题读取期间目录照画第 2 页');
  assert(locked(view), '切专题读取期间目录的排序、翻页与导出锁住');
  assert(unchangedChoice(view), '切专题读取期间报表种类与搜索条件原地不动');
  parent = settledQuery(parentResult('records', 'snap-1')); view = render();
  assert.equal(childReads, settledReads, '切专题读回同一张票：目录零重查');
  assert(pager(view).props.page.number === 2 && !locked(view), '切专题读回同一张票：页码保留、动作放开');
  // 原地刷新：读取期间同样不卸载、只锁动作；读回新票回到第 1 页，普通报表不带子表旧票，报表种类与搜索条件保留。
  by(view.page, '刷新报表').props.onClick();
  parent = reading(parent.result); view = render();
  assert(view.element && view.element.props.snapshot === 'snap-1' && view.element.props.parentBusy === true, '刷新读取期间目录沿用上一次落定的票并锁住');
  assert.equal(childReads, settledReads, '刷新读取期间目录不重查');
  assert(pager(view).props.page.number === 2 && locked(view), '刷新读取期间目录照画第 2 页并锁住');
  parent = settledQuery(parentResult('records', 'snap-2')); child = reading(child.result); view = render();
  assert.equal(view.element.props.snapshot, 'snap-2');
  assert.equal(childReads, settledReads + 1, '读回新票：目录重查一次');
  assert.equal(JSON.stringify(childRequest()), JSON.stringify({ source: 'production', plan_ref: planRef, query: 'B', page: 1, size: 10 }), '读回新票：回到第 1 页，不带子表旧票');
  assert(unchangedChoice(view), '读回新票：报表种类与搜索条件保留');
  child = settledQuery(childResult(1, 'c2')); view = render();
  // 父报表读取失败撤下目录，目录与统计说明都明确写出读取失败、不冒充正在读取；重试读取期间也不把失败前的票画回来。
  const notes = view => view.page.filter(item => item.type === 'p' && item.props.className === 'rw-muted').map(visibleText);
  by(view.page, '刷新报表').props.onClick();
  parent = { loading: false, error: new Error('报表读取失败'), result: null, shown: null }; view = render();
  assert.equal(view.element, undefined, '父报表读取失败撤下目录');
  assert.deepEqual(notes(view), ['报表读取失败，统计说明与待补资料暂无法显示。', '当前正式计划读取失败，其他报表暂无法打开；请先刷新报表数据。'], '父报表读取失败时明确说明失败，不显示正在读取');
  parent = reading(null); view = render();
  assert.equal(view.element, undefined, '失败后重试读取期间目录不沿用失败前的票');
  assert.deepEqual(notes(view), ['正在读取统计说明与待补资料。', '正在读取当前正式计划…'], '失败后重试读取期间才显示正在读取');
  // 换范围放弃所绑读取：新范围读回前重新展开目录，不画旧范围。
  parent = settledQuery(parentResult('records', 'snap-3')); view = render();
  assert.equal(view.element.props.snapshot, 'snap-3');
  view.page.find(item => item.type === ReportControls.Scope).props.onChange(ReportAPI.scope({ source: 'production', batch_ref: 'b'.repeat(48) }));
  parent = reading(null); view = render();
  view.page.find(item => item.type === 'details' && item.props.className === 'rw-catalog').props.onToggle({ currentTarget: { open: true } });
  view = render();
  assert.equal(view.element, undefined, '换范围后新范围读回前重新展开目录，不画旧范围');
}
// 工序详情的保画面与锁：父报表读回新票后详情按新票重读，同一道工序的上一次结果（keep）照画不闪断；
// 详情读取进行中、还没有当前结果，或父报表在途（busy）时，详情翻页、定位与跳转一律锁住。
function detailKeepAndLockContract() {
  const { ReportDetail } = context.__wbRuntime.getModule('ReportDetail.jsx'), opA = 'a'.repeat(48), opened = [];
  const operation = { ...operationDetail, batch_label: 'B1', operation_label: 'OP10', execution_label: '进行中', confirmed_finish: null, data_gaps: [], task_ref: 'd'.repeat(48), task_plan_ref: 'e'.repeat(48) };
  const records = Array.from({ length: 12 }, (_, i) => ({ operation_ref: opA, record_kind: 'report', projection_index: i, report_no: 'R-' + i, report_ref: String(i % 10).repeat(48), record_kind_label: '报工', event_time: '2026-10-01T08:00:00', recorded_at: '2026-10-01T08:00:00', correction_history: [] }));
  const kept = { meta: { snapshot_ref: 'snap-1' }, data: { detail: { operation, records } } };
  let state = null, last = null;
  context.__wbRuntime.setStub('shared/session/query.js', { useQuery: (load, dependencies, options) => { last = { dependencies, options }; return state; } });
  const render = busy => {
    cursor = 0; states.length = 0;
    const panel = ReportDetail({ operationRef: opA, input: { source: 'production', topic: 'delivery', snapshot_ref: 'snap-2' }, busy, onClose() {}, onOpenOperation: (...args) => opened.push(args), view: { page: 1, size: 10 }, onView() {} });
    return { panel, tree: nodes(panel), actions: nodes(panel.props.actions) };
  };
  const jumps = view => view.actions.filter(node => node.type === ReportControls.Button);
  const pagerOf = view => view.tree.find(node => node.type === ReportControls.Page);
  const tableOf = view => view.tree.find(node => node.type === T.Table);
  state = settledQuery(kept);
  let view = render(false);
  assert.equal(last.options.keep, opA, '详情按工序保留上一次结果');
  assert(jumps(view).length === 2 && jumps(view).every(node => node.props.disabled === false), '详情读回、父报表落定：跳转可用');
  assert.equal(pagerOf(view).props.busy, false); assert.equal(tableOf(view).props.busy, false);
  jumps(view)[0].props.onClick();
  assert.equal(opened.at(-1)[1], operation, '跳转消费详情当前结果的工序行');
  state = { loading: true, error: null, result: null, shown: kept };
  view = render(false);
  assert.equal(view.panel.props.title, 'B1 · OP10', '按新票重读期间照画同一道工序的上一次结果，不闪断');
  assert(tableOf(view) && tableOf(view).props.data.rows.length === 10, '重读期间逐次报工表照画');
  assert(jumps(view).every(node => node.props.disabled === true), '详情重读期间跳转锁住');
  assert.equal(pagerOf(view).props.busy, true, '详情重读期间翻页锁住');
  assert.equal(tableOf(view).props.busy, true, '详情重读期间定位锁住');
  state = settledQuery(kept);
  view = render(true);
  assert(jumps(view).every(node => node.props.disabled === true) && pagerOf(view).props.busy === true && tableOf(view).props.busy === true, '父报表在途：详情翻页、定位与跳转锁住');
}
// Grid 只收函数式 rowKey(row, index)：报表表格把行原样交给 Grid，不为挂键抄一份行；键取工序、资源或批次身份加投影序号（没有序号取行序）。
function gridRowKeyContract() {
  const rows = [{ resource_ref: 'r'.repeat(48), name: 'M1' }, { operation_ref: 'o'.repeat(48), projection_index: 7, name: 'M2' }];
  const grid = nodes(T.Table({ title: '资源负荷', data: { topic: 'utilization', columns: [{ key: 'name', label: '名称' }], rows } })).find(node => node.type === T.Grid);
  assert.equal(grid.props.rows, rows, '报表表格把行原样交给 Grid');
  assert.equal(typeof grid.props.rowKey, 'function');
  cursor = 0; states.length = 0;
  const keys = nodes(T.Grid(grid.props)).filter(node => node.type === 'tr' && node.props.key !== undefined).map(node => node.props.key);
  assert.deepEqual(keys, ['r'.repeat(48) + ':0', 'o'.repeat(48) + ':7'], 'Grid 按 rowKey(row, index) 挂行键');
}
// 校准采用窗的写后读关窗契约（真实 CalibrationAdoptionState + useWriteSettlement，只替换网络与离开守卫）：
// 采用确收后按回执重读期间锁住全部关闭入口；重读失败留窗，用户手动关窗经 settlement.dismiss 向操作区补交这张回执的成功提示，
// 页面没落新结果，提示不说详情已收起；补交与自动关窗共用“每张回执只交付一次”。
async function calibrationAdoptionCloseContract() {
  const { createHookHost } = require('../_support/hook_host.cjs');
  const host = createHookHost(), mounted = host.scope();
  const suggestion = { template_operation_ref: 'a'.repeat(48), template_revision: 1 }, detail = { suggestion }, rereads = [];
  const hookReact = { ...host.hooks, createElement: React.createElement, Fragment: 'fragment', createContext: () => ({}) };
  const w = vm.createContext({ console, AbortController, DOMException, setImmediate, React: hookReact, localStorage: { getItem: () => '张工', setItem() {}, removeItem() {} },
    __wbStubs: {
      'shared/network/transport.js': { requestKey: prefix => prefix + '-' + 'a'.repeat(48) },
      'WorkbenchGuards.js': { useDirtyGuard: () => 'cal-guard', confirmLeave: async () => true },
      'CalibrationAdoptionAPI.js': {
        binding: value => ({ ref: value.template_operation_ref }),
        preview: async () => ({ suggestion, validation: { can_adopt: true, issues: [] }, write_context: { write_token: 'wt' } }),
        adopt: async () => ({ ok: true, result: 'committed', receipt_ref: 'e'.repeat(32), data: { suggestion } }),
      },
    } });
  w.window = w;
  const calibrationBuilt = compile({ sources: [{ path: 'CalibrationAdoptionState.js', code: fs.readFileSync(path.join(base, 'CalibrationAdoptionState.js'), 'utf8') }], check_combined: false });
  for (const output of calibrationBuilt.outputs) vm.runInContext(output.code, w, { filename: path.join(base, output.path) });
  const { useSession } = w.__wbRuntime.getModule('CalibrationAdoptionState.js');
  const onStageRefresh = () => new Promise((resolve, reject) => rereads.push({ resolve, reject }));
  let s;
  const settle = async () => { for (let i = 0; i < 4; i++) { s = mounted.render('adoption', () => useSession({ selected: suggestion.template_operation_ref, detail, loading: false, stale: false, onStageRefresh })); mounted.flush(); await new Promise(resolve => setImmediate(resolve)); } };
  await settle();
  s.openDialog(); await settle();
  assert(s.preview, '开窗自动预检');
  await s.submit(); await settle();
  assert.equal(rereads.length, 1, '确收后按回执重读一次');
  assert.equal(s.settlement.loading, true); assert.equal(s.busy, true, '重读期间会话标忙，弹窗锁住关闭入口');
  await s.close({ guardConfirmed: true, guardOwner: s.guardOwner }); await settle();
  assert.equal(s.open, true, '重读进行中关不掉窗口');
  rereads[0].reject(Object.assign(new Error('模板列表读取失败'), { status: 500, code: 'storage_failure' })); await settle();
  assert(s.open && s.settlement.error && s.notice === null, '重读失败：留窗给刷新保存结果，操作区还没有成功提示');
  await s.close({ guardConfirmed: true, guardOwner: s.guardOwner }); await settle();
  assert.equal(s.open, false, '重读失败后手动关窗');
  assert(s.notice && s.notice.receipt.receipt_ref === 'e'.repeat(32) && s.notice.leftScope === false, '手动关窗补交这张已确收回执的成功提示，不说详情已收起');
  mounted.unmount();
}
// 写后读结算原语本身（shared/session/write-settlement.js，各宿主弹窗共用）：读回进行中 dismiss 拒绝关窗；读回成功的自动结算与
// 读回失败后的手动补交共用“每张回执只交付一次”，补交后再「刷新保存结果」读回也不重复交付；回执清空后这把锁复位，下一张回执照常交付。
async function writeSettlementDeliverOnceContract() {
  const { createHookHost } = require('../_support/hook_host.cjs');
  const host = createHookHost(), mounted = host.scope();
  const hookReact = { ...host.hooks, createElement: React.createElement, Fragment: 'fragment', createContext: () => ({}) };
  const w = vm.createContext({ console, AbortController, DOMException, setImmediate, React: hookReact, __wbStubs: {} });
  w.window = w;
  const settlementPath = 'shared/session/write-settlement.js';
  const settlementBuilt = compile({ sources: [{ path: settlementPath, code: fs.readFileSync(path.join(base, settlementPath), 'utf8') }], check_combined: false });
  for (const output of settlementBuilt.outputs) vm.runInContext(output.code, w, { filename: path.join(base, output.path) });
  const { useWriteSettlement } = w.__wbRuntime.getModule(settlementPath);
  const reads = [], settled = [], delivered = [], deliver = () => delivered.push(receipt);
  let receipt = null, s;
  const read = () => new Promise((resolve, reject) => reads.push({ resolve, reject }));
  const settle = async () => { for (let i = 0; i < 4; i++) { s = mounted.render('settlement', () => useWriteSettlement(receipt, { read, onSettled: value => settled.push(value) })); mounted.flush(); await new Promise(resolve => setImmediate(resolve)); } };
  receipt = 'r1'; await settle();
  assert.equal(reads.length, 1, '确收后按回执重读一次'); assert.equal(s.loading, true);
  assert.equal(s.dismiss(deliver), false, '读回进行中拒绝关窗'); assert.deepEqual(delivered, []);
  reads[0].resolve('v1'); await settle();
  assert.equal(s.done, true); assert.deepEqual(settled, ['v1'], '读回成功自动结算一次');
  assert.equal(s.dismiss(deliver), true, '读回后可以关窗'); assert.deepEqual(delivered, [], '自动结算交付过的回执，手动关窗不再补交');
  receipt = null; await settle();
  receipt = 'r2'; await settle();
  reads[1].reject(Object.assign(new Error('列表读取失败'), { status: 500, code: 'storage_failure' })); await settle();
  assert(!s.loading && !s.done && s.error, '读回失败留在错误态');
  assert.equal(s.dismiss(deliver), true); assert.deepEqual(delivered, ['r2'], '读回失败后手动关窗补交这张回执一次');
  assert.equal(s.dismiss(deliver), true); assert.deepEqual(delivered, ['r2'], '同一张回执不重复补交');
  s.retry(); await settle();
  reads[2].resolve('v2'); await settle();
  assert.equal(s.done, true); assert.deepEqual(settled, ['v1'], '补交过的回执再读回也不重复交付');
  receipt = null; await settle();
  receipt = 'r2'; await settle();
  reads[3].resolve('v3'); await settle();
  assert.deepEqual(settled, ['v1', 'v3'], '回执清空后锁复位，下一次确收照常交付');
  mounted.unmount();
}
function detailControlledViewContract() {
  const effects = [];
  const oldEffect = React.useEffect;
  React.useEffect = (fn, deps) => {
    const index = cursor++, old = states[index];
    if (!old || deps.some((v, i) => !Object.is(v, old.deps[i]))) { states[index] = { deps }; effects.push(fn); }
  };
  try {
    context.__wbRuntime.setStub('ReportDetail.jsx', undefined);
    context.__wbRuntime.setStubs({
      'WorkbenchDetailPanel.jsx': { default: function WorkbenchDetailPanel(props) { return { type: 'section', props, children: props.children }; } },
    });
    const records = Array.from({ length: 25 }, (_, i) => ({ record_kind: 'report', projection_index: i, report_no: 'R-' + i, record_kind_label: '报工', event_time: '2026-10-01T08:00:00', recorded_at: '2026-10-01T08:00:00', correction_history: [] }));
    context.__wbRuntime.setStub('shared/session/query.js', {
      useQuery: () => settledQuery({ data: { detail: {
        operation: { ...operationDetail, batch_label: 'B1', operation_label: 'OP10', execution_label: '进行中', confirmed_finish: null, data_gaps: [] },
        records,
      } } }),
    });
    vm.runInContext(built.outputs.find(o => o.path === 'ReportDetail.jsx').code, context, { filename: path.join(base, 'ReportDetail.jsx') });
    const { ReportDetail } = context.__wbRuntime.getModule('ReportDetail.jsx');
    states.length = 0;
    const flush = () => { while (effects.length) effects.shift()(); };
    const viewUpdates = [];
    const render = (operationRef, view) => {
      cursor = 0;
      const tree = nodes(ReportDetail({ operationRef, input: { source: 'production' }, busy: false, onClose() {}, onOpenOperation() {}, view, onView: next => viewUpdates.push(next) }));
      flush();
      return tree;
    };
    const opA = 'a'.repeat(48), opB = 'b'.repeat(48);
    const firstPager = render(opA, { page: 2, size: 20 }).find(node => node.type === ReportControls.Page);
    assert.deepEqual({ ...firstPager.props.page }, { number: 2, size: 20, total: 25, pages: 2 }, 'ReportDetail consumes controlled view directly');
    firstPager.props.onChange({ page: 1, size: 10 });
    assert.deepEqual({ ...viewUpdates.at(-1) }, { page: 1, size: 10 }, 'Pager changes report upward via onView');
    // MINOR-8：重按同一道工序（父组件将 detailView 复位为 1/10），受控 ReportDetail 立即回到 1/10，无内部副本漂移。
    const sameOpResetPager = render(opA, { page: 1, size: 10 }).find(node => node.type === ReportControls.Page);
    assert.deepEqual({ ...sameOpResetPager.props.page }, { number: 1, size: 10, total: 25, pages: 3 }, 'Re-selecting the same operationRef immediately resets pagination to 1/10');
    const switchedPager = render(opB, { page: 1, size: 10 }).find(node => node.type === ReportControls.Page);
    assert.deepEqual({ ...switchedPager.props.page }, { number: 1, size: 10, total: 25, pages: 3 }, 'Switching operationRef immediately renders controlled 1/10 view');
  } finally {
    React.useEffect = oldEffect;
  }
}
function followOfficialPlanContract() {
  const v1 = '1'.repeat(48), v2 = '2'.repeat(48), asked = [], navs = [];
  const makeState = (planRef, version, snap, extraScope = {}) => {
    const res = {
      meta: { as_of: '2026-10-01T08:00:00', snapshot_ref: snap },
      data: {
        plan: { plan_ref: planRef, display_name: '正式计划 v' + version, is_current_official: true, version },
        scope: { kind: 'execution_analysis', source: 'production', plan_ref: planRef, batch_ref: null, ...extraScope }, topic: 'delivery',
        summary: { production_reports: 1, completion_rate: 1, on_time_rate: 1, confirmed_due: 1, due: 1, due_on_time: 1, late_open: 0, median_finish_minutes: 0, finish_sample: 1 },
        choices: {}, rows: [],
        page: { number: 1, size: 20, pages: 1, total: 1, sort: [{ field: 'planned_end', direction: 'asc' }] },
        data_gaps: [], exports: { url: '/api/workbench/v1/analytics/export' }
      }
    };
    return { loading: false, error: null, result: res, shown: res };
  };
  context.__wbRuntime.setStub('ReportAPI.js', { ...ReportAPI, read: input => { asked.push({ ...input }); return Promise.resolve(readState.result); } });
  const renderWith = (initialContext, onNav = (...args) => navs.push(args)) => {
    const tree = nodes(renderReportWorkspace({ initialContext, onNav }));
    if (lastQueryLoad) lastQueryLoad(new AbortController().signal);
    return tree;
  };
  // 1) 侧栏无 plan_ref 进入（跟随当前正式计划）：读回 v1 后，页面快照、切页签、刷新报表、报错后刷新与清除筛选均不锁死旧 v1。
  states.length = 0; lastQueryDeps = null; lastSnapshot = null; asked.length = 0; navs.length = 0;
  readState = makeState(v1, 1, 'snap-v1');
  let tree = renderWith({});
  assert.equal(asked.at(-1).plan_ref, undefined, '侧栏首读不带显式 plan_ref');
  assert.equal('kind' in asked.at(-1), false);
  assert.equal(readState.result.data.scope.kind, 'execution_analysis', '投影请求范围不改写原始响应 scope');
  assert.equal(lastSnapshot && lastSnapshot.scope.plan_ref, undefined, '跟随模式页面快照不把 v1 锁进 plan_ref');
  assert.equal(lastSnapshot && ('kind' in lastSnapshot.scope), false, '页面快照剥除响应专有 kind');
  tree.find(node => node.props && node.props.id === 'analytics-view-review').props.onClick();
  assert.equal(navs.at(-1)[1].scope.plan_ref, undefined, '跟随模式切执行复盘不把 v1 锁进 plan_ref');
  assert.equal(navs.at(-1)[1].return_to.context.scope.plan_ref, undefined, '跟随模式返回上下文不把 v1 锁进 plan_ref');
  // 另一窗口发布 v2：点「刷新报表」不带旧 v1，读回 v2。
  tree.find(node => node.props && node.props['aria-label'] === '刷新报表').props.onClick();
  readState = makeState(v2, 2, 'snap-v2');
  tree = renderWith({});
  assert.equal(asked.at(-1).plan_ref, undefined, 'MINOR 6：跟随模式点击刷新报表不携带旧 v1 plan_ref');
  assert.equal(asked.at(-1).snapshot_ref, undefined, '刷新报表同时清除旧 snapshot_ref');
  // 模拟报错（如 409 plan_not_current_official）后点「刷新报表数据」仍不带旧 plan_ref。
  readState = { loading: false, error: { code: 'plan_not_current_official', message: '正式计划已更新' }, result: null, shown: null };
  tree = renderWith({});
  tree.find(node => node.type === ReportControls.Button && visibleText(node) === '刷新报表数据').props.onClick();
  readState = makeState(v2, 2, 'snap-v2-retry');
  tree = renderWith({});
  assert.equal(asked.at(-1).plan_ref, undefined, 'MINOR 6：报错后点击刷新报表数据不携带旧 plan_ref');
  // 先设真实非空筛选，再点击真实 ReportControls.Scope 的「清除筛选」按钮，断言发出的新请求已清筛选且跟随正式计划不带旧 plan_ref。
  states.length = 0; lastQueryDeps = null; lastSnapshot = null; asked.length = 0;
  readState = makeState(v2, 2, 'snap-v2-filtered', { query: 'B001' });
  tree = renderWith({ scope: { source: 'production', query: 'B001' } });
  assert.equal(asked.at(-1).query, 'B001', '跟随模式首读携带非空筛选 query');
  const scopeNode = tree.find(node => node.type === ReportControls.Scope);
  assert.equal(scopeNode.props.value.plan_ref, undefined, 'Scope 收到的筛选值保持跟随模式无 plan_ref');
  assert.equal(scopeNode.props.value.query, 'B001', 'Scope 收到真实非空筛选 query');
  const scopeExpanded = nodes(ReportControls.Scope(scopeNode.props));
  scopeExpanded.find(node => node.props && node.props['aria-label'] === '清除筛选').props.onClick();
  readState = makeState(v2, 2, 'snap-v2-cleared');
  tree = renderWith({ scope: { source: 'production', query: 'B001' } });
  assert.equal(asked.at(-1).query, undefined, '点击真实清除筛选按钮后发出的新请求已清 query');
  assert.equal(asked.at(-1).plan_ref, undefined, 'MINOR 6：跟随模式点击真实清除筛选按钮不携带旧 plan_ref');

  // 2) 导航带进 plan_ref（地址或旧状态里的版本标记）：报表只读当前正式计划，准入明确拒绝、不发读取，不悄悄丢掉；
  //    读回的所读计划只经 requestScope 绑在本页会话的导出与子读取上。
  states.length = 0; lastQueryDeps = null; lastQueryLoad = null; lastSnapshot = null; asked.length = 0;
  readState = makeState(v2, 2, 'snap-v2-entry');
  tree = renderWith({ scope: { source: 'production', plan_ref: v1, query: 'B009' } });
  assert(tree.find(node => node.type === ReportControls.ErrorBox && node.props.error), '导航带进计划版本：页面明确报错');
  assert.equal(asked.length, 0, '导航带进计划版本：不发读取');
  assert.throws(() => ReportAPI.scope({ source: 'production', plan_ref: v1, query: 'B009' }), '页面筛选准入拒绝计划版本');
  assert.deepEqual({ ...ReportAPI.requestScope(readState.result.data.scope) }, { source: 'production', plan_ref: v2 }, '读回范围保留所读计划，供会话内导出与子读取绑定');

  // 3) R2-M4：reports 与 review 携带后端回显的 kind: 'execution_analysis' 导航进入时正常准入，首包 GET 与页面快照均剥离 kind；非法 kind 仍拒绝。
  for (const mode of ['reports', 'review']) {
    states.length = 0; lastQueryDeps = null; lastSnapshot = null; asked.length = 0;
    readState = makeState(v1, 1, 'snap-kind-' + mode);
    const kindTree = nodes(renderReportWorkspace({
      mode,
      initialContext: { scope: { kind: 'execution_analysis', source: 'production' } },
      onNav: (...args) => navs.push(args),
    }));
    if (lastQueryLoad) lastQueryLoad(new AbortController().signal);
    assert.equal(kindTree.find(node => node.type === ReportControls.ErrorBox && node.props.error), undefined, mode + ' 携带 kind=execution_analysis 不报准入错误');
    assert.equal(asked.length, 1, mode + ' 正常发出首包 GET 请求');
    assert.equal(asked[0].plan_ref, undefined, mode + ' 首包 GET 不带计划版本');
    assert.equal('kind' in asked[0], false, mode + ' 首包 GET 剥离 kind');
    assert.equal(lastSnapshot && ('kind' in lastSnapshot.scope), false, mode + ' 页面快照剥离 kind');
  }
  for (const bad of [{ kind: null }, { kind: 'other' }, { kind: 'execution_analysis', unknown_key: 1 }]) {
    assert.throws(() => ReportAPI.scope(bad), '非法 kind 或未知键照旧拒绝');
  }

  // 4) R3-m07：返回来源携带合法单字段 resourceView / detailView 逐字段补默认正常发请求，非法额外键或错误类型零请求拒绝。
  {
    states.length = 0; lastQueryDeps = null; lastSnapshot = null; asked.length = 0;
    readState = makeState(v1, 1, 'snap-partial-rv');
    const rvTree = nodes(renderReportWorkspace({ mode: 'review', initialContext: { resourceView: { page: 2 } }, onNav() {} }));
    if (lastQueryLoad) lastQueryLoad(new AbortController().signal);
    assert.equal(rvTree.find(node => node.type === ReportControls.ErrorBox && node.props.error), undefined, '合法单字段 resourceView:{page:2} 正常准入');
    assert.equal(asked.length, 1, 'resourceView:{page:2} 正常发出首包请求');
    assert.deepEqual({ ...(lastSnapshot && lastSnapshot.resourceView) }, { kind: 'machine', page: 2 }, 'resourceView 缺省补齐 kind=machine');

    states.length = 0; lastQueryDeps = null; lastSnapshot = null; asked.length = 0;
    readState = makeState(v1, 1, 'snap-partial-dv');
    const dvTree = nodes(renderReportWorkspace({ mode: 'reports', initialContext: { detailView: { page: 2 } }, onNav() {} }));
    if (lastQueryLoad) lastQueryLoad(new AbortController().signal);
    assert.equal(dvTree.find(node => node.type === ReportControls.ErrorBox && node.props.error), undefined, '合法单字段 detailView:{page:2} 正常准入');
    assert.equal(asked.length, 1, 'detailView:{page:2} 正常发出首包请求');
    assert.deepEqual({ ...(lastSnapshot && lastSnapshot.detailView) }, { page: 2, size: 10 }, 'detailView 缺省补齐 size=10');

    for (const badCtx of [
      { resourceView: { page: 2, extra: 1 } },
      { resourceView: { kind: 'invalid' } },
      { resourceView: { page: 0 } },
      { resourceView: { page: 1.5 } },
      { resourceView: null },
      { detailView: { page: 1, extra: true } },
      { detailView: { size: 15 } },
      { detailView: { page: '2' } },
      { detailView: [] },
    ]) {
      states.length = 0; lastQueryDeps = null; lastSnapshot = null; asked.length = 0;
      const badTree = nodes(renderReportWorkspace({ mode: 'reports', initialContext: badCtx, onNav() {} }));
      assert.ok(badTree.find(node => node.type === ReportControls.ErrorBox && node.props.error), '非法恢复上下文显式报错: ' + JSON.stringify(badCtx));
      assert.equal(asked.length, 0, '非法恢复上下文零请求拒绝: ' + JSON.stringify(badCtx));
    }
  }
}
async function reportTableFourCallersContract() {
  // R3 MINOR 11: 真实调用方（ReportWorkspace / ReportCatalog 四类 / ReportDetail / ReviewCharts）均显式传非空表格标题，无 undefined。
  assert.equal(await ReportAPI.detail('a'.repeat(48), { snapshot_ref: 'same-snapshot' }), narrowDetail, 'ReportAPI 经公开 detail 入口校验窄详单');
  context.__wbRuntime.setStub('ReviewCharts.jsx', undefined);
  vm.runInContext(built.outputs.find(o => o.path === 'ReviewCharts.jsx').code, context, { filename: path.join(base, 'ReviewCharts.jsx') });
  const { ResourceHours } = context.__wbRuntime.getModule('ReviewCharts.jsx');
  for (const kind of ['machine', 'operator']) {
    const reviewTree = nodes(ResourceHours({
      data: { scope: { actual_machine_ref: null, actual_operator_ref: null }, resources: { machines: [], people: [] } },
      view: { kind, page: 1 },
      onChange() {},
      onSelect() {},
      loading: false,
    }));
    const reviewTable = reviewTree.find(n => n.type === T.Table);
    assert(reviewTable && typeof reviewTable.props.title === 'string' && reviewTable.props.title.length > 0 && !reviewTable.props.title.includes('undefined'),
      'ReviewCharts(' + kind + ') 传入非空表格标题');
    const failedReviewTree = nodes(ResourceHours({
      data: null,
      view: { kind, page: 1 },
      onChange() {},
      onSelect() {},
      loading: false,
    }));
    assert.equal(failedReviewTree.find(n => n.type === T.Table), undefined, 'R3-m06: 读取失败不把无数据渲染成假空表');
    assert(!visibleText(failedReviewTree).includes('当前范围没有资源工时记录'), 'R3-m06: 读取失败不显示 0 行空集文案');
  }
  // ReportCatalog 全四类（overdue / utilization / downtime / official-review）均显式传入标题
  const CatalogMod = context.__wbRuntime.getModule('ReportCatalog.jsx').default;
  states.length = 0; cursor = 0;
  context.__wbRuntime.setStub('ReportAPI.js', { catalog: async () => ({}) });
  context.__wbRuntime.setStub('shared/session/query.js', {
    useQuery: (_load, [kind]) => settledQuery({
      meta: { snapshot_ref: 'snap-' + kind },
      data: {
        kind, columns: [{ key: 'batch_label', label: '批次' }], rows: [], data_gaps: [], scope: {},
        page: { number: 1, size: 10, pages: 1, total: 0, sort: [{ field: 'batch_label', direction: 'asc' }] },
      },
    }),
  });
  for (const kind of ['overdue', 'utilization', 'downtime', 'official-review']) {
    cursor = 0;
    let tree = nodes(CatalogMod({ scope: { source: 'production' }, snapshot: 'snap-p' }));
    tree.find(n => n.type === 'select' && n.props['aria-label'] === '其他报表').props.onChange({ target: { value: kind } });
    cursor = 0;
    tree = nodes(CatalogMod({ scope: { source: 'production' }, snapshot: 'snap-p' }));
    const catTable = tree.find(n => n.type === T.Table);
    assert(catTable && typeof catTable.props.title === 'string' && catTable.props.title.length > 0 && !catTable.props.title.includes('undefined'),
      'ReportCatalog(' + kind + ') 显式传入非空标题');
  }
}
async function externalHoursApplicabilityContract() {
  // hrs-2：复盘工序行、逐次报工、详情（含更正前后）、汇总卡与图表消费后端 processing_hours_applicable，
  // 严格区分纯外协（不适用）、有自制未报工（不显示不适用）与空范围（不显示不适用）。
  const { Table, Metrics } = T;
  const baseSummary = {
    operations: 1, production_reports: 1, due: 1, confirmed_due: 1, due_on_time: 1, completion_rate: 1, on_time_rate: 1,
    median_finish_minutes: 0, p90_finish_minutes: 0, finish_sample: 1, tolerance_minutes: 10,
    unclosed_due: 0, late_open: 0, finish_late: 0, unreported: 0, reported_operations: 1,
    effective_processing_hours: null, known_effective_processing_hours: null, unknown_hour_events: 0,
  };
  const extSummary = { ...baseSummary, processing_hours_applicable: false };
  const unreportedIntSummary = { ...baseSummary, production_reports: 0, reported_operations: 0, unreported: 1, processing_hours_applicable: true };
  const emptySummary = { ...unreportedIntSummary, operations: 0, unreported: 0, processing_hours_applicable: null };
  const mixedSummary = { ...baseSummary, operations: 2, unreported: 1, processing_hours_applicable: true };

  // 1. 汇总卡：纯外协 -> 不适用；自制未报工 / 空范围 / 混合自制未报工 -> 不显示不适用
  const metricCards = s => nodes(Metrics({ summary: s, topic: 'records' })).filter(n => n.props && n.props.label);
  const extCards = metricCards(extSummary);
  for (const label of ['已知工时小计', '有效加工工时']) {
    const card = extCards.find(n => n.props.label === label);
    assert.equal(card.props.value, '不适用', label);
    assert.equal(card.props.helper, '外协工序不计有效工时', label);
    assert.equal(card.props.unit, undefined, label);
  }
  for (const [tag, s] of [['unreported-internal', unreportedIntSummary], ['empty', emptySummary], ['mixed-unreported', mixedSummary]]) {
    for (const card of metricCards(s)) {
      assert.notEqual(card.props.value, '不适用', tag + ':' + card.props.label);
      assert(!String(card.props.helper || '').includes('不适用'), tag + ':' + card.props.label);
    }
  }

  // 2. delivery 工序行与 records 逐次报工行（真实执行列 render）
  const extOp = {
    operation_ref: 'e'.repeat(48), batch_label: 'B-EXT', operation_label: '20 电镀',
    planned_start: '2026-09-09T10:00:00', planned_end: '2026-09-10T10:00:00',
    actual_start: '2026-09-09T10:00:00', confirmed_finish: '2026-09-09T12:00:00',
    execution_label: '已完工', complete: true, due: true, unclosed: false, late_open: false, finish_late: false,
    finish_deviation_minutes: -1320, known_completed_quantity: 10, unknown_record_count: 0,
    effective_processing_hours: null, known_effective_processing_hours: null, unknown_hour_events: 0,
    processing_hours_applicable: false, production_report_count: 1, remaining_quantity: 0, data_gaps: [],
  };
  const delivDt = nodes(Table({ data: { topic: 'delivery', summary: extSummary, rows: [extOp], columns: [] }, title: '外协工序', busy: false }))
    .find(n => n.props && Array.isArray(n.props.columns));
  const delivHourCol = delivDt.props.columns.find(c => c.key === 'effective_processing_hours');
  assert.equal(visibleText(delivHourCol.render(extOp)), '不适用');

  const extRec = {
    operation_ref: 'e'.repeat(48), projection_index: 0, record_kind: 'production_report', record_kind_label: '逐次报工',
    batch_label: 'B-EXT', operation_label: '20 电镀', report_no: 'BG-EXT-1',
    actual_start: '2026-09-09T10:00:00', actual_end: '2026-09-09T12:00:00', event_time: '2026-09-09T12:00:00',
    recorded_at: '2026-09-09T12:05:00', completed_quantity: 10, effective_processing_hours: null,
    processing_hours_applicable: false, machine_label: '不适用', operator_label: '不适用', remark: '外协回厂',
    operation_source: 'external', supplier_ref: 's'.repeat(48), supplier_label: '华东电镀',
    source: 'manual', local_operator: '张三', declared_operator: '李四',
    correction_history: [
      { revision_ref: '1'.repeat(48), action: 'create', recorded_at: '2026-09-09T12:05:00', reason: '', local_operator: '张三', declared_operator: '李四', receipt_ref: 'r'.repeat(32), before: null,
        after: { actual_start: '2026-09-09T10:00:00', actual_end: '2026-09-09T12:00:00', completed_quantity: 10, effective_processing_hours: null, actual_machine_ref: null, actual_operator_ref: null, remark: '初录' } },
      { revision_ref: '2'.repeat(48), action: 'correct', recorded_at: '2026-09-09T12:10:00', reason: '改备注', local_operator: '张三', declared_operator: '李四', receipt_ref: 's'.repeat(32),
        before: { actual_start: '2026-09-09T10:00:00', actual_end: '2026-09-09T12:00:00', completed_quantity: 10, effective_processing_hours: null, actual_machine_ref: null, actual_operator_ref: null, remark: '初录' },
        after: { actual_start: '2026-09-09T10:00:00', actual_end: '2026-09-09T12:00:00', completed_quantity: 10, effective_processing_hours: null, actual_machine_ref: null, actual_operator_ref: null, remark: '外协回厂' } },
    ],
  };
  const recDt = nodes(Table({ data: { topic: 'records', summary: extSummary, rows: [extRec], columns: [] }, title: '外协报工', busy: false }))
    .find(n => n.props && Array.isArray(n.props.columns));
  const recHourCol = recDt.props.columns.find(c => c.key === 'effective_processing_hours');
  assert.equal(visibleText(recHourCol.render(extRec)), '不适用');
  // 实际设备 / 人员格照画后端给的名称：外协工序两格是后端写的“不适用”，自制记录原样显示（含后端给的“未填写”缺省说法）。
  // 经真实 Grid 把这一行画成单元格、再展开格内的 CellText，核对两行可见文字，不读组件入参。
  const resourceLines = row => {
    const grid = nodes(Table({ data: { topic: 'records', summary: extSummary, rows: [row], columns: [] }, title: '报工记录', busy: false })).find(n => n.type === T.Grid);
    cursor = 0; states.length = 0;
    const cell = nodes(T.Grid(grid.props)).find(n => n.type === 'td' && n.props.key === 'machine_label');
    const render = node => Array.isArray(node) ? node.map(render) : node && typeof node === 'object'
      ? typeof node.type === 'function' ? render(node.type({ ...node.props, children: node.children })) : { ...node, children: render(node.children) } : node;
    const [stacked] = render(cell.children);
    return stacked.children.map(visibleText);
  };
  assert.deepEqual(resourceLines(extRec), ['不适用', '不适用'], '外协报工的设备、人员格照画后端的“不适用”');
  assert.deepEqual(resourceLines({ ...extRec, operation_source: 'internal', machine_label: 'M-1', operator_label: '未填写' }), ['M-1', '未填写'], '自制报工的设备、人员格原样显示');

  // 3. ReportDetail 头部与更正前后表（加载真实 WorkbenchFormat + ReportDetail）
  const fmtBuilt = compile({ sources: [{ path: 'WorkbenchFormat.js', code: fs.readFileSync(path.join(base, 'WorkbenchFormat.js'), 'utf8') }], check_combined: false });
  const fmtCtx = vm.createContext({ window: {} });
  vm.runInContext(fmtBuilt.outputs[0].code, fmtCtx, { filename: path.join(base, 'WorkbenchFormat.js') });
  const realFmt = fmtCtx.__wbRuntime.getModule('WorkbenchFormat.js').default;
  const savedRevFmt = workbenchFormatStub.reportRevisionValue;
  workbenchFormatStub.reportRevisionValue = realFmt.reportRevisionValue;
  workbenchTermsStub.report_sources = { manual: '手工填写', excel: 'Excel 导入' };
  workbenchTermsStub.report_actions = { create: '新增', supplement: '补齐', correct: '更正' };
  try {
    const { Detail: RealReportDetail, Evidence: RealReportEvidence } = context.__wbRuntime.getModule('ReportDetail.jsx');
    context.__wbRuntime.setStub('shared/session/query.js', {
      useQuery: () => settledQuery({ data: { detail: { operation: extOp, records: [extRec] } } }),
    });
    states.length = 0;
    cursor = 0;
    const detailTree = nodes(RealReportDetail({
      operationRef: extOp.operation_ref, input: { source: 'production', topic: 'delivery' }, busy: false,
      onClose() {}, onOpenOperation() {}, view: { page: 1, size: 10 }, onView() {},
    }));
    const detailText = visibleText(detailTree);
    assert(detailText.includes('有效加工工时不适用') && !detailText.includes('已知小计'), detailText);
    const emptyGapParagraphs = detailTree.filter(n => n.type === 'p' && visibleText(n) === '');
    assert.equal(emptyGapParagraphs.length, 0, 'ReportDetail must not render empty <p> when data_gaps is empty');
    const evidenceTables = nodes(RealReportEvidence({ record: extRec })).filter(n => n.props && n.props.caption === '报工更正前后的值');
    assert.equal(evidenceTables.length, 2);
    assert(evidenceTables.every(table => table.props.rows.every((row, index) => table.props.rowKey(row, index) === row.field)), '更正前后表按字段挂行键');
    assert.deepEqual({ ...evidenceTables[0].props.rows.find(r => r.field === 'effective_processing_hours') },
      { field: 'effective_processing_hours', label: '有效加工工时（小时）', before: '新增，无原值', after: '不适用' });
    assert.deepEqual({ ...evidenceTables[1].props.rows.find(r => r.field === 'effective_processing_hours') },
      { field: 'effective_processing_hours', label: '有效加工工时（小时）', before: '不适用', after: '不适用' });
  } finally {
    workbenchFormatStub.reportRevisionValue = savedRevFmt;
  }

  // 4. ReviewCharts 记录要点：纯外协范围显示“不适用”，不显示“未知”
  const { Charts: RealReviewCharts } = context.__wbRuntime.getModule('ReviewCharts.jsx');
  const chartsTree = nodes(RealReviewCharts({
    data: {
      summary: extSummary,
      scope: { focus: 'all', actual_machine_ref: null, actual_operator_ref: null },
      charts: { trend: [], finish: [], aging: [], insights: extSummary },
      resources: { machines: [], people: [] },
    },
    expanded: true, loading: false, resourceView: { kind: 'machine', page: 1 }, onResourceView() {}, onDrill() {},
  }));
  const chartsText = visibleText(chartsTree);
  assert(chartsText.includes('有效加工工时 不适用') && !chartsText.includes('有效加工工时 未知'), chartsText);
}

async function drilldownScopeCleanHoursAndCalibrationContract() {
  // 1. ReportControls.Scope：分析范围外露到主筛选栏、更多筛选有文字标签、日期芯片合并为单一区间、actual_machine_ref / actual_operator_ref 两个独立可清除标签
  const m1Ref = '1'.repeat(48), m2Ref = '2'.repeat(48), o2Ref = '4'.repeat(48);
  const scopeChanges = [];
  states.length = 0; cursor = 0;
  const scopeTree = nodes(ReportControls.Scope({
    value: {
      source: 'production',
      plan_finish_date_from: '2026-09-01',
      plan_finish_date_to: '2026-09-10',
      resource_type: 'machine',
      resource_ref: m1Ref,
      actual_machine_ref: m2Ref,
      actual_operator_ref: o2Ref,
      focus: 'complete',
    },
    choices: {
      machine: [{ ref: m1Ref, label: 'M1' }, { ref: m2Ref, label: 'M2' }],
      operator: [{ ref: o2Ref, label: '李四' }],
    },
    onChange: next => scopeChanges.push(next),
    busy: false,
  }));
  const mainBar = scopeTree.find(n => n.props && n.props.className === 'aw-scope-main');
  const foldedBar = scopeTree.find(n => n.props && n.props.className === 'aw-scope-filters');
  assert(nodes(mainBar).some(n => n.type === 'select' && n.props['aria-label'] === '分析范围'), '分析范围外露到主筛选栏');
  assert(!nodes(foldedBar).some(n => n.type === 'select' && n.props['aria-label'] === '分析范围'), '分析范围不再藏于折叠区');
  const moreBtn = nodes(mainBar).find(n => n.props && n.props['aria-label'] === '更多筛选');
  assert(moreBtn && visibleText(moreBtn).includes('更多筛选'), '更多筛选按钮补齐文字标签');
  const dateChips = scopeTree.filter(n => n.props && n.props['data-scope-chip'] === 'date_range');
  assert.equal(dateChips.length, 1, '起止日期合并为单一日期区间芯片');
  assert(visibleText(dateChips[0]).includes('2026-09-01 至 2026-09-10'));
  nodes(dateChips[0]).find(n => n.type === 'button').props.onClick();
  assert.equal(scopeChanges.at(-1).plan_finish_date_from, undefined);
  assert.equal(scopeChanges.at(-1).plan_finish_date_to, undefined);
  const actualChips = scopeTree.filter(n => n.props && n.props['data-scope-chip'] === 'actual_resource');
  assert.equal(actualChips.length, 2, '实际设备与实际人员展示两个独立芯片');
  assert(visibleText(actualChips[0]).includes('实际设备：M2') && visibleText(actualChips[1]).includes('实际人员：李四'));
  nodes(actualChips[0]).find(n => n.type === 'button' && n.props['aria-label'] === '清除实际设备').props.onClick();
  assert.equal(scopeChanges.at(-1).actual_machine_ref, undefined);
  assert.equal(scopeChanges.at(-1).actual_operator_ref, o2Ref, '清除实际设备不影响实际人员');
  assert.equal(scopeChanges.at(-1).resource_ref, m1Ref, '清除实际设备不影响关联资源');
  nodes(actualChips[1]).find(n => n.type === 'button' && n.props['aria-label'] === '清除实际人员').props.onClick();
  assert.equal(scopeChanges.at(-1).actual_operator_ref, undefined);
  assert.equal(scopeChanges.at(-1).actual_machine_ref, m2Ref, '清除实际人员不影响实际设备');

  // 2. 用真实 WorkbenchFormat 验证精确十进制工时：0.0625 不四舍五入为 0.063，1 秒正工时 0.000278 不显示为 0，合法 0 与未知/不适用保真
  const realFmtBuilt = compile({
    sources: [{ path: 'WorkbenchFormat.js', code: fs.readFileSync(path.join(base, 'WorkbenchFormat.js'), 'utf8') }],
    check_combined: false,
  });
  const realFmtCtx = vm.createContext({ window: {} });
  for (const out of realFmtBuilt.outputs) vm.runInContext(out.code, realFmtCtx, { filename: path.join(base, out.path) });
  const realFmt = realFmtCtx.__wbRuntime.getModule('WorkbenchFormat.js').default;
  const savedNumber = workbenchFormatStub.number, savedHours = workbenchFormatStub.hours;
  workbenchFormatStub.number = realFmt.number;
  workbenchFormatStub.hours = realFmt.hours;
  workbenchFormatStub.hoursWithTitle = realFmt.hoursWithTitle;
  try {
    const { Table, Metrics } = T;
    const cleanSummary = {
      operations: 2, production_reports: 2, due: 2, confirmed_due: 2, due_on_time: 2, completion_rate: 1, on_time_rate: 1,
      median_finish_minutes: 0, p90_finish_minutes: 0, finish_sample: 2, tolerance_minutes: 10,
      unclosed_due: 0, late_open: 0, finish_late: 0, unreported: 0, reported_operations: 2,
      processing_hours_applicable: true, effective_processing_hours: 0, known_effective_processing_hours: 0, unknown_hour_events: 0,
    };
    const zeroOp = {
      operation_ref: '9'.repeat(48), batch_label: 'B0', operation_label: '10 零工时',
      planned_start: '2026-09-09T08:00:00', planned_end: '2026-09-09T09:00:00',
      actual_start: '2026-09-09T08:00:00', confirmed_finish: '2026-09-09T08:00:00',
      execution_label: '已确认整道完工', complete: true, due: true, unclosed: false, late_open: false, finish_late: false,
      finish_deviation_minutes: 0, known_completed_quantity: 1, unknown_record_count: 0,
      effective_processing_hours: 0, known_effective_processing_hours: 0, unknown_hour_events: 0,
      processing_hours_applicable: true, production_report_count: 1, remaining_quantity: 0, data_gaps: [],
    };
    const exactOp = {
      ...zeroOp, operation_ref: '6'.repeat(48), effective_processing_hours: 0.0625, known_effective_processing_hours: 0.0625,
    };
    const oneSecOp = {
      ...zeroOp, operation_ref: '5'.repeat(48), effective_processing_hours: 0.000278, known_effective_processing_hours: 0.000278,
    };
    const unknownOp = {
      ...zeroOp, operation_ref: '8'.repeat(48), effective_processing_hours: null, known_effective_processing_hours: 2.5, unknown_hour_events: 1,
    };
    const drillOp = {
      ...zeroOp, operation_ref: '7'.repeat(48), effective_processing_hours: 3.5, known_effective_processing_hours: 3.5,
      operation_hours_context: { report_count: 2, effective_processing_hours: 10, known_effective_processing_hours: 10, unknown_hour_events: 0 },
    };
    const delivDt = nodes(Table({ data: { topic: 'delivery', summary: cleanSummary, rows: [zeroOp, exactOp, oneSecOp, unknownOp, drillOp], columns: [] }, title: '工时展示', busy: false }))
      .find(n => n.props && Array.isArray(n.props.columns));
    const hourCol = delivDt.props.columns.find(c => c.key === 'effective_processing_hours');
    const expandText = value => {
      if (Array.isArray(value)) return value.map(expandText).join('');
      if (value && typeof value === 'object') {
        if (typeof value.type === 'function') return expandText(value.type(value.props));
        return expandText(value.children);
      }
      return value == null ? '' : String(value);
    };
    assert.equal(expandText(hourCol.render(zeroOp)), '0', '合法 0 小时且无未知缺项只显示清爽单值 0，无冗余已知小计');
    assert.equal(expandText(hourCol.render(exactOp)), '0.0625', '0.0625 照实输出精确十进制，不四舍五入为 0.063');
    assert.equal(expandText(hourCol.render(oneSecOp)), '0.000278', '1 秒正工时不四舍五入为 0');
    const unknownCell = expandText(hourCol.render(unknownOp));
    assert(unknownCell.includes('未知') && unknownCell.includes('已知小计 2.5') && unknownCell.includes('待补 1 条'), unknownCell);
    const drillCell = expandText(hourCol.render(drillOp));
    assert(drillCell.includes('3.5') && drillCell.includes('整道共 10') && !drillCell.includes('已知小计'), drillCell);

    const exactMetrics = nodes(Metrics({ summary: { ...cleanSummary, effective_processing_hours: 0.125, known_effective_processing_hours: 0.125 }, topic: 'records' })).filter(n => n.props && n.props.label);
    assert.equal(exactMetrics.find(n => n.props.label === '有效加工工时').props.value, '0.125');
    const cleanMetricCards = nodes(Metrics({ summary: cleanSummary, topic: 'records' })).filter(n => n.props && n.props.label);
    const effCard = cleanMetricCards.find(n => n.props.label === '有效加工工时');
    assert.equal(effCard.props.value, '0');
    assert(!String(effCard.props.helper).includes('已知小计'), '汇总卡完整工时不重复打印已知小计');

    const { ResourceHours: RealResourceHours, Charts: RealReviewCharts } = context.__wbRuntime.getModule('ReviewCharts.jsx');
    const selectedPatches = [];
    const resTree = nodes(RealResourceHours({
      data: {
        scope: { resource_type: 'machine', resource_ref: m1Ref, actual_machine_ref: m2Ref, actual_operator_ref: null },
        resources: {
          machines: [
            { resource_ref: m2Ref, resource_label: '数控二号', operations: 2, production_reports: 2, effective_processing_hours: 0.0625, known_effective_processing_hours: 0.0625, unknown_hour_events: 0 },
            { resource_ref: '3'.repeat(48), resource_label: '数控三号', operations: 1, production_reports: 1, effective_processing_hours: null, known_effective_processing_hours: 2, unknown_hour_events: 1 },
          ],
          people: [{ resource_ref: o2Ref, resource_label: '李四', operations: 1, production_reports: 1, effective_processing_hours: 0.000278, known_effective_processing_hours: 0.000278, unknown_hour_events: 0 }],
        },
      },
      view: { kind: 'machine', page: 1 }, onChange() {}, onSelect: patch => selectedPatches.push(patch), loading: false,
    }));
    const m2Row = resTree.find(n => n.props && n.props['data-resource-ref'] === m2Ref);
    assert(!visibleText(m2Row).includes('已知小计') && !visibleText(m2Row).includes('待补 0'), '柱图完整工时清爽单值');
    const resourceValue = row => nodes(row).find(n => n.props.className === 'er-resource-value');
    assert.equal(visibleText(resourceValue(m2Row)), '0.063 小时');
    assert.equal(resourceValue(m2Row).props.title, '0.0625 小时');
    const machineGrid = T.Table(resTree.find(n => n.type === T.Table).props);
    cursor = 0; states.length = 0;
    const resourceRows = nodes(T.Grid(machineGrid.props)).filter(node => node.type === 'tr' && node.props.key !== undefined);
    assert.deepEqual(resourceRows.map(row => !!row.props['data-selected']), [true, false]);
    const hourValues = nodes(resourceRows[0]).filter(n => n.type === 'span' && n.props.title === '0.0625');
    assert.deepEqual(hourValues.map(visibleText), ['0.063', '0.063'], '表头已有单位，工时和小计都保留原值提示');
    assert.equal(nodes(resourceRows[1]).find(n => n.props.key === 'effective_processing_hours').children[0].props.title, '未知');
    const m3Row = resTree.find(n => n.props && n.props['data-resource-ref'] === '3'.repeat(48));
    assert(visibleText(m3Row).includes('已知小计 2 小时') && visibleText(m3Row).includes('待补 1 条'));
    // 点击已激活柱条取消该维钻取（传 null），点击未激活柱条选中该维
    nodes(m2Row).find(n => n.props && n.props.className === 'er-resource-bar').props.onClick();
    nodes(m3Row).find(n => n.props && n.props.className === 'er-resource-bar').props.onClick();
    assert.equal(JSON.stringify(selectedPatches), JSON.stringify([{ actual_machine_ref: null }, { actual_machine_ref: '3'.repeat(48) }]));

    // 切到人员维度点击柱条仅设置 actual_operator_ref（保留原 actual_machine_ref 交集）
    const opPatches = [];
    const opTree = nodes(RealResourceHours({
      data: {
        scope: { actual_machine_ref: m2Ref, actual_operator_ref: null },
        resources: { machines: [], people: [{ resource_ref: o2Ref, resource_label: '李四', operations: 1, production_reports: 1, effective_processing_hours: 0.000278, known_effective_processing_hours: 0.000278, unknown_hour_events: 0 }] },
      },
      view: { kind: 'operator', page: 1 }, onChange() {}, onSelect: patch => opPatches.push(patch), loading: false,
    }));
    const o2Row = opTree.find(n => n.props && n.props['data-resource-ref'] === o2Ref);
    assert.equal(visibleText(resourceValue(o2Row)), '不到 0.001 小时');
    assert.equal(resourceValue(o2Row).props.title, '0.000278 小时');
    nodes(o2Row).find(n => n.props && n.props.className === 'er-resource-bar').props.onClick();
    assert.equal(JSON.stringify(opPatches), JSON.stringify([{ actual_operator_ref: o2Ref }]));

    const cleanChartsText = visibleText(nodes(RealReviewCharts({
      data: {
        summary: cleanSummary,
        scope: { focus: 'all', actual_machine_ref: null, actual_operator_ref: null },
        charts: { trend: [], finish: [], aging: [], insights: cleanSummary },
        resources: { machines: [], people: [] },
      },
      expanded: true, loading: false, resourceView: { kind: 'machine', page: 1 }, onResourceView() {}, onDrill() {}, onActualResource() {},
    })));
    assert(cleanChartsText.includes('有效加工工时 0 小时。') && !cleanChartsText.includes('已知小计'), cleanChartsText);

    // R5-A7：资源专题（设备/人员）顶层 summary 收窄为资源轴桶内口径（2 笔报工、已知小计 3h），
    // 而 ReviewCharts「记录要点」与趋势/偏差图、钻取工序明细同源读取 charts.insights 整道 cohort 口径（3 笔报工、已知小计 5h）。
    const bucketSummary = {
      ...cleanSummary,
      operations: 1, production_reports: 2, finish_late: 0, unclosed_due: 0,
      processing_hours_applicable: true, effective_processing_hours: null, known_effective_processing_hours: 3, unknown_hour_events: 1,
    };
    const cohortInsights = {
      finish_late: 1, unclosed_due: 2, production_reports: 3,
      processing_hours_applicable: true, effective_processing_hours: null, known_effective_processing_hours: 5, unknown_hour_events: 1,
    };
    const resourceTopicChartsText = visibleText(nodes(RealReviewCharts({
      data: {
        topic: 'machines',
        summary: bucketSummary,
        scope: { focus: 'data_gaps', actual_machine_ref: null, actual_operator_ref: null },
        charts: { trend: [], finish: [], aging: [], insights: cohortInsights },
        resources: { machines: [], people: [] },
      },
      expanded: true, loading: false, resourceView: { kind: 'machine', page: 1 }, onResourceView() {}, onDrill() {}, onActualResource() {},
    })));
    assert(resourceTopicChartsText.includes('已确认晚完成 1 道；到期未确认 2 道。'), resourceTopicChartsText);
    assert(resourceTopicChartsText.includes('逐次报工 3 条。'), resourceTopicChartsText);
    assert(resourceTopicChartsText.includes('已知小计 5 小时；工时未知 1 条。'), resourceTopicChartsText);
    assert(!resourceTopicChartsText.includes('逐次报工 2 条') && !resourceTopicChartsText.includes('已知小计 3 小时'), resourceTopicChartsText);

    // 执行复盘分布图空态语义：按生产固定 3 档 finish 与 4 档 aging 覆盖各档位；仅两张均全 0 时输出 data-distributions-empty="true"。
    const finishLabels = ['提前超过 10 分钟', '按时（偏差不超过 10 分钟）', '晚完成超过 10 分钟'];
    const agingLabels = ['到期 10 分钟内', '超过 10 分钟到 1 小时', '超过 1 小时到 1 天', '超过 1 天'];
    const finishBuckets = counts => finishLabels.map((label, index) => ({ label, count: counts[index] }));
    const agingBuckets = counts => agingLabels.map((label, index) => ({ label, count: counts[index] }));
    const expandedDistributionsEmpty = (finish, aging, loading = false, hasData = true) => {
      const section = RealReviewCharts({
        data: hasData ? {
          summary: cleanSummary,
          scope: { focus: 'all', actual_machine_ref: null, actual_operator_ref: null },
          charts: { trend: [], finish, aging, insights: cleanSummary },
          resources: { machines: [], people: [] },
        } : null,
        expanded: true, loading, resourceView: { kind: 'machine', page: 1 }, onResourceView() {}, onDrill() {}, onActualResource() {},
      });
      return section.props['data-distributions-empty'];
    };
    assert.equal(expandedDistributionsEmpty(finishBuckets([0, 0, 0]), agingBuckets([0, 0, 0, 0])), 'true', '两张分布图各档均为 0 时标 data-distributions-empty="true"');
    assert.equal(expandedDistributionsEmpty(finishBuckets([0, 1, 0]), agingBuckets([0, 0, 0, 0])), undefined, '完工偏差非首档有正计数、未确认时长全 0 时不输出 data-distributions-empty');
    assert.equal(expandedDistributionsEmpty(finishBuckets([0, 0, 2]), agingBuckets([0, 0, 0, 0])), undefined, '完工偏差末档有正计数、未确认时长全 0 时不输出 data-distributions-empty');
    assert.equal(expandedDistributionsEmpty(finishBuckets([0, 0, 0]), agingBuckets([0, 0, 3, 0])), undefined, '完工偏差全 0、未确认时长非首档有正计数时不输出 data-distributions-empty');
    assert.equal(expandedDistributionsEmpty(finishBuckets([1, 0, 2]), agingBuckets([0, 1, 0, 1])), undefined, '两张均有数据时不输出 data-distributions-empty');
    assert.equal(expandedDistributionsEmpty(finishBuckets([0, 0, 0]), agingBuckets([0, 0, 0, 0]), true, true), undefined, '加载中不输出 data-distributions-empty');
    assert.equal(expandedDistributionsEmpty([], [], false, false), undefined, '无结果时不输出 data-distributions-empty');

    // 3. 执行复盘主视图：直连导出 XLSX 复用两维 scope 与 snapshot_ref；onActualResource 原地叠加/取消交集，不跳离页面
    const reviewDownloads = [], reviewNavs = [];
    context.__wbRuntime.setStub('shared/session/query.js', { useQuery: () => readState });
    context.__wbRuntime.setStub('ReportAPI.js', {
      ...ReportAPI,
      download: (url, input) => { reviewDownloads.push({ url, input }); return Promise.resolve({ filename: '工序完成情况.xlsx' }); },
    });
    context.__wbRuntime.setStub('ReviewCharts.jsx', function StubReviewCharts(props) { return { type: 'stub-charts', props, children: [] }; });
    states.length = 0; cursor = 0;
    readState = {
      loading: false, error: null,
      result: {
        meta: { as_of: '2026-10-01T08:00:00', snapshot_ref: 'snap-rev-1' },
        data: {
          plan: { plan_ref: 'a'.repeat(48), display_name: '正式计划', is_current_official: true, version: 1 },
          scope: { source: 'production', resource_type: 'machine', resource_ref: m1Ref, actual_machine_ref: m2Ref },
          topic: 'delivery',
          summary: cleanSummary, choices: {}, rows: [],
          page: { number: 1, size: 20, pages: 1, total: 2, sort: [{ field: 'planned_end', direction: 'asc' }] },
          data_gaps: [], exports: { url: '/api/workbench/v1/analytics/export' },
        },
      },
    };
    readState.shown = readState.result;
    const revTree = nodes(renderReportWorkspace({
      mode: 'review',
      initialContext: { scope: { source: 'production', resource_type: 'machine', resource_ref: m1Ref, actual_machine_ref: m2Ref } },
      onNav: (...args) => reviewNavs.push(args),
    }));
    const revExportBtn = exportButton(revTree);
    assert(revExportBtn && visibleText(revExportBtn) === '导出 XLSX', '执行复盘主视图提供直连导出 XLSX 按钮');
    revExportBtn.props.onClick();
    await turns();
    assert.equal(reviewDownloads.length, 1);
    assert.equal(reviewDownloads[0].url, '/api/workbench/v1/analytics/export');
    assert.equal(reviewDownloads[0].input.format, 'xlsx');
    assert.equal(reviewDownloads[0].input.snapshot_ref, 'snap-rev-1');
    assert.equal(reviewDownloads[0].input.actual_machine_ref, m2Ref);
    assert.equal(reviewDownloads[0].input.resource_ref, m1Ref);
    const stubCharts = revTree.find(n => n.props && typeof n.props.onActualResource === 'function');
    // 叠加实际人员：保留原 actual_machine_ref 与 resource_ref
    stubCharts.props.onActualResource({ actual_operator_ref: o2Ref });
    assert.equal(reviewNavs.length, 0, '执行复盘叠加实际人员原地钻取不跳离页面');
    readState.result.data.scope = { source: 'production', resource_type: 'machine', resource_ref: m1Ref, actual_machine_ref: m2Ref, actual_operator_ref: o2Ref };
    const afterIntersectTree = nodes(renderReportWorkspace({
      mode: 'review',
      initialContext: { scope: { source: 'production', resource_type: 'machine', resource_ref: m1Ref, actual_machine_ref: m2Ref } },
      onNav: (...args) => reviewNavs.push(args),
    }));
    const intersectScope = afterIntersectTree.find(n => n.type === ReportControls.Scope).props.value;
    assert.equal(intersectScope.actual_machine_ref, m2Ref);
    assert.equal(intersectScope.actual_operator_ref, o2Ref);
    assert.equal(intersectScope.resource_ref, m1Ref);
    // 取消已激活实际设备：仅移除 actual_machine_ref，保留 actual_operator_ref 与 resource_ref
    const stubCharts2 = afterIntersectTree.find(n => n.props && typeof n.props.onActualResource === 'function');
    stubCharts2.props.onActualResource({ actual_machine_ref: null });
    assert.equal(reviewNavs.length, 0, '执行复盘取消实际设备原地更新不跳离页面');
    const afterCancelTree = nodes(renderReportWorkspace({
      mode: 'review',
      initialContext: { scope: { source: 'production', resource_type: 'machine', resource_ref: m1Ref, actual_machine_ref: m2Ref } },
      onNav: (...args) => reviewNavs.push(args),
    }));
    const canceledScope = afterCancelTree.find(n => n.type === ReportControls.Scope).props.value;
    assert.equal(canceledScope.actual_machine_ref, undefined);
    assert.equal(canceledScope.actual_operator_ref, o2Ref);
    assert.equal(canceledScope.resource_ref, m1Ref);
  } finally {
    workbenchFormatStub.number = savedNumber;
    workbenchFormatStub.hours = savedHours;
    delete workbenchFormatStub.hoursWithTitle;
  }

  // 4. 校准前端：状态白名单含 collecting/has_samples，exportReason 读 page.total，列表与详情消费单源资格（不猜测 status / suggested_unit_hours === null）
  const calibBuilt = compile({
    sources: ['ResourceTableFilterModel.js', 'CalibrationAPI.js', 'CalibrationDetail.jsx'].map(file => ({
      path: file, code: fs.readFileSync(path.join(base, file), 'utf8'),
    })),
    check_combined: false,
  });
  const calibCtx = vm.createContext({
    React,
    window: {
      React,
      __wbStubs: {
        'shared/network/transport.js': { read: async () => ({}), download: async () => ({}), saveBlob() {}, types: {} },
        'shared/contract/kit.js': {
          object: v => Boolean(v) && typeof v === 'object' && !Array.isArray(v),
          ref48: v => typeof v === 'string' && v.length === 48,
          failure: m => new Error(m),
        },
        'CalibrationControls.jsx': CalibrationControls,
        'WorkbenchFormat.js': { ...workbenchFormatStub, currentReportValue: v => v },
        'WorkbenchReferences.jsx': { WorkbenchReference },
        'WorkbenchTerms.js': workbenchTermsStub,
        'ResourceControls.jsx': controlMocks,
        'WorkbenchDetailPanel.jsx': { default: props => ({ type: 'section', props, children: props.children }) },
      },
    },
  });
  for (const out of calibBuilt.outputs) vm.runInContext(out.code, calibCtx, { filename: path.join(base, out.path) });
  const CalAPI = calibCtx.__wbRuntime.getModule('CalibrationAPI.js').default;
  const CalDetail = calibCtx.__wbRuntime.getModule('CalibrationDetail.jsx').default;
  assert.equal(CalAPI.input({ status: 'collecting' }).status, 'collecting');
  assert.equal(CalAPI.input({ status: 'has_samples' }).status, 'has_samples');
  assert.notEqual(CalAPI.exportReason({ summary: { total: 5 }, page: { total: 0 }, exports: { formats: ['csv'] } }, 'csv'), '', 'exportReason 读 page.total，底集非空但当前状态筛选为 0 时禁止导出');
  assert.equal(CalAPI.exportReason({ summary: { total: 5 }, page: { total: 2 }, exports: { formats: ['csv'] } }, 'csv'), '');

  // CalibrationControls.Table：外协模板 missing_sample_count=null 不渲染「还差 N 条」；自制短缺直接按 missing_sample_count > 0 渲染
  const calTableRows = nodes(CalibrationControls.Table({
    rows: [
      { suggestion_ref: 'e'.repeat(48), part_no: 'P1', part_name: '零件', sequence: 10, operation_label: '电镀', source: 'external', old_unit_hours: 0, suggested_unit_hours: null, sample_count: 0, missing_sample_count: null, deviation_percent: null, over_20_percent: false, status: 'insufficient_data' },
      { suggestion_ref: 'i'.repeat(48), part_no: 'P1', part_name: '零件', sequence: 20, operation_label: '铣削', source: 'internal', old_unit_hours: 1.5, suggested_unit_hours: null, sample_count: 2, missing_sample_count: 3, deviation_percent: null, over_20_percent: false, status: 'insufficient_data' },
    ],
    hasResult: true, selected: null, onSelect() {}, onPart() {}, disabled: false,
    scope: { sort: 'part_no', direction: 'asc', column_filters: {} }, onSort() {}, onFilter() {}, widths: {}, onResize() {}, total: 2,
  })).filter(n => n.type === 'tr' && n.props && n.props['data-ref']);
  const extCalRowText = visibleText(calTableRows.find(r => r.props['data-ref'] === 'e'.repeat(48)));
  const intCalRowText = visibleText(calTableRows.find(r => r.props['data-ref'] === 'i'.repeat(48)));
  assert(!extCalRowText.includes('还差'), extCalRowText);
  assert(intCalRowText.includes('还差 3 条'), intCalRowText);

  // CalibrationDetail：消费单源 blocked_reasons（自制短缺、外协不可校准、非零精度下限）
  const baseSuggestion = {
    template_operation_ref: 'a'.repeat(48), template_revision: 1, template_snapshot: 'snap', part_ref: 'b'.repeat(48),
    part_no: 'P1', sequence: 10, operation_label: '铣削', old_unit_hours: 1.5, suggested_unit_hours: null,
    sample_count: 2, eligible_sample_count: 2, candidate_count: 3, sample_refs: [], exclusion_reasons: [],
    method_version: 'v2', generated_at: '2026-10-01T08:00:00', as_of: '2026-10-01T08:00:00', snapshot_ref: 's1',
  };
  states.length = 0; cursor = 0;
  const calDetailText = visibleText(nodes(CalDetail({
    selected: 'a'.repeat(48), sampleRef: null, onSample() {}, onClose() {}, onRefresh() {}, busy: false, error: null, stale: false,
    result: {
      data: {
        method: { version: 'v2', min_samples: 7, max_samples: 30, rule_summary: '取最近 30 条完工记录，至少 7 条给建议。' },
        suggestion: {
          ...baseSuggestion,
          sample_gap_message: '当前已有 2 条可用完工记录，还差 5 条达到 7 条建议门槛。',
          blocked_reasons: [{ code: 'insufficient_samples', message: '当前已有 2 条可用完工记录，还差 5 条达到 7 条建议门槛。' }],
        },
        samples: [],
      },
    },
  })));
  assert(calDetailText.includes('还差 5 条达到 7 条建议门槛') && calDetailText.includes('取最近 30 条完工记录，至少 7 条给建议'), 'CalibrationDetail 消费后端动态差额与规则说明');
  assert(!calDetailText.includes('不足 5 条') && !calDetailText.includes('最近 20 条'), 'CalibrationDetail 不再硬编码 5 / 20');

  states.length = 0; cursor = 0;
  const extCalDetailText = visibleText(nodes(CalDetail({
    selected: 'a'.repeat(48), sampleRef: null, onSample() {}, onClose() {}, onRefresh() {}, busy: false, error: null, stale: false,
    result: {
      data: {
        method: { version: 'v2', min_samples: 5, max_samples: 20, rule_summary: '规则' },
        suggestion: {
          ...baseSuggestion,
          sample_count: 0, eligible_sample_count: 0, missing_sample_count: null, sample_gap_message: null,
          blocked_reasons: [{ code: 'processing_basis_unconfirmed', message: '外协工序不参与自制加工工时校准，不能采用。' }],
        },
        samples: [],
      },
    },
  })));
  assert(extCalDetailText.includes('外协工序不参与自制加工工时校准，不能采用。') && !extCalDetailText.includes('还差'), extCalDetailText);

  states.length = 0; cursor = 0;
  const precisionCalDetailText = visibleText(nodes(CalDetail({
    selected: 'a'.repeat(48), sampleRef: null, onSample() {}, onClose() {}, onRefresh() {}, busy: false, error: null, stale: false,
    result: {
      data: {
        method: { version: 'v2', min_samples: 5, max_samples: 20, rule_summary: '规则' },
        suggestion: {
          ...baseSuggestion,
          suggested_unit_hours: 0, sample_count: 5, eligible_sample_count: 5, missing_sample_count: 0, sample_gap_message: null,
          blocked_reasons: [{ code: 'calibration_suggestion_below_precision', message: '建议单件工时的原始中位数大于 0，但按 3 位小数显示为 0。' }],
        },
        samples: [],
      },
    },
  })));
  assert(precisionCalDetailText.includes('原始中位数大于 0，但按 3 位小数显示为 0'), precisionCalDetailText);
}
workspaceExportOwnership().then(followOfficialPlanContract).then(catalogExportOwnership).then(catalogReviewTicketOwnership).then(catalogTicketGateContract).then(catalogFollowsSettledParentContract).then(calibrationAdoptionCloseContract).then(writeSettlementDeliverOnceContract).then(detailControlledViewContract).then(detailKeepAndLockContract).then(gridRowKeyContract).then(reportTableFourCallersContract).then(externalHoursApplicabilityContract).then(drilldownScopeCleanHoursAndCalibrationContract)
  .then(() => process.stdout.write('reports-review display contracts passed\n'), error => { console.error(error); process.exitCode = 1; });
