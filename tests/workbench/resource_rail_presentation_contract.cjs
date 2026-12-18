'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const { memoryStorage } = require('../_support/memory_storage.cjs');
const root = path.resolve(__dirname, '../..'), app = path.join(root, 'frontend/workbench/app');
const built = compile({
  sources: ['WorkbenchFormat.js', 'ResourceRail.jsx'].map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })),
  check_combined: false,
}).outputs;
const resourceKeys = ['process', 'material', 'op_int', 'machine', 'operator', 'op_ext', 'supplier'];
const nodes = Object.fromEntries([
  ['process', '工艺', '项'], ['material', '物料', '条'], ['op_int', '自制工种', '个'], ['machine', '设备', '台'],
  ['operator', '人员', '人'], ['op_ext', '外协工种', '个'], ['supplier', '供应商', '家'],
  ['calendar', '工作日历', '项']
].map(([key, label, unit]) => [key, { label, unit, icon: key === 'calendar' ? 'calendar-days' : key }]));
function runtime(storage = memoryStorage()) {
  let choice;
  const React = { Fragment: 'fragment', createElement: (type, props, ...children) => ({ type, props: { ...props, children } }),
    useState(initial) { if (!choice) choice = initial(); return [choice, value => { choice = value; }]; } };
  const context = vm.createContext({
    React,
    sessionStorage: storage,
    window: {},
    __wbStubs: {
      'resource-contract.js': { nodes },
      'ResourceControls.jsx': {
        Button: props => React.createElement('button', props, props.children),
        Icon: () => null,
        MetricValue: props => props.pending ? React.createElement('span', { 'data-pending': true }) : props.children,
      },
    },
  });
  for (const out of built) vm.runInContext(out.code, context, { filename: path.join(app, out.path) });
  const render = props => expand(context.__wbRuntime.getModule('ResourceRail.jsx')(props));
  // 与侧栏同一运行时里的 kit：显示层按它认 kit 统一错误对象。
  render.failure = context.__wbRuntime.getModule('shared/contract/kit.js').failure;
  return render;
}
function expand(node) {
  if (Array.isArray(node)) return node.flatMap(item => { const value = expand(item); return Array.isArray(value) ? value : [value]; });
  if (!node || typeof node !== 'object') return node;
  if (typeof node.type === 'function') return expand(node.type(node.props));
  return { ...node, props: { ...node.props, children: expand(node.props.children) } };
}
function all(node) {
  if (Array.isArray(node)) return node.flatMap(all);
  return node && typeof node === 'object' ? [node, ...all(node.props.children)] : [];
}
const find = (node, predicate) => all(node).find(predicate);
function text(node) {
  if (Array.isArray(node)) return node.map(text).join('');
  return node && typeof node === 'object' ? text(node.props.children) : node == null || node === false ? '' : String(node);
}
const hasClass = (node, name) => (node.props.className || '').split(' ').includes(name);
function buildCalendarSummary({ allowUrgent = true, saturdayProhibited = false } = {}) {
  const days = Array.from({ length: 7 }, (_, index) => {
    const date = '2026-10-' + String(5 + index).padStart(2, '0');
    const isWorking = index < 5;
    const explicit = (index < 5 && !allowUrgent) || (index === 5 && saturdayProhibited);
    const hours = isWorking || (index === 5 && saturdayProhibited) ? 7.3 : 0;
    return {
      date, weekday: index, source: explicit ? 'explicit' : 'service_default', status: 'known', explicit, issues: [],
      effective: {
        is_working: isWorking,
        is_rest: !isWorking,
        rest_reason: index === 5 && saturdayProhibited ? 'priorities_disabled' : !isWorking ? 'zero_hours' : null,
        hours,
        efficiency: 1,
        effective_hours: isWorking ? hours : 0,
        normal_effective_hours: isWorking ? hours : 0,
        urgent_effective_hours: isWorking && allowUrgent ? hours : 0,
        window_start: hours > 0 ? date + 'T08:00:00' : date + 'T00:00:00',
        window_end: hours > 0 ? date + 'T15:18:00' : date + 'T00:00:00',
        windows: hours > 0 ? [{ start: date + 'T08:00:00', end: date + 'T15:18:00' }] : [],
        allow_normal: isWorking,
        allow_urgent: isWorking && allowUrgent,
        crosses_midnight: false,
      },
    };
  });
  const sum = field => Number(days.reduce((acc, day) => acc + day.effective[field], 0).toFixed(4));
  return {
    days, week_start: '2026-10-05', week_end: '2026-10-11', factory_today: '2026-10-08', basis: '全局班次按起始日期归到那一天。',
    standard_hours: { status: 'known', value: 7.3 }, holiday_default_efficiency: { status: 'known', value: 0.8, basis: '假期未填写效率时使用此值。', issues: [] },
    stats: {
      work_days: days.filter(day => day.effective.is_working).length,
      rest_days: days.filter(day => day.effective.is_rest).length,
      configured_days: days.filter(day => day.explicit).length,
      default_days: days.filter(day => !day.explicit).length,
      effective_hours: sum('effective_hours'),
      normal_effective_hours: sum('normal_effective_hours'),
      urgent_effective_hours: sum('urgent_effective_hours'),
      unavailable_days: 0,
    },
  };
}
function fixture(options = {}) {
  const items = Object.fromEntries(resourceKeys.map(key => [key, { status: 'recorded', counts: { total: 3, active: 3 } }]));
  items.process = { status: 'pending', counts: { total: 4, route: 0, source: 4, hours: 0, ready: 0,
    route_confirmed: 4, source_confirmed: 0, hours_confirmed: 0 }, issues: [] };
  items.material = { status: 'zero', counts: { total: 0 } };
  items.op_int.counts = { total: 3, active: 3, without_machines: 0, available_operators: 3 };
  items.op_ext.counts = { total: 1, active: 1, merge_mode_unset: 1, available_suppliers: 1 };
  const calendar = buildCalendarSummary(options);
  const counts = Object.fromEntries(Object.entries(items).map(([key, item]) => [key, { total: item.counts.total }]));
  // counts.summary 是汇总读取本身（useQuery 的返回）：结果在 result，读到的数据在 result.data。
  counts.summary = { loading: false, error: null, result: { data: { readiness: { items }, calendar } } };
  return { node: 'material', counts, onNode() {}, onNavigate() {} };
}

