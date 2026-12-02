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
const workbenchTermsStub = { report_actions: {}, outcomes: { unavailable: '此功能尚未开通。' } };
const controlMocks = { Issues: function Issues() {} };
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
const files = ['ResourceControls.jsx', 'ReportEvidence.jsx', 'ReportTable.jsx', 'ReportControls.jsx', 'CalibrationControls.jsx', 'DashboardPanels.jsx', 'ReportAPI.js', 'ReportDetail.jsx', 'ReportWorkspace.jsx', 'ReportCatalog.jsx', 'ReviewCharts.jsx'];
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
  external: { issues: [], unknown_count: 4, evaluation_gaps: [
    { source_ref: 'a', subject: '批次 A · 工序 10', code: 'association_missing', message: '关联资料缺失，请联系维护人员。' },
    { source_ref: 'b', subject: '批次 B · 工序 20', code: 'association_missing', message: '关联资料缺失，请联系维护人员。' },
    { source_ref: 'c', subject: '批次 C · 工序 30', code: 'unregistered', message: '请补充物流登记。' },
    { source_ref: 'd', subject: '批次 D · 工序 40', code: 'other_missing', message: '关联资料缺失，请联系维护人员。' }
  ] },
  actual: { issues: [], unknown_count: 1, evaluation_gaps: [
    { source_ref: 'e', subject: '批次 E · 工序 50', code: 'unreported', message: '暂无报工记录。' }
  ] }
};
const before = JSON.stringify(categories);
const grouped = DashboardPanels.Gaps({ categories, selected: 'external' });
const groupNodes = nodes(grouped), groupText = visibleText(grouped);
assert.equal(groupNodes.filter(node => node.props && node.props['data-gap-source']).length, 4, 'Every affected record remains in the table');
assert.equal(groupNodes.filter(node => node.type === 'p').length, 3, 'Only matching code and message share one explanation');
for (const gap of categories.external.evaluation_gaps) assert(groupText.includes(gap.subject));
assert(!groupText.includes('批次 E')); assert(groupText.includes('暂无法评估 · 4 项'));
assert.equal((groupText.match(/关联资料缺失，请联系维护人员。/g) || []).length, 2);
assert.equal(JSON.stringify(categories), before, 'Grouping must not alter source facts or counts');
assert.equal(nodes(DashboardPanels.Gaps({ categories, selected: 'all' })).filter(node => node.props && node.props['data-gap-source']).length, 5);
const operationCategories = JSON.parse(before);
operationCategories.external.evaluation_gaps.forEach((gap, index) => { gap.operation = {code:'OP（2026）_' + index, name:'表处理（外协）'}; });
const operationTree = DashboardPanels.Gaps({categories:operationCategories, selected:'external'});
const operationNodes = nodes(operationTree), operationText = visibleText(operationTree);
assert(operationText.includes('工序编号') && operationText.includes('工序名称'));
assert(operationText.includes('暂无法评估 · 4 道工序'));
assert(operationText.includes('OP（2026）_0') && operationText.includes('表处理（外协）'), 'Use separate source fields without parsing display punctuation');
assert(!operationText.includes('批次 A · 工序 10'), 'Structured rows do not repeat the combined subject');
assert(operationNodes.filter(node => node.type === 'details').every(node => !node.props.open), 'Start collapsed');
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
  const tableEl = explicitTable.find(n => n.props && n.props.caption === '设备利用率汇总');
  assert(tableEl, 'DataTable receives explicit caption');
  assert.equal(tableEl.props['aria-label'], '设备利用率汇总');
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
// 其他报表只桩掉组件本身，报表中心与它共用的导出归属 useExport 取真实模块。
const reportCatalogStub = function ReportCatalog() { return null; };
let lastSnapshot = null;
context.__wbRuntime.setStubs({
  'WorkbenchCaption.jsx': { useCaption() {} },
  'WorkbenchPageContext.jsx': { useSnapshot(value, enabled) { if (enabled) lastSnapshot = value; } },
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
      choices: {}, items: [],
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
readState = { loading: true, error: null, result: null, shown: null };
const loadingReportTree = nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav() {} }));
const loadingSort = loadingReportTree.find(node => node.type === ReportControls.Sort);
const loadingPager = loadingReportTree.find(node => node.type === ReportControls.Page);
const limitationsDetails = loadingReportTree.find(node => node.type === 'details' && node.props.className === 'rw-limitations');
const catalogDetails = loadingReportTree.find(node => node.type === 'details' && node.props.className === 'rw-catalog');
assert(loadingSort && loadingSort.props.state.page === 2, 'Sort remains mounted with updated page state while loading');
assert(loadingPager && loadingPager.props.busy === true && loadingPager.props.page.number === 2 && loadingPager.props.page.size === 20, 'Pager remains mounted while loading next page');
assert(limitationsDetails && catalogDetails && catalogDetails.props.open === true, 'Details shells remain mounted and preserve open state while loading');
// 其他报表子表绑父报表的票：同票翻页、排序的读取期间 result 暂空，子表沿用保留结果的同一张票，同票读回后不再重查；
// 保留值已断（上一轮读取失败）或刷新放弃旧票时不沿用。
const catalogTicket = tree => tree.find(node => node.type === reportCatalogStub).props.snapshot;
assert.equal(catalogTicket(initialReportTree), 'snap-1');
assert.equal(catalogTicket(loadingReportTree), undefined, '保留值已断时子表不沿用旧票');
readState = { loading: true, error: null, result: null, shown: loadedState.result };
const pagingTree = nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav() {} }));
assert.equal(catalogTicket(pagingTree), 'snap-1', '同票翻页读取期间子表沿用同一张票');
pagingTree.find(node => node.props && node.props['aria-label'] === '刷新报表').props.onClick();
assert.equal(catalogTicket(nodes(renderReportWorkspace({ initialContext: { catalogOpen: true }, onNav() {} }))), undefined, '刷新放弃旧票，读取期间子表不沿用');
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
  const { default: Catalog, useExport } = context.__wbRuntime.getModule('ReportCatalog.jsx'), downloads = [];
  states.length = 0; cursor = 0;
  assert.equal('fail' in useExport(['overdue']), false, 'useExport 只暴露实际在用的会话接口');
  context.__wbRuntime.setStub('ReportAPI.js', pendingDownloads(downloads));
  context.__wbRuntime.setStub('shared/session/query.js', { useQuery: (load, [kind]) => ({ loading: false, error: null, result: {
    meta: { snapshot_ref: 'catalog-' + kind },
    data: { columns: [{ key: 'batch_label', label: '批次' }], data_gaps: [], scope: { source: 'production' }, page: { number: 1, size: 10, total: 3, sort: [{ field: 'batch_label', direction: 'asc' }] } }
  }, reload() {} }) });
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
// 其他报表 → 正式执行复盘绑父报表的票：父级点「刷新报表」先撤票（读取期间子表停读），读回后换新票。旧票的在途导出不锁住新票的导出按钮，
// 结束时完成与失败提示都不写进新票，上一张票已有的完成提示也不带到新票；同票翻页不换票，在途导出照常结束并提示。
async function catalogReviewTicketOwnership() {
  const Catalog = context.__wbRuntime.getModule('ReportCatalog.jsx').default, downloads = [];
  let ticket = 'snap-1';
  context.__wbRuntime.setStub('ReportAPI.js', pendingDownloads(downloads));
  context.__wbRuntime.setStub('shared/session/query.js', { useQuery: (load, dependencies, { enabled }) => ({ loading: false, error: null, result: enabled ? {
    meta: { snapshot_ref: ticket },
    data: { columns: [{ key: 'batch_label', label: '批次' }], data_gaps: [], scope: { source: 'production' }, page: { number: 1, size: 10, total: 3, sort: [{ field: 'batch_label', direction: 'asc' }] } }
  } : null, reload() {} }) });
  states.length = 0;
  const render = () => { cursor = 0; return nodes(Catalog({ scope: { source: 'production', plan_ref: 'a'.repeat(48) }, snapshot: ticket })); };
  const refresh = next => { ticket = undefined; const busy = exportButton(render()).props.busy; ticket = next; return busy; };
  let tree = render();
  tree.find(node => node.props && node.props['aria-label'] === '其他报表').props.onChange({ target: { value: 'official-review' } }); tree = render();
  exportButton(tree).props.onClick(); tree = render();
  assert.equal(downloads[0].url, '/api/workbench/v1/reports/official-review/export');
  assert.equal(downloads[0].input.snapshot_ref, 'snap-1');
  tree.find(node => node.type === ReportControls.Page).props.onChange({ page: 2 }); tree = render();
  assert.equal(exportButton(tree).props.busy, true, '同票翻页不放弃在途导出');
  downloads[0].resolve({ filename: '正式执行复盘.xlsx', bytes: 1 }); await turns(); tree = render();
  assert.equal(notice(tree), '已交给浏览器下载：正式执行复盘.xlsx（完整范围）。', '同票翻页后导出完成照常提示');
  assert.equal(refresh('snap-2'), false, '父级刷新撤票期间旧导出状态不留在子表');
  tree = render();
  assert.equal(notice(tree), '', '上一张票的导出完成提示不带到新票');
  exportButton(tree).props.onClick(); tree = render();
  assert.equal(downloads[1].input.snapshot_ref, 'snap-2');
  assert.equal(refresh('snap-3'), false); tree = render();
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
      'shared/ui/Table.jsx': { DataTable: function DataTable() { return null; } },
      'WorkbenchDetailPanel.jsx': { default: function WorkbenchDetailPanel(props) { return { type: 'section', props, children: props.children }; } },
    });
    const records = Array.from({ length: 25 }, (_, i) => ({ record_kind: 'report', projection_index: i, report_no: 'R-' + i, record_kind_label: '报工', event_time: '2026-10-01T08:00:00', recorded_at: '2026-10-01T08:00:00', correction_history: [] }));
    context.__wbRuntime.setStub('shared/session/query.js', {
      useQuery: () => ({ loading: false, error: null, shown: { data: { detail: {
        operation: { ...operationDetail, batch_label: 'B1', operation_label: 'OP10', execution_label: '进行中', confirmed_finish: null, data_gaps: [] },
        records,
      } } } }),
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
        choices: {}, items: [],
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

  // 2) 对照：显式带 plan_ref=v1 与非空筛选导航进入时，刷新报表、点击真实「清除筛选」与页面快照均保持显式 plan_ref=v1。
  states.length = 0; lastQueryDeps = null; lastSnapshot = null; asked.length = 0;
  readState = makeState(v1, 1, 'snap-v1-explicit', { query: 'B009' });
  tree = renderWith({ scope: { source: 'production', plan_ref: v1, query: 'B009' } });
  assert.equal(asked.at(-1).plan_ref, v1, '显式计划导航首读携带指定 plan_ref');
  assert.equal(asked.at(-1).query, 'B009', '显式计划导航首读携带非空 query');
  assert.equal(lastSnapshot && lastSnapshot.scope.plan_ref, v1, '显式计划导航页面快照保留指定 plan_ref');
  tree.find(node => node.props && node.props['aria-label'] === '刷新报表').props.onClick();
  tree = renderWith({ scope: { source: 'production', plan_ref: v1, query: 'B009' } });
  assert.equal(asked.at(-1).plan_ref, v1, '显式计划导航刷新仍保留指定 plan_ref');
  const explicitScopeNode = tree.find(node => node.type === ReportControls.Scope);
  nodes(ReportControls.Scope(explicitScopeNode.props)).find(node => node.props && node.props['aria-label'] === '清除筛选').props.onClick();
  readState = makeState(v1, 1, 'snap-v1-cleared');
  tree = renderWith({ scope: { source: 'production', plan_ref: v1, query: 'B009' } });
  assert.equal(asked.at(-1).query, undefined, '显式计划模式点击真实清除筛选已清 query');
  assert.equal(asked.at(-1).plan_ref, v1, '显式计划模式点击真实清除筛选保留显式 plan_ref');

  // 3) R2-M4：reports 与 review 携带后端回显的 kind: 'execution_analysis' 导航进入时正常准入，首包 GET 与页面快照均剥离 kind；非法 kind 仍拒绝。
  for (const mode of ['reports', 'review']) {
    states.length = 0; lastQueryDeps = null; lastSnapshot = null; asked.length = 0;
    readState = makeState(v1, 1, 'snap-kind-' + mode);
    const kindTree = nodes(renderReportWorkspace({
      mode,
      initialContext: { scope: { kind: 'execution_analysis', source: 'production', plan_ref: v1 } },
      onNav: (...args) => navs.push(args),
    }));
    if (lastQueryLoad) lastQueryLoad(new AbortController().signal);
    assert.equal(kindTree.find(node => node.type === ReportControls.ErrorBox && node.props.error), undefined, mode + ' 携带 kind=execution_analysis 不报准入错误');
    assert.equal(asked.length, 1, mode + ' 正常发出首包 GET 请求');
    assert.equal(asked[0].plan_ref, v1, mode + ' 首包 GET 保留 plan_ref');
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
  context.__wbRuntime.setStub('ReviewChartViews.jsx', { DistributionChart: () => null, TrendChart: () => null, resourceColumns: () => [] });
  context.__wbRuntime.setStub('ReviewCharts.jsx', undefined);
  vm.runInContext(built.outputs.find(o => o.path === 'ReviewCharts.jsx').code, context, { filename: path.join(base, 'ReviewCharts.jsx') });
  const { ResourceHours } = context.__wbRuntime.getModule('ReviewCharts.jsx');
  for (const kind of ['machine', 'operator']) {
    const reviewTree = nodes(ResourceHours({
      data: { resources: { machines: [], people: [] } },
      view: { kind, page: 1 },
      onChange() {},
      onDrill() {},
      loading: false,
    }));
    const reviewTable = reviewTree.find(n => n.type === T.Table);
    assert(reviewTable && typeof reviewTable.props.title === 'string' && reviewTable.props.title.length > 0 && !reviewTable.props.title.includes('undefined'),
      'ReviewCharts(' + kind + ') 传入非空表格标题');
    const failedReviewTree = nodes(ResourceHours({
      data: null,
      view: { kind, page: 1 },
      onChange() {},
      onDrill() {},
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
    useQuery: (_load, [kind]) => ({
      loading: false, error: null,
      result: {
        meta: { snapshot_ref: 'snap-' + kind },
        data: {
          kind, columns: [{ key: 'batch_label', label: '批次' }], rows: [], data_gaps: [], scope: {},
          page: { number: 1, size: 10, pages: 1, total: 0, sort: [{ field: 'batch_label', direction: 'asc' }] },
        },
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
workspaceExportOwnership().then(followOfficialPlanContract).then(catalogExportOwnership).then(catalogReviewTicketOwnership).then(detailControlledViewContract).then(reportTableFourCallersContract)
  .then(() => process.stdout.write('reports-review display contracts passed\n'), error => { console.error(error); process.exitCode = 1; });