// A fresh session opens the preparation chain. Manual choices survive node switches and remounts.
const storage = memoryStorage(), render = runtime(storage), props = fixture();
let tree = render(props);
assert.equal(tree.props['data-collapsed'], 'false');
assert(!text(tree).includes('只读汇总'));
assert(text(tree).includes('待归属 4'));
assert(text(tree).includes('已就绪 0 / 4 项') && text(tree).includes('工艺资料进度') && text(tree).includes('已齐：路线 4 / 归属 0 / 工时 0'));
assert(!text(tree).includes('已确认 0 / 4') && !text(tree).includes('工艺确认记录'));
// Preparation keeps one reading order, with equipment and people as parallel targets of the internal work type.
assert(text(tree).includes('工艺与物料'));
assert(text(tree).includes('加工资源'));
assert(text(tree).includes('按工时排产'));
assert(text(tree).includes('按自然日周期'));
const internal = find(tree, node => node.props['data-resource-source'] === 'op_int');
const external = find(tree, node => node.props['data-resource-source'] === 'op_ext');
assert.equal(internal.props['data-resource-targets'], 'machine operator');
assert.equal(external.props['data-resource-targets'], 'supplier');
assert.deepEqual(all(find(internal, node => hasClass(node, 'rail-branch-source'))).filter(node => node.props['data-rail-node']).map(node => node.props['data-rail-node']), ['op_int']);
assert.deepEqual(all(find(internal, node => hasClass(node, 'rail-branch-targets'))).filter(node => node.props['data-rail-node']).map(node => node.props['data-rail-node']), ['machine', 'operator']);
assert(text(internal).includes('未关联设备 0'));
assert(text(internal).includes('匹配人员 3'));
assert(text(external).includes('匹配供应商 1'));
assert(!text(tree).includes('匹配设备'));
find(tree, node => hasClass(node, 'rail-toggle')).props.onClick();
tree = render({ ...props, node: 'machine' });
assert.equal(tree.props['data-collapsed'], 'true');
assert.equal(find(tree, node => node.props['data-rail-node'] === 'calendar').props.title, '工作日历');
const remount = runtime(storage);
tree = remount(props);
assert.equal(tree.props['data-collapsed'], 'true');
find(tree, node => hasClass(node, 'rail-toggle')).props.onClick();
tree = remount(props);
assert.equal(tree.props['data-collapsed'], 'false');
assert.equal(storage.data.get('aps_resource_rail_collapsed'), 'false');

// Each day has a compact unit-free value, while rest, prohibited scheduling and unknown remain different facts.
let calendar = find(tree, node => hasClass(node, 'hb-cal-block'));
const cells = all(calendar).filter(node => node.props['data-calendar-date']);
assert.equal(cells.length, 7);
assert.equal(text(find(cells[0], node => hasClass(node, 'rail-day-value'))), '7.3');
assert.equal(text(find(cells[5], node => hasClass(node, 'rail-day-value'))), '休息');
assert.equal(text(find(cells[6], node => hasClass(node, 'rail-day-value'))), '休息');
assert(!text(find(calendar, node => hasClass(node, 'hb-cal-strip'))).includes('默认'));
assert(!text(find(calendar, node => hasClass(node, 'hb-cal-strip'))).includes('小时'));
assert(text(calendar).includes('每日折算标准工时（小时）'));
assert(text(calendar).includes('自制 · 全局'));
assert(text(calendar).includes('本周全部按默认规则'));
assert(!text(calendar).includes('普通件'));
tree = remount(fixture({ saturdayProhibited: true })); calendar = find(tree, node => hasClass(node, 'hb-cal-block'));
assert.equal(text(find(all(calendar).filter(node => node.props['data-calendar-date'])[5], node => hasClass(node, 'rail-day-value'))), '禁排');
assert(text(calendar).includes('单独设置 1 天 · 按默认 6 天'));
tree = remount(fixture({ allowUrgent: false })); calendar = find(tree, node => hasClass(node, 'hb-cal-block'));
assert(text(calendar).includes('普通件折算 36.5 小时 · 急件折算 0.0 小时'));
assert(text(calendar).includes('单独设置 5 天 · 按默认 2 天'));

// 周格提示逐段写当天的工作窗口：午休把一天分成两段就写两段，不并成首尾包络；起点已在次日、终点跨过零点的段写“次日”。
// 效率按万分比录入，百分数照原值显示到两位小数：80.25% 不舍成 80.3%，0.01% 不显示成 0%。
{
  const split = fixture(), summary = split.counts.summary.result.data.calendar, days = summary.days;
  Object.assign(days[0].effective, { hours: 8, efficiency: 0.8025, effective_hours: 6.42, normal_effective_hours: 6.42, urgent_effective_hours: 6.42,
    window_start: '2026-10-05T08:00:00', window_end: '2026-10-05T17:00:00',
    windows: [{ start: '2026-10-05T08:00:00', end: '2026-10-05T12:00:00' }, { start: '2026-10-05T13:00:00', end: '2026-10-05T17:00:00' }] });
  Object.assign(days[1].effective, { efficiency: 0.0001, effective_hours: 0.00073, normal_effective_hours: 0.00073, urgent_effective_hours: 0.00073 });
  Object.assign(days[2].effective, { hours: 4, effective_hours: 4, normal_effective_hours: 4, urgent_effective_hours: 4, crosses_midnight: true,
    window_start: '2026-10-07T22:00:00', window_end: '2026-10-08T03:00:00',
    windows: [{ start: '2026-10-07T22:00:00', end: '2026-10-08T00:00:00' }, { start: '2026-10-08T01:00:00', end: '2026-10-08T03:00:00' }] });
  summary.holiday_default_efficiency.value = 0.8025;
  const view = runtime()(split), cell = date => find(view, node => node.props['data-calendar-date'] === date).props.title.split('\n');
  assert.deepEqual(cell('2026-10-05').slice(1, 3), ['08:00–12:00、13:00–17:00', '班次 8.0 小时 × 效率 80.25%；折算标准工时 6.4 小时']);
  assert.equal(cell('2026-10-06')[2], '班次 7.3 小时 × 效率 0.01%；折算标准工时 0.0 小时');
  assert.equal(cell('2026-10-07')[1], '22:00–次日 00:00、次日 01:00–03:00（跨夜，归班次起始日）');
  assert.equal(cell('2026-10-08')[1], '08:00–15:18', '单段工作日照旧写一段');
  assert.equal(cell('2026-10-10')[1], '无工作时段');
  assert(text(view).includes('假期录入默认效率：80.25%。'));
}

const zeroParts = fixture();
zeroParts.counts.process = { total: 0 };
zeroParts.counts.summary.result.data.readiness.items.process = {
  status: 'zero',
  counts: { total: 0, route: 0, source: 0, hours: 0, ready: 0,
    route_confirmed: 0, source_confirmed: 0, hours_confirmed: 0 },
  issues: [],
};
assert(text(find(remount(zeroParts), node => node.props['data-rail-node'] === 'process')).includes('暂无零件'));

// Business failures remain visible above both expanded and collapsed navigation, including the actual error.
const failed = fixture();
failed.counts.summary.result.data.readiness.items.process = {
  status: 'unavailable',
  counts: { total: 4, route: null, source: null, hours: null, ready: null,
    route_confirmed: null, source_confirmed: null, hours_confirmed: null },
  issues: [{ code: 'process_workflow_unavailable', message: '工艺确认记录读取失败，请联系维护人员核对。' }],
};
tree = remount(failed);
assert(text(find(tree, node => node.props['data-rail-node'] === 'process')).includes('工艺阶段暂无数据'));
find(tree, node => hasClass(node, 'rail-toggle')).props.onClick(); tree = remount(failed);
const notices = find(tree, node => hasClass(node, 'rail-notices'));
assert(text(notices).includes('工艺确认记录读取失败'));
// The summary read error goes through the shared display rule: kit copy is shown as is, anything else shows the rail's fallback.
failed.counts.summary = { loading: false, error: remount.failure('本机数据库无法读取。'), result: null };
tree = remount(failed);
assert(text(find(tree, node => hasClass(node, 'rail-notices'))).includes('本机数据库无法读取。'));
// 汇总读取失败时整份周格是占位态：七天逐格写“未知”，周合计写“暂无数据”（展开查看后收回，后续沿用收起态）。
find(tree, node => hasClass(node, 'rail-toggle')).props.onClick(); tree = remount(failed);
const placeholderDays = all(find(tree, node => hasClass(node, 'hb-cal-block'))).filter(node => node.props['data-calendar-date']);
assert.equal(placeholderDays.length, 7);
assert(placeholderDays.every(day => text(find(day, node => hasClass(node, 'rail-day-value'))) === '未知' && day.props['data-calendar-status'] === 'unavailable'));
assert.equal(text(find(tree, node => node.props['data-calendar-week-hours'])), '本周折算标准工时 暂无数据');
find(tree, node => hasClass(node, 'rail-toggle')).props.onClick();
failed.counts.summary = { loading: false, error: new TypeError("Cannot read properties of undefined (reading 'counts')"), result: null };
tree = remount(failed);
assert(text(find(tree, node => hasClass(node, 'rail-notices'))).includes('产能链读取失败，请刷新后重试。'));
assert(!JSON.stringify(tree).includes('Cannot read properties'), 'A non-kit error message never reaches the rail');

const loading = fixture(); loading.counts.summary = { loading: true, error: null, result: null };
tree = runtime()(loading);
assert(text(tree).includes('正在读取…'));
assert(!text(tree).includes('未知'));
assert(!text(tree).includes('暂无数据'));

const zeroSuppliers = fixture();
zeroSuppliers.counts.summary.result.data.readiness.items.op_ext.counts.available_suppliers = 0;
tree = runtime()(zeroSuppliers);
assert(text(find(tree, node => node.props['data-resource-source'] === 'op_ext')).includes('匹配供应商 0'));
assert(text(find(tree, node => node.props['data-rail-node'] === 'material')).includes('0 条'));

const noSummary = fixture();
for (const key of resourceKeys) noSummary.counts[key] = { total: null };
noSummary.counts.summary = { loading: false, error: render.failure('本机数据库无法读取。'), result: null };
tree = runtime()(noSummary);
for (const key of resourceKeys) {
  assert(text(find(tree, node => node.props['data-rail-node'] === key)).includes('暂无数据'), key);
}

console.log('resource rail presentation contract: passed');
