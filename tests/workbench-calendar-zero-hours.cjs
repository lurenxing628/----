'use strict';
// No browser: 全局日历、批量维护、个人日历与默认工作时间的零工时提醒与时段错误唯一归属契约。
// 工作时段合法性只由后端准入（core/models/calendar_periods.py）：前端原样提交草稿，422 的时段字段错误由时段控件整组认领。
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../scripts/workbench/compile.cjs');
const { routeFetch, browser, json, envelope, failure } = require('./workbench/route_fetch.cjs');
const { createTreeHost, walk: nodes } = require('./_support/hook_host.cjs');
const { spawnNodeSync } = require('./_support/spawn_node.cjs');
const { commandStub } = require('./_support/command_stub.cjs');
const root = path.resolve(__dirname, '..'), app = path.join(root, 'frontend/workbench/app');
// 宿主还没对这张回执结算时交给保存窗的写后读结算（useWriteSettlement 的空闲态）。
const idleSettlement = { loading: false, done: false, error: null, retry() {} };

const jsSources = [
  'WorkbenchFormat.js', 'WorkbenchTerms.js', 'shared/network/transport.js', 'resource-contract.js',
  'CalendarContract.js', 'OperatorCalendarContract.js'
];
const jsxSources = [
  'WorkbenchReferences.jsx',
  'ResourceControls.jsx',
  'WorkPeriodFields.jsx',
  'OperatorCalendarPanel.jsx',
  'ResourceForms.jsx',
  'CalendarFields.jsx',
  'CalendarDayDialog.jsx',
  'CalendarDefaultsDialog.jsx',
  'CalendarRangeDialog.jsx'
];
const output = compile({
  sources: [...jsSources, ...jsxSources].map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })),
  check_combined: true
});

const document = {
  body: { style: {} },
  documentElement: { style: {}, setAttribute() {} },
  activeElement: null,
  addEventListener() {},
  removeEventListener() {}
};
const context = vm.createContext({
  console, document, URL, URLSearchParams, Map, Set, WeakMap, WeakSet, Date,
  setTimeout, clearTimeout, queueMicrotask, AbortController, DOMException, FormData, Blob, Headers, Response
});
context.window = context;
context.self = context;
context.location = { origin: 'http://localhost', href: 'http://localhost/workbench' };
// 只替换网络应答：请求照样走真实的 resource-api、transport 与校验。
const routes = {};
browser(context, routeFetch(routes), { origin: 'http://localhost' });
context.addEventListener = () => {};
context.removeEventListener = () => {};
context.dispatchEvent = () => {};
context.__wbStubs = {
  'shared/ui/icons.jsx': {
    WorkbenchIcon: ({ name, className }) => context.React.createElement('svg', { className, 'data-wb-icon': name, 'aria-hidden': true }),
    Ico: ({ name }) => context.React.createElement('svg', { 'data-ico': name, 'aria-hidden': true }),
    SMIcon: ({ name }) => context.React.createElement('svg', { 'data-sm-icon': name, 'aria-hidden': true }),
    TransferIcon: ({ kind }) => context.React.createElement('svg', { 'data-transfer': kind, 'aria-hidden': true }),
  },
  'FieldReportIcons.js': { iconNodes: {} },
};

vm.runInContext(fs.readFileSync(path.join(root, 'static/workbench/vendor/react-18.3.1.production.min.js'), 'utf8'), context);
const realReact = context.React;

// 组件状态与 effect 走共享 hook 宿主（tests/_support/hook_host.cjs）：mount 一棵树，render(props) 重渲染，settle() 提交 effect 并等读取应答。
// 替身 DOM：表单或弹窗主体的 ref 节点按挂载树的当前渲染回答 focusFirstInvalid 的 [aria-invalid="true"] 查询，交出其下标红控件的替身；
// 哪个替身收到 focus()，focused 就记下那个控件节点。
const pages = new Set();
let focused = null;
const controlDom = node => ({ tagName: String(node.type).toUpperCase(), disabled: Boolean(node.props.disabled), parentElement: null,
  closest: () => null, getClientRects: () => [{ width: 100, height: 24 }], scrollIntoView() {}, focus() { focused = node; } });
function refNode() {
  const dom = {
    querySelector: () => null, contains: () => false, focus() {},
    querySelectorAll(selector) {
      if (selector !== '[aria-invalid="true"]') return [];
      const owner = [...pages].flatMap(page => page.nodes).find(node => node.dom === dom);
      assert(owner, 'focusFirstInvalid 查询的节点不在任何挂载树里');
      return nodes(owner.children).filter(node => [true, 'true'].includes(node.props['aria-invalid'])).map(controlDom);
    }
  };
  return dom;
}
context.getComputedStyle = () => ({ visibility: 'visible' });
const treeHost = createTreeHost(realReact, { refNode });
context.React = Object.assign({}, realReact, treeHost.hooks);
const mount = (Component, props) => {
  const page = treeHost.mount(Component, props), unmount = page.unmount;
  pages.add(page);
  page.unmount = () => { pages.delete(page); unmount(); };
  return page;
};
const render = (Component, props) => treeHost.mount(Component, props).tree;
// 真正收到 focus() 的控件：类型与可读名称（Field 给输入框挂的 aria-label，按钮取它的文字）。
const focusedControl = () => focused && [focused.type, focused.props['aria-label'] || visible(focused)];

const compiledMap = new Map(output.outputs.map(row => [row.path, row.code]));
for (const name of jsSources) {
  vm.runInContext(compiledMap.get(name), context, { filename: name });
}

context.__wbRuntime.setStubs({
  'WorkbenchGuards.js': {
    useDirtyGuard: () => 'guard-owner',
    confirmLeave: async () => true
  },
  'WorkbenchControls.jsx': {},
});
jsxSources.forEach(name => vm.runInContext(compiledMap.get(name), context, { filename: name }));
const getMod = rel => context.__wbRuntime.getModule(rel);
const w = {
  CalendarFields: getMod('CalendarFields.jsx'),
  APSCalendarContract: getMod('CalendarContract.js'),
  APSOperatorCalendar: getMod('OperatorCalendarContract.js'),
  APSWorkbenchTransport: getMod('shared/network/transport.js'),
  CalendarDayDialog: getMod('CalendarDayDialog.jsx'),
  CalendarRangeDialog: getMod('CalendarRangeDialog.jsx'),
  OperatorCalendarPanel: getMod('OperatorCalendarPanel.jsx'),
  ResourceForms: getMod('ResourceForms.jsx'),
  CalendarDefaultsDialog: getMod('CalendarDefaultsDialog.jsx'),
  APSResourceContract: getMod('resource-contract.js'),
  kit: getMod('shared/contract/kit.js'),
  writeBasis: getMod('shared/session/write-basis.js'),
};

function visible(node) {
  if (node === null || node === undefined || typeof node === 'boolean') return '';
  if (Array.isArray(node)) return node.map(visible).join('');
  if (typeof node !== 'object') return String(node);
  const p = node.props || {};
  if (p.hidden || p['aria-hidden'] === true || p['aria-hidden'] === 'true'
      || /\bwb-visually-hidden\b/.test(p.className || '')
      || p.style && (p.style.display === 'none' || p.style.visibility === 'hidden')) return '';
  if (node.type === 'details' && !p.open) {
    const flat = Array.isArray(node.children) ? node.children.flat(Infinity) : [node.children];
    return visible(flat.find(child => child && child.type === 'summary'));
  }
  return visible(node.children);
}
const countVisible = (tree, message) => visible(tree).split(message).length - 1;
const alerts = tree => nodes(tree).filter(node => node.props && node.props.role === 'alert');
const fieldAlerts = tree => alerts(tree).filter(node => /\bwb-field-error\b/.test(node.props.className || ''));
const timeInputs = tree => nodes(tree).filter(node => node.type === 'input' && node.props.type === 'time');

const note = w.APSCalendarContract.zeroHoursNote;
const notes = tree => nodes(tree).filter(node => /\bwb-issues\b/.test(node.props && node.props.className || ''))
  .filter(node => visible(node).includes(note));

// 本机不判时段规则：重叠、首段从次日开始、起止没填齐、超过 8 段、跨越超过 24 小时都原样进全局与个人日历的提交载荷，交后端准入。
const backendOnlyPeriods = [
  [{ start: '08:00', end: '12:00', day_offset: 0 }, { start: '11:00', end: '15:00', day_offset: 0 }],
  [{ start: '01:00', end: '03:00', day_offset: 1 }],
  [{ start: '08:00', end: '', day_offset: 0 }],
  Array.from({ length: 9 }, (_, index) => ({ start: String(index * 2).padStart(2, '0') + ':00', end: String(index * 2).padStart(2, '0') + ':30', day_offset: 0 })),
  [{ start: '08:00', end: '20:00', day_offset: 0 }, { start: '07:00', end: '09:00', day_offset: 1 }]
];
for (const periods of backendOnlyPeriods) {
  const workDraft = { type: 'work', eff: '100', allowNormal: 'yes', allowUrgent: 'yes', note: '', periods };
  assert.equal(JSON.stringify(w.APSCalendarContract.input(workDraft).periods), JSON.stringify(periods), '全局日历原样提交时段：' + JSON.stringify(periods));
  assert.equal(JSON.stringify(w.APSOperatorCalendar.input(workDraft, { explicit: false }).periods), JSON.stringify(periods), '个人日历原样提交时段：' + JSON.stringify(periods));
}

// 全局日历：工作日时段全部移除时提醒；有时段或休息日不提醒。
const baseDayDraft = { type: 'work', eff: '100', allowNormal: 'yes', allowUrgent: 'yes', note: '',
  periods: [{ start: '08:00', end: '16:00', day_offset: 0 }] };
const renderFields = (value, error = null) => render(w.CalendarFields.Fields, { value, error, onChange() {} });
assert.equal(notes(renderFields({ ...baseDayDraft, periods: [] })).length, 1, '工作日时段全部移除时提醒');
assert.equal(notes(renderFields(baseDayDraft)).length, 0, '有工作时段不提醒');
assert.equal(notes(renderFields({ ...baseDayDraft, periods: [{ start: '08:00', end: '12:00', day_offset: 0 }] })).length, 0, '单段工作时段不提醒');
assert.equal(notes(renderFields({ ...baseDayDraft, type: 'rest', periods: [] })).length, 0, '休息日不提醒');

// 批量维护与单日草稿：自定义默认时段（06:00-14:00）贯穿新建草稿、休息/工作切换与 input() 输出。
// 休息 / 工作切换走真实表单：在 Fields 上点「休息日」「工作日」，取它交回的下一份草稿。
const switchTo = (value, label) => {
  let next = null;
  const tree = render(w.CalendarFields.Fields, { value, error: null, onChange(changed) { next = changed; } });
  nodes(tree).find(node => node.type === 'button' && visible(node) === label).props.onClick();
  return next;
};
const factoryDefault = [{ start: '06:00', end: '14:00', day_offset: 0 }];
let rangeDraft = w.APSCalendarContract.draft(factoryDefault);
assert.equal(JSON.stringify(rangeDraft.periods), JSON.stringify(factoryDefault));
rangeDraft = switchTo(switchTo({ ...rangeDraft, periods: [] }, '休息日'), '工作日');
assert.equal(JSON.stringify(rangeDraft.periods), '[]', '明确清空的时段来回切换后仍为空');
assert.equal(JSON.stringify(w.APSCalendarContract.input(rangeDraft)), JSON.stringify({
  type: 'work', periods: [], note: null, eff: 100, allowNormal: 'yes', allowUrgent: 'yes'
}));

const calendarWriteContext = {
  write_token: 'tok-cal',
  capabilities: { 'calendar.upsert': true, 'calendar.delete': true, 'calendar.confirm': true, 'calendar.defaults': true },
  blocked_reasons: []
};
const calendarDayDto = d => ({
  date: '2026-10-' + String(d).padStart(2, '0'), day: d, weekday: (d + 2) % 7, is_weekend: (d + 2) % 7 >= 5, is_today: false,
  explicit: false, calendar_ref: null, entity: null, default_periods: factoryDefault,
  write_context: calendarWriteContext,
  fields: { type: 'work', hours: 8, eff: 100, allowNormal: 'yes', allowUrgent: 'yes', note: null, periods: factoryDefault },
  effective: { is_working: true, hours: 8, window_start: '2026-10-01T06:00:00', window_end: '2026-10-01T14:00:00', periods: factoryDefault }
});
const urgentOnlyDay = {
  ...calendarDayDto(1),
  explicit: true,
  calendar_ref: 'b'.repeat(48),
  entity: { ref: 'b'.repeat(48) },
  fields: { type: 'work', hours: 8, eff: 100, allowNormal: 'no', allowUrgent: 'yes', note: null, periods: factoryDefault }
};
let urgentDraft = w.APSCalendarContract.draft(urgentOnlyDay);
urgentDraft = switchTo(switchTo(urgentDraft, '休息日'), '工作日');
assert.equal(urgentDraft.allowNormal, 'no', '已有仅急件工作日往返切换后保留普通件限制');
assert.equal(urgentDraft.allowUrgent, 'yes');
assert.equal(JSON.stringify(w.APSCalendarContract.input(urgentDraft, urgentOnlyDay)), '{}');
const restFromBlankEff = switchTo({ ...w.APSCalendarContract.draft(urgentOnlyDay), eff: '' }, '休息日');
assert.equal(JSON.stringify(w.APSCalendarContract.input(restFromBlankEff, urgentOnlyDay)), JSON.stringify({
  type: 'rest', periods: []
}));
assert.equal(JSON.stringify(w.APSCalendarContract.input(restFromBlankEff)), JSON.stringify({
  type: 'rest', periods: [], note: null
}));

// 休息日改工作日：即使工作时段和原来一样也必须提交，全部移除就是明确的零工时；后端不替它沿用。
const restDay = {
  ...urgentOnlyDay,
  fields: { type: 'rest', hours: 0, eff: 100, allowNormal: 'no', allowUrgent: 'no', note: null, periods: [] }
};
// 休息态只显示登记类型、备注和保存说明：工作时段、效率、两项许可整块不显示；草稿里的上班安排原样保留，切回工作日再出现。
const numberInputs = tree => nodes(tree).filter(node => node.type === 'input' && node.props.type === 'number');
const restFields = render(w.CalendarFields.Fields, { value: w.APSCalendarContract.draft(restDay), error: null, onChange() {}, restNote: '休息说明' });
assert.equal(timeInputs(restFields).length, 0, '休息日不显示工作时段');
assert.equal(numberInputs(restFields).length, 0, '休息日不显示效率');
assert.equal(JSON.stringify(nodes(restFields).filter(node => node.type === 'button' && node.props['aria-pressed'] === true).map(visible)),
  JSON.stringify(['休息日']), '休息日不显示两项许可');
assert(visible(restFields).includes('休息说明'), '休息态显示调用方给的保存说明');
assert.equal(JSON.stringify(w.CalendarFields.fieldPaths({ type: 'rest' })), JSON.stringify(['fields.note']),
  '休息态只挂载备注输入，只认领备注的字段错误');
// 文件导入的假期带工时（09:00–12:00、急件可排）：编辑类型取登记的休息日（calendars_projection.calendar_policy），
// 能不能排产只看 effective。仍选休息原样保存不发任何字段、只改备注只发备注；要改时段得先改成工作日，类型随时段一起提交，
// 改不出“仍是假期却换了工时”。
const morning = [{ start: '09:00', end: '12:00', day_offset: 0 }];
const importedHoliday = {
  ...urgentOnlyDay, date: '2026-10-17', is_weekend: true,
  fields: { type: 'rest', hours: 3, eff: 100, allowNormal: 'no', allowUrgent: 'yes', note: null, periods: morning },
  effective: { is_working: true, hours: 3, window_start: '2026-10-17T09:00:00', window_end: '2026-10-17T12:00:00', periods: morning }
};
const holidayDraft = w.APSCalendarContract.draft(importedHoliday);
assert.equal(holidayDraft.type, 'rest', '登记为假期的日子按休息日打开');
assert.equal(JSON.stringify(w.APSCalendarContract.input(holidayDraft, importedHoliday)), '{}', '仍选休息原样保存不发字段');
assert.equal(JSON.stringify(w.APSCalendarContract.input({ ...holidayDraft, note: '只改备注' }, importedHoliday)), JSON.stringify({ note: '只改备注' }));
const holidayRest = render(w.CalendarFields.Fields, { value: holidayDraft, error: null, onChange() {} });
assert.equal(timeInputs(holidayRest).length + numberInputs(holidayRest).length, 0, '假期带工时在休息态不露出时段和效率输入');
const holidayToWork = switchTo(holidayDraft, '工作日');
assert.deepEqual([JSON.stringify(holidayToWork.periods), holidayToWork.allowNormal, holidayToWork.allowUrgent], [JSON.stringify(morning), 'no', 'yes'],
  '改成工作日带出它自己登记的时段和许可');
assert.equal(JSON.stringify(w.APSCalendarContract.input({ ...holidayToWork, periods: [{ ...morning[0], end: '13:00' }] }, importedHoliday)),
  JSON.stringify({ type: 'work', periods: [{ start: '09:00', end: '13:00', day_offset: 0 }] }), '改时段必须连类型一起改成工作日');
// 日历详情现状区（CalendarFields.Policy，单日弹窗与批量维护预检共用）：第一行是这一天实际能不能排产和可排工时，整块只出现这一处；
// 第二行是登记的安排（没单独设置时是默认安排）：类型、工作时段、效率，两项许可写“允许 / 不允许”。
// 可排工时按 effective：有工作时段且至少一类允许才可排产；登记了时段但两类都不允许是 0，不拿登记时段的工时充数，也不乘效率。
{
  const policyText = value => visible(render(w.CalendarFields.Policy, { value }));
  const zeroBoth = { ...urgentOnlyDay,
    fields: { ...urgentOnlyDay.fields, hours: 0, allowNormal: 'yes', periods: [] },
    effective: { is_working: false, hours: 0, window_start: '2026-10-01T00:00:00', window_end: '2026-10-01T00:00:00', periods: [] } };
  const stoppedMorning = { ...urgentOnlyDay,
    fields: { ...urgentOnlyDay.fields, hours: 3, eff: 80, allowUrgent: 'no', periods: morning },
    effective: { is_working: false, hours: 3, window_start: '2026-10-01T09:00:00', window_end: '2026-10-01T12:00:00', periods: morning } };
  for (const [value, conclusion, registered] of [
    [zeroBoth, '单独设置 · 不排产 · 可排工时 0 小时', '登记的安排：工作日 · 无工作时段 · 效率 100% · 普通件允许 · 急件允许'],
    [stoppedMorning, '单独设置 · 不排产 · 可排工时 0 小时', '登记的安排：工作日 · 09:00–12:00 · 效率 80% · 普通件不允许 · 急件不允许'],
    [importedHoliday, '单独设置 · 可排产 · 可排工时 3 小时', '登记的安排：休息日 · 09:00–12:00 · 效率 100% · 普通件不允许 · 急件允许'],
    [calendarDayDto(5), '默认规则 · 可排产 · 可排工时 8 小时', '默认安排：工作日 · 06:00–14:00 · 效率 100% · 普通件允许 · 急件允许']
  ]) {
    const text = policyText(value);
    assert(text.includes(conclusion), '现状区的实际结论应为「' + conclusion + '」：' + text);
    assert(text.includes(registered), '现状区的登记值应为「' + registered + '」：' + text);
    assert.equal((text.match(/可排产|不排产/g) || []).length, 1, '实际结论只出现一处：' + text);
    assert(!/(普通件|急件)不?可排/.test(text), '登记的许可不叫可排 / 不可排：' + text);
  }
}
const restToWork = switchTo(w.APSCalendarContract.draft(restDay), '工作日');
assert.equal(JSON.stringify(restToWork.periods), JSON.stringify(factoryDefault), '休息日切回工作日先填默认时段');
assert.deepEqual([restToWork.allowNormal, restToWork.allowUrgent], ['yes', 'yes'], '休息日首次改工作日，普通件和急件都可排');
assert.equal(JSON.stringify(w.APSCalendarContract.input(restToWork, restDay).periods), JSON.stringify(factoryDefault));
assert.equal(JSON.stringify(w.APSCalendarContract.input({ ...restToWork, periods: [] }, restDay).periods), '[]', '全部移除后明确提交空时段');
const stoppedHoliday = { ...restDay, fields: { ...restDay.fields, periods: factoryDefault } };
assert.equal(JSON.stringify(w.APSCalendarContract.input(
  switchTo(w.APSCalendarContract.draft(stoppedHoliday), '工作日'), stoppedHoliday).periods),
JSON.stringify(factoryDefault), '原有时段不变也随类型一起提交');

// 个人日历：自定义默认时段贯穿草稿、切换与提交。月读只签单日保存与清除，范围设置与清除的能力由范围预检另签。
const opWriteContext = {
  write_token: 'tok-op', expires_at: '2026-10-15T13:00:00',
  capabilities: { 'operator.calendar_upsert': true, 'operator.calendar_delete': true },
  blocked_reasons: []
};
const date = '2026-10-05', defaults = [{ start: '08:30', end: '11:50', day_offset: 0 }, { start: '13:30', end: '17:30', day_offset: 0 }];
const blank = { date, day: 5, weekday: 0, is_weekend: false, is_today: false, explicit: false, calendar_ref: null, periods: null, default_periods: defaults,
  day_type: null, efficiency: null, allow_normal: null, allow_urgent: null, remark: null };
const customBlank = { ...blank, default_periods: factoryDefault };
const operatorDraft = w.APSOperatorCalendar.draftOf(customBlank);
assert.equal(JSON.stringify(operatorDraft.periods), JSON.stringify(factoryDefault));
assert.equal(JSON.stringify(w.APSOperatorCalendar.input(operatorDraft, customBlank)), JSON.stringify({
  type: 'work', allowNormal: 'yes', allowUrgent: 'yes', eff: 100, periods: factoryDefault, note: null
}));
const opRestFromBlankEff = { ...operatorDraft, type: 'rest', eff: '' };
assert.equal(JSON.stringify(w.APSOperatorCalendar.input(opRestFromBlankEff, customBlank)), JSON.stringify({
  type: 'rest', allowNormal: 'no', allowUrgent: 'no', periods: [], note: null
}));
const explicitDay = { ...blank, explicit: true, calendar_ref: 'c'.repeat(48), day_type: 'workday', efficiency: 1,
  allow_normal: 'yes', allow_urgent: 'yes', periods: defaults };
const explicitDraft = w.APSOperatorCalendar.draftOf(explicitDay);
assert.equal(JSON.stringify(w.APSOperatorCalendar.input({ ...explicitDraft, note: '   ' }, explicitDay)), JSON.stringify({
  type: 'work', allowNormal: 'yes', allowUrgent: 'yes', periods: defaults, note: null
}), '已单独设置日期效率未改动时不重复带 eff，空白备注归一为 null');
assert.equal(JSON.stringify(w.APSOperatorCalendar.input({ ...explicitDraft, eff: ' 125 ', note: ' 夜班 ' }, explicitDay)), JSON.stringify({
  type: 'work', allowNormal: 'yes', allowUrgent: 'yes', eff: 125, periods: defaults, note: '夜班'
}));
assert.equal(w.APSOperatorCalendar.tag(explicitDay).tone, 'cfg');
assert.equal(w.APSOperatorCalendar.tag({ ...explicitDay, periods: [] }).tone, 'rest', '零工时工作日显示休息');
assert.equal(w.APSOperatorCalendar.tag({ ...explicitDay, allow_normal: 'no', allow_urgent: 'no' }).tone, 'rest');
// 范围预检逐日文字：许可写“允许 / 不允许”；登记为上班但没有工作时段、或两类都不允许时写明这一天排不了产；没单独设置的按默认安排。
assert.equal(w.APSOperatorCalendar.dayText(explicitDay), '上班 08:30–11:50、13:30–17:30 · 效率 100% · 普通件允许 · 急件允许');
assert.equal(w.APSOperatorCalendar.dayText({ ...explicitDay, periods: [] }),
  '上班 无工作时段 · 效率 100% · 普通件允许 · 急件允许 · 这一天排不了产', '零工时的上班日写明排不了产');
assert.equal(w.APSOperatorCalendar.dayText({ ...explicitDay, allow_normal: 'no', allow_urgent: 'no' }),
  '上班 08:30–11:50、13:30–17:30 · 效率 100% · 普通件不允许 · 急件不允许 · 这一天排不了产', '两类都不允许的上班日写明排不了产');
assert.equal(w.APSOperatorCalendar.dayText(blank), '按默认安排');
const ref = 'a'.repeat(48);
// 个人日历月读回整月，每天的形状同 web/routes/workbench/operator_calendars.py 的月历（day / weekday / is_weekend / is_today 与默认时段）；
// 第 5 天没单独设置、带两段默认时段，第 6 天单独设置成上班但没有工作时段（零工时），第 7 天单独设置了两段时段。
function operatorMonthData(year, month) {
  const prefix = year + '-' + String(month).padStart(2, '0') + '-', count = new Date(Date.UTC(year, month, 0)).getUTCDate();
  const explicit = { explicit: true, day_type: 'workday', efficiency: 1, allow_normal: 'yes', allow_urgent: 'yes', remark: null };
  const days = Array.from({ length: count }, (_, index) => {
    const day = index + 1, weekday = (new Date(Date.UTC(year, month - 1, day)).getUTCDay() + 6) % 7;
    const value = { ...blank, date: prefix + String(day).padStart(2, '0'), day, weekday, is_weekend: weekday >= 5 };
    return day === 6 ? { ...value, ...explicit, calendar_ref: 'd'.repeat(48), periods: [] } : day === 7 ? { ...value, ...explicit, calendar_ref: 'e'.repeat(48), periods: defaults } : value;
  });
  return { year, month, operator_ref: ref, as_of: prefix + '15T12:00:00', time_basis: 'factory_local', days,
    stats: { configured: 2, work_days: 1 }, write_context: opWriteContext, previous_month: null, next_month: null };
}

const overlapPeriods = [{ start: '08:00', end: '12:00', day_offset: 0 }, { start: '11:00', end: '15:00', day_offset: 0 }];
// 后端时段准入的拒绝正文（core/models/calendar_periods.py、默认工作时间 calendar_defaults.py），422 落在各表单的时段路径上。
const overlapMessage = '工作时段应按时间先后填写，不能重叠。';
const firstDayOffsetMessage = '首段须从当天开始，后续时段可选择当天或次日。';
const incompleteMessage = '工作时段请填写小时和分钟，例如 08:00。';
// 后端准入（core/models/workbench_calendar.py 的 calendar_fields，全局与个人日历共用）：工作日显式送空时段是合法的零工时工作日；
// 效率不在 (0, 200] 才按 fields.eff 回 422。
const effMessage = '效率须大于 0 且不超过 200%。';
const fieldRejection = (fieldPath, message) => ({
  ok: false,
  committed: false,
  error: {
    code: 'invalid_input',
    message,
    fields: [{ path: fieldPath, message }],
    retryable: false,
    request_ref: '1'.repeat(32)
  }
});
const serverFieldRejection = (fieldPath, message) => w.APSWorkbenchTransport.envelopeFailure(fieldRejection(fieldPath, message), 422);
const effInput = tree => nodes(tree).find(node => node.type === 'input' && node.props.type === 'number');
// 效率错误由效率字段认领：输入框标 aria-invalid，aria-describedby 指向写着中文正文的字段错误，整页只出现 1 次。
function assertEffError(tree, surface) {
  const input = effInput(tree);
  assert.equal(input.props['aria-invalid'], true, surface + ' 效率输入框标 aria-invalid');
  const described = nodes(tree).find(node => node.props && node.props.id === input.props['aria-describedby']);
  assert.equal(visible(described), effMessage, surface + ' 效率输入框关联中文错误正文');
  assert.equal(countVisible(tree, effMessage), 1, surface + ' 效率错误正文只出现 1 次');
}
const makeCommand = (overrides = {}) => {
  const frozenIntent = {};
  const cmd = commandStub({
    locked: false, phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, refreshing: false,
    error: null, result: null,
    isUnconfirmed: () => Boolean(cmd.unconfirmed),
    frozen: () => (cmd.unconfirmed ? frozenIntent : null),
    reset: () => true, abandon: () => true, clearRejection: () => false, runRefresh: fn => fn(),
    async submit() {}, async replay() {},
    ...overrides
  });
  return cmd;
};
const findButton = (tree, label) => nodes(tree).find(node => node.type === 'button' && visible(node).includes(label));
const segment = (tree, label) => nodes(tree).find(node => node.type === 'button' && visible(node) === label);
const clickButton = (tree, label) => findButton(tree, label).props.onClick({ currentTarget: {}, preventDefault() {} });
const periodSelects = tree => nodes(tree).filter(node => node.type === 'select');

const periodControls = tree => nodes(tree).filter(node => node.type === 'select' || node.type === 'input' && node.props.type === 'time');
// 时段错误整组认领：组内每个开始日期、开始、结束输入都标红并指向同一条字段错误，这条错误只出现 1 次。
function assertPeriodsClaimed(tree, message, surface) {
  const alertsHere = fieldAlerts(tree);
  assert.equal(alertsHere.length, 1, surface + ' 时段字段错误带 role="alert"');
  assert.equal(visible(alertsHere[0]), message, surface + ' 时段字段错误正文');
  assert.equal(countVisible(tree, message), 1, surface + ' 时段字段错误只出现 1 次');
  const controls = periodControls(tree);
  assert(controls.length > 0 && controls.every(node => node.props['aria-invalid'] === true && node.props['aria-describedby'] === alertsHere[0].props.id),
    surface + ' 时段组内每个输入都标红并关联错误正文');
}

(async () => {
  // 1. CalendarDayDialog：本机不判时段规则，保存原样送出草稿；服务端 fields.periods 的 422 由时段组整组认领、只出现 1 次并聚焦组内第一项，
  // 草稿留着继续改，改一下就清掉这次拒绝。删掉首段后新首段从次日开始时，开始日期下拉照常可改，改回当天再保存即确收、窗口进入完成态。
  // 零工时照常保存，服务端效率 422 标在效率上且只出现 1 次。整月写入依据归宿主持有：用真实持有者包一层，宿主当前月读里就是这一天。
  const dayMonth = { data: { days: [restDay] } };
  const DayHost = props => context.React.createElement(w.CalendarDayDialog, { ...props, basis: w.writeBasis.useWriteBasis(props.command.ledger, dayMonth) });
  let dayCmd = makeCommand();
  const dayProps = () => ({ day: restDay, command: dayCmd, onClose() {}, settlement: idleSettlement });
  const dayPage = mount(DayHost, dayProps()), renderDay = () => dayPage.render(dayProps());
  const daySubmitted = [];
  // 下一次保存时服务端的应答：message 为 null 是确收，否则是 fields.periods 的 422；改草稿时命令会话清掉上一次拒绝。
  const answerDay = message => Object.assign(dayCmd, {
    async submit(...args) {
      daySubmitted.push(args[4].fields.periods);
      Object.assign(dayCmd, message ? { phase: 'rejected', error: serverFieldRejection('fields.periods', message) }
        : { phase: 'done', result: { result: 'committed', receipt_ref: 'r'.repeat(32) } });
    },
    clearRejection() { const rejected = dayCmd.phase === 'rejected'; Object.assign(dayCmd, { phase: 'idle', error: null }); return rejected; }
  });
  const submitDay = async () => { await nodes(renderDay()).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} }); return renderDay(); };
  let tree = renderDay();
  clickButton(tree, '工作日');
  tree = renderDay();
  assert.equal(periodSelects(tree).length, 1);
  assert.equal(periodSelects(tree)[0].props.disabled, false, '首段开始日期下拉不按序号锁定');
  clickButton(tree, '新增工作时段');
  tree = renderDay();
  let times = timeInputs(tree);
  times[0].props.onChange({ target: { value: '08:00' } });
  tree = renderDay(); times = timeInputs(tree);
  times[1].props.onChange({ target: { value: '12:00' } });
  tree = renderDay(); times = timeInputs(tree);
  times[2].props.onChange({ target: { value: '11:00' } });
  tree = renderDay(); times = timeInputs(tree);
  times[3].props.onChange({ target: { value: '15:00' } });
  tree = renderDay();
  assert.equal(fieldAlerts(tree).length, 0, '未提交前不触发 role="alert"');
  assert.equal(countVisible(tree, overlapMessage), 0, '本机不判时段重叠');
  assert.equal(countVisible(tree, '实际工作 8 小时；时段之间不排产。'), 1, '未提交前实时显示逐段合计');

  answerDay(overlapMessage);
  focused = null;
  tree = await submitDay();
  assert.equal(JSON.stringify(daySubmitted.at(-1)), JSON.stringify(overlapPeriods), '重叠时段原样送服务端准入');
  assertPeriodsClaimed(tree, overlapMessage, 'CalendarDayDialog');
  await dayPage.settle();
  assert.deepEqual(focusedControl(), ['select', '工作时段第 1 段开始日期'], 'CalendarDayDialog 收到时段 422 后聚焦时段组第一项');
  assert.deepEqual(timeInputs(tree).map(input => input.props.value), ['08:00', '12:00', '11:00', '15:00'], '被拒后草稿原样保留');

  // 两段跨日（22:00-00:00 当天 + 01:00-03:00 次日）移除第 1 段：新首段保留 day_offset === 1（不静默篡改），下拉照常可改；
  // 保存后服务端按首段规则回 fields.periods 并聚焦首段开始日期，改回当天即清掉这次拒绝，再保存即确收、窗口进入完成态。
  times = timeInputs(tree);
  times[0].props.onChange({ target: { value: '22:00' } });
  tree = renderDay();
  assert.equal(fieldAlerts(tree).length, 0, '改草稿就清掉上一次的服务端拒绝');
  times = timeInputs(tree);
  times[1].props.onChange({ target: { value: '00:00' } });
  tree = renderDay(); times = timeInputs(tree);
  times[2].props.onChange({ target: { value: '01:00' } });
  tree = renderDay(); times = timeInputs(tree);
  times[3].props.onChange({ target: { value: '03:00' } });
  tree = renderDay();
  periodSelects(tree)[1].props.onChange({ target: { value: '1' } });
  tree = renderDay();
  assert.equal(countVisible(tree, '实际工作 4 小时；时段之间不排产。'), 1, '两段跨日时段实时合计');
  assert(periodSelects(tree).every(select => select.props.disabled === false), '每段开始日期下拉都可改');

  clickButton(tree, '移除第 1 段');
  tree = renderDay();
  assert.equal(periodSelects(tree).length, 1);
  assert.equal(periodSelects(tree)[0].props.value, 1, '移除跨日首段后新首段保留 day_offset === 1，不静默篡改');
  assert.equal(periodSelects(tree)[0].props.disabled, false, '删掉首段后新首段的开始日期下拉保持可改');
  assert.equal(countVisible(tree, firstDayOffsetMessage), 0, '本机不判首段规则');

  answerDay(firstDayOffsetMessage);
  focused = null;
  tree = await submitDay();
  assert.equal(JSON.stringify(daySubmitted.at(-1)), JSON.stringify([{ start: '01:00', end: '03:00', day_offset: 1 }]), '次日首段原样送服务端准入');
  assertPeriodsClaimed(tree, firstDayOffsetMessage, 'CalendarDayDialog 首段规则');
  await dayPage.settle();
  tree = renderDay();
  assert.deepEqual(focusedControl(), ['select', '工作时段第 1 段开始日期'], '聚焦直指首段开始日期下拉');

  periodSelects(tree)[0].props.onChange({ target: { value: '0' } });
  tree = renderDay();
  assert.equal(fieldAlerts(tree).length, 0, '改回当天后上一次拒绝随草稿修改清除');
  assert.equal(periodSelects(tree)[0].props.value, 0);
  assert.equal(periodSelects(tree)[0].props.disabled, false, '改回当天后开始日期下拉不重新锁死');
  assert.equal(periodSelects(tree)[0].props['aria-invalid'], undefined);
  assert.equal(countVisible(tree, '实际工作 2 小时；时段之间不排产。'), 1, '纠正后实时合计');
  answerDay(null);
  focused = null;
  tree = await submitDay();
  await dayPage.settle();
  tree = renderDay();
  assert.equal(JSON.stringify(daySubmitted.at(-1)), JSON.stringify([{ start: '01:00', end: '03:00', day_offset: 0 }]), '纠正后再保存照常送出');
  assert.equal(fieldAlerts(tree).length, 0, '确收后没有时段错误');
  assert.equal(focused, null, '确收不再抢焦点');
  assert.equal(findButton(tree, '保存配置'), undefined, '确收后不再提供保存');
  assert(findButton(tree, '关闭'), '确收后窗口只留关闭');
  assert(periodControls(tree).length === 3 && periodControls(tree).every(node => node.props.disabled === true), '确收后时段不能再改');
  dayPage.unmount();

  // 节假日转工作日且时段全部移除：这是明确的零工时工作日，只提醒不拦，保存照常送出空时段。
  // 同时把效率填成 0：后端按 fields.eff 回 422，错误标在效率上，零工时提醒照旧。
  const daySent = [];
  dayCmd = makeCommand({
    async submit(...args) { daySent.push(args[4]); dayCmd = { ...dayCmd, phase: 'rejected', error: serverFieldRejection('fields.eff', effMessage) }; }
  });
  const zeroDayPage = mount(DayHost, dayProps()), renderZeroDay = () => zeroDayPage.render(dayProps());
  tree = renderZeroDay();
  clickButton(tree, '工作日'); tree = renderZeroDay();
  while (findButton(tree, '移除第 1 段')) {
    findButton(tree, '移除第 1 段').props.onClick({ currentTarget: {} });
    tree = renderZeroDay();
  }
  assert.equal(notes(tree).length, 1, '空时段工作日显示零工时提醒');
  // 明确清空的时段来回切换后仍为空：点休息日再点工作日只换类型，不碰时段草稿。
  segment(tree, '休息日').props.onClick(); tree = renderZeroDay();
  segment(tree, '工作日').props.onClick(); tree = renderZeroDay();
  effInput(tree).props.onChange({ target: { value: '0' } });
  tree = renderZeroDay();
  await nodes(tree).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  tree = renderZeroDay();
  assert.equal(JSON.stringify(daySent.map(input => [input.fields.periods, input.fields.eff, input.fields.allowNormal, input.fields.allowUrgent])),
    JSON.stringify([[[], 0, 'yes', 'yes']]), 'CalendarDayDialog 明确清空的时段来回切换后仍送空时段，休息日首次改工作日两类都可排');
  assert.equal(notes(tree).length, 1, '被拒后零工时提醒仍在');
  assert.equal(fieldAlerts(tree).length, 0, '空时段不是错误，时段处不标红');
  assertEffError(tree, 'CalendarDayDialog');
  focused = null;
  await zeroDayPage.settle();
  assert.deepEqual(focusedControl(), ['input', '效率（%）'], '效率 422 聚焦效率输入框');
  zeroDayPage.unmount();

  // 1b. CalendarDayDialog 休息态与现状区：编辑类型取登记的类型，休息态不显示上班安排；
  // 保存完成且宿主回读成功后，上方现状区换成最新的这一天。
  {
    const policyLine = tree => ['单独设置 · 可排产', '单独设置 · 不排产'].filter(text => visible(tree).includes(text));
    let hostMonth = { data: { days: [importedHoliday] } }, hostSettlement = idleSettlement, sent = [];
    let cmd = makeCommand({ async submit(...args) { sent.push(args[4]); } });
    const Host = props => context.React.createElement(w.CalendarDayDialog, { ...props, basis: w.writeBasis.useWriteBasis(props.command.ledger, hostMonth) });
    let day = importedHoliday;
    const props = () => ({ day, command: cmd, onClose() {}, settlement: hostSettlement });
    let page = mount(Host, props()), again = () => page.render(props());
    let view = again();
    assert.deepEqual(policyLine(view), ['单独设置 · 可排产'], '现状区按实际可排性显示文件导入的假期带工时');
    assert.equal(timeInputs(view).length + numberInputs(view).length, 0, '登记为假期的一天按休息日打开，不露出时段和效率');
    assert(visible(view).includes('保存时这一天已登记的安排不变（见上方）。'), '原样保存休息日的说明');
    await nodes(view).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
    segment(again(), '工作日').props.onClick(); view = again();
    assert.equal(timeInputs(view).length, 2, '改成工作日才显示它自己登记的时段');
    timeInputs(view)[1].props.onChange({ target: { value: '13:00' } }); view = again();
    await nodes(view).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
    assert.equal(JSON.stringify(sent.map(input => input.fields)), JSON.stringify([{}, { type: 'work', periods: [{ start: '09:00', end: '13:00', day_offset: 0 }] }]),
      '仍选休息实发空字段；改时段时类型一起改成工作日');
    page.unmount();

    // 可排 8 小时的工作日改成休息并保存：编辑期间现状区是开窗时那一行；完成并成功回读后显示最新的这一天。
    const workDay = { ...urgentOnlyDay, fields: { ...urgentOnlyDay.fields, allowNormal: 'yes' } };
    const restLatest = { ...workDay,
      fields: { type: 'rest', hours: 0, eff: 100, allowNormal: 'no', allowUrgent: 'no', note: null, periods: [] },
      effective: { is_working: false, window_start: '2026-10-01T00:00:00', window_end: '2026-10-01T00:00:00', periods: [] } };
    day = workDay; hostMonth = { data: { days: [workDay] } }; sent = [];
    cmd = makeCommand({ async submit(...args) { sent.push(args[4]); cmd = { ...cmd, phase: 'done', result: { result: 'committed', receipt_ref: 'r'.repeat(32) } }; } });
    page = mount(Host, props()); view = again();
    segment(view, '休息日').props.onClick(); view = again();
    assert(visible(view).includes('保存后这一天将清除工作时段，普通件和急件都不可排。'), '工作日改休息的保存说明');
    await nodes(view).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
    assert.equal(JSON.stringify(sent.map(input => input.fields)), JSON.stringify([{ type: 'rest', periods: [] }]));
    hostSettlement = { ...idleSettlement, loading: true }; view = again();
    assert.deepEqual(policyLine(view), ['单独设置 · 可排产'], '回读完成前现状区仍是开窗时那一行');
    hostMonth = { data: { days: [restLatest] } }; hostSettlement = { ...idleSettlement, done: true }; view = again();
    assert(visible(view).includes('已刷新，显示最新工作日历。'));
    assert.deepEqual(policyLine(view), ['单独设置 · 不排产'], '保存完成并回读成功后现状区显示最新的这一天');
    page.unmount();
  }

  // 2. CalendarRangeDialog：日期错误随改日期结束；漏填起止的时段原样送预检，服务端 fields.periods 的 422 由时段组整组认领、只出现 1 次；
  // 零工时照常预检，效率 422 标在效率上。网络应答（rangeAnswer）按后端准入回字段错误。
  const rangePreviews = [], rangeCmd = makeCommand();
  let rangeAnswer = () => json(fieldRejection('fields.periods', incompleteMessage), 422);
  routes['POST /api/workbench/v1/calendar/range/preview'] = call => { rangePreviews.push(call.body.input); return rangeAnswer(); };
  const rangeProps = () => ({ month: { year: 2026, month: 10 }, defaultPeriods: factoryDefault, command: rangeCmd,
    onClose() {}, settlement: idleSettlement });
  const rangePage = mount(w.CalendarRangeDialog, rangeProps()), renderRange = () => rangePage.render(rangeProps());
  tree = renderRange();
  // 开始日期放到结束日期之后点预览，得到日期错误；点「当前整月」，两端日期恢复整月，旧的日期错误一起结束。
  const dateInputs = tree => nodes(tree).filter(node => node.type === 'input' && node.props.type === 'date');
  const reversedMessage = '结束日期不能早于开始日期。';
  dateInputs(tree)[0].props.onChange({ target: { value: '2026-10-20' } });
  tree = renderRange();
  dateInputs(tree)[1].props.onChange({ target: { value: '2026-10-05' } });
  tree = renderRange();
  await nodes(tree).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  tree = renderRange();
  assert.equal(countVisible(tree, reversedMessage), 1, '日期倒置后预览提示结束日期不能早于开始日期');
  assert.equal(dateInputs(tree)[1].props['aria-invalid'], true, '结束日期标红');
  clickButton(tree, '当前整月');
  tree = renderRange();
  assert.deepEqual(dateInputs(tree).map(input => input.props.value), ['2026-10-01', '2026-10-31'], '「当前整月」恢复整月起止日期');
  assert.equal(countVisible(tree, reversedMessage), 0, '「当前整月」纠正日期时旧的日期错误一起结束');
  assert(dateInputs(tree).every(input => input.props['aria-invalid'] === undefined), '纠正后两个日期都不再标红');
  assert.equal(rangePreviews.length, 0, '日期倒置在本机就拦下，没有发出预检');
  findButton(tree, '新增工作时段').props.onClick({ currentTarget: {} });
  tree = renderRange();
  assert.equal(countVisible(tree, '实际工作 8 小时；时段之间不排产。'), 1, '起止没填齐的一段不计入实时合计');
  focused = null;
  await nodes(tree).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  tree = renderRange();
  assert.equal(JSON.stringify(rangePreviews.at(-1).fields.periods), JSON.stringify([...factoryDefault, { start: '', end: '', day_offset: 0 }]),
    '漏填起止的时段原样送预检，由后端准入');
  assertPeriodsClaimed(tree, incompleteMessage, 'CalendarRangeDialog');
  await rangePage.settle();
  assert.deepEqual(focusedControl(), ['select', '工作时段第 1 段开始日期'], 'CalendarRangeDialog 收到时段 422 后聚焦时段组第一项');
  rangeAnswer = () => json(fieldRejection('fields.eff', effMessage), 422);

  // 清空全部时段：零工时提醒显示，预检照常送出空时段；同时把效率填成 0，后端按 fields.eff 回 422。
  while (findButton(tree, '移除第 1 段')) {
    findButton(tree, '移除第 1 段').props.onClick({ currentTarget: {} });
    tree = renderRange();
  }
  assert.equal(notes(tree).length, 1, '批量维护清空时段时显示零工时提醒');
  segment(tree, '休息日').props.onClick(); tree = renderRange();
  segment(tree, '工作日').props.onClick(); tree = renderRange();
  effInput(tree).props.onChange({ target: { value: '0' } });
  tree = renderRange();
  await nodes(tree).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  tree = renderRange();
  assert.equal(JSON.stringify([rangePreviews.at(-1).fields.periods, rangePreviews.at(-1).fields.eff]), JSON.stringify([[], 0]),
    'CalendarRangeDialog 明确清空的时段来回切换后仍送空时段预检');
  assert.equal(notes(tree).length, 1, '被拒后零工时提醒仍在');
  assert.equal(fieldAlerts(tree).length, 0, '空时段不是错误，时段处不标红');
  assertEffError(tree, 'CalendarRangeDialog');
  // 范围设休：没有现状区，直接写明落库结果（与单日“保留已登记安排”不同）；时段和效率不显示。
  // 设休不送效率，服务端不会再回效率错误；这次预检遇上的是任何预检都可能碰到的名额已满。
  rangeAnswer = () => json(failure('preview_capacity', '待确认的日历变更太多，这次没有算出变更内容。请先完成或关掉已有的变更，再点「预览变更」。',
    { retryable: true }), 503);
  segment(tree, '休息日').props.onClick(); tree = renderRange();
  assert(visible(tree).includes('所选日期将清除工作时段，普通件和急件都不可排。'), '范围设休直接写明落库结果');
  assert.equal(timeInputs(tree).length + numberInputs(tree).length, 0, '范围设休不显示时段和效率');
  await nodes(tree).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  tree = renderRange();
  assert.equal(JSON.stringify(rangePreviews.at(-1).fields), JSON.stringify({ type: 'rest', periods: [] }), '范围设休送空时段');
  rangePage.unmount();

  // 3. OperatorCalendarPanel：月历网格偏移、零工时显示与提醒、时段原样保存与服务端时段 422 整组认领并聚焦、零工时照常保存与服务端效率 422、休息态卸载上班安排。
  // 个人日历按当前月份读取：网络层按请求的年月回整月（operatorMonthData）。
  const panelMonth = '2026-10', panelDate = panelMonth + '-05';
  routes['GET /api/workbench/v1/entities/operator/' + ref + '/calendar/month'] = call => envelope(operatorMonthData(Number(call.query.year), Number(call.query.month)));
  let opCmd = makeCommand();
  const panelProps = () => ({ entity: { ref, business_code: 'OP-1' }, command: opCmd, onClose() {}, reloadList: async () => {},
    Feedback: w.ResourceForms.Feedback });
  // 面板读「本月」：挂载时把本机日期定在 2026-10-15。2026 年 10 月 1 日是周四，周一开头的月历首行先空 3 格。
  const RealDate = context.Date;
  context.Date = class extends RealDate { constructor(...args) { super(...(args.length ? args : [2026, 9, 15, 12])); } };
  const panelPage = mount(w.OperatorCalendarPanel, panelProps()), renderPanel = () => panelPage.render(panelProps());
  context.Date = RealDate;
  tree = await panelPage.settle();
  const cells = nodes(nodes(tree).find(node => node.props && node.props.className === 'cal-grid')).filter(node => /\bcal-cell\b/.test(node.props && node.props.className || ''));
  const dayCell = date => cells.find(node => node.props['data-operator-calendar-date'] === date);
  assert.deepEqual(cells.slice(0, 4).map(node => node.props['data-operator-calendar-date'] || node.props.className), ['cal-cell empty', 'cal-cell empty', 'cal-cell empty', panelMonth + '-01'],
    '月初按周几补空格：周四开头的月份先空 3 格');
  assert.deepEqual(cells.filter(node => node.type === 'button').map(node => node.props['data-operator-calendar-date']),
    Array.from({ length: 31 }, (_, index) => panelMonth + '-' + String(index + 1).padStart(2, '0')), '整月日期按顺序各占一格');
  assert.equal(cells.length, 35, '末尾补满最后一周');
  assert.deepEqual(['05', '06', '07'].map(day => [dayCell(panelMonth + '-' + day).props.className.split(' ')[1], dayCell(panelMonth + '-' + day).props['aria-label'].split(' ').slice(1).join(' ')]),
    [['none', '未单独设置 按默认安排'], ['rest', '已单独设置 休息'], ['cfg', '已单独设置 ' + w.APSCalendarContract.periodsText(defaults)]], '零工时的上班日在月历上显示休息');
  assert(visible(tree).replace(/\s+/g, '').includes('本月单独设置了2天，其中上班1天。'));
  await dayCell(panelMonth + '-06').props.onClick();
  tree = renderPanel();
  assert.equal(timeInputs(tree).length, 0); assert.equal(notes(tree).length, 1, '打开零工时的上班日即提醒');
  await nodes(tree).find(node => node.props && node.props['data-operator-calendar-date'] === panelDate).props.onClick();
  tree = renderPanel();
  assert.equal(timeInputs(tree).length, 4, '没单独设置的一天默认带两段工作时段');
  assert.equal(notes(tree).length, 0, '有工作时段不提醒');

  // 改成重叠时段并点「保存这一天」：本机不拦，时段原样送出；服务端 fields.periods 的 422 由时段组整组认领、只出现 1 次并聚焦，草稿保留。
  times = timeInputs(tree);
  times[2].props.onChange({ target: { value: '11:00' } });
  tree = renderPanel();
  assert.equal(countVisible(tree, overlapMessage), 0, '本机不判时段重叠');
  const opOverlapSent = [];
  Object.assign(opCmd, {
    async submit(...args) { opOverlapSent.push(args[4].fields.periods); Object.assign(opCmd, { phase: 'rejected', error: serverFieldRejection('fields.periods', overlapMessage) }); }
  });
  focused = null;
  await findButton(tree, '保存这一天').props.onClick({ currentTarget: {} });
  renderPanel();
  await panelPage.settle();
  tree = renderPanel();
  assert.equal(JSON.stringify(opOverlapSent), JSON.stringify([[defaults[0], { start: '11:00', end: '17:30', day_offset: 0 }]]), '重叠时段原样送服务端准入');
  assertPeriodsClaimed(tree, overlapMessage, 'OperatorCalendarPanel');
  assert.deepEqual(focusedControl(), ['select', '工作时段第 1 段开始日期'], 'OperatorCalendarPanel 收到时段 422 后聚焦时段组第一项');
  assert.deepEqual(timeInputs(tree).map(input => input.props.value), ['08:30', '11:50', '11:00', '17:30'], '被拒后草稿原样保留');

  // 移除全部时段：零工时提醒显示且不拦保存，保存照常送出空时段；同时把效率填成 0，后端按 fields.eff 回 422。
  while (findButton(tree, '移除第 1 段')) {
    findButton(tree, '移除第 1 段').props.onClick({ currentTarget: {} });
    tree = renderPanel();
  }
  assert.equal(notes(tree).length, 1, '上班但工作时段全部移除时提醒');
  assert.equal(findButton(tree, '保存这一天').props.disabled, false, '提醒不拦保存');
  const opSent = [];
  opCmd = makeCommand({
    async submit(...args) { opSent.push(args[4]); opCmd = { ...opCmd, phase: 'rejected', error: serverFieldRejection('fields.eff', effMessage) }; }
  });
  tree = renderPanel();
  effInput(tree).props.onChange({ target: { value: '0' } });
  tree = renderPanel();
  await findButton(tree, '保存这一天').props.onClick({ currentTarget: {} });
  tree = renderPanel();
  assert.equal(JSON.stringify(opSent.map(input => [input.fields.periods, input.fields.eff])), JSON.stringify([[[], 0]]),
    'OperatorCalendarPanel 零工时工作日照常送出空时段');
  assert.equal(notes(tree).length, 1, '被拒后零工时提醒仍在');
  assert.equal(fieldAlerts(tree).length, 0, '空时段不是错误，时段处不标红');
  assertEffError(tree, 'OperatorCalendarPanel');

  // 切换到「休息」：工作时段、效率、两项许可都不显示（休息不保存效率）。
  assert.equal(effInput(tree).props['aria-required'], true);
  assert.equal(effInput(tree).props.disabled, false);
  // 月历格子里零工时的一天也显示「休息」，这里点的是编辑区的上班/休息切换。
  nodes(tree).find(node => node.type === 'button' && visible(node) === '休息').props.onClick();
  opCmd = makeCommand();
  tree = renderPanel();
  assert.equal(notes(tree).length, 0, '休息不提醒');
  assert.equal(effInput(tree), undefined, '个人日历切到休息时不显示效率');
  assert.equal(segment(tree, '不可以'), undefined, '个人日历切到休息时不显示两项许可');

  // 3b. OperatorCalendarPanel 按日期范围维护：默认上班带默认时段且两项许可均为可以；空时段不拦预检；全新增可确认，全不变禁用确认；切休息卸载时段。
  opCmd = makeCommand();
  tree = renderPanel();
  const rangeRequests = [];
  let nextRangeResponse = input => envelope({
    operator_ref: ref, range: input, counts: { selected: 2, changed: 2 },
    days: [
      { date: panelMonth + '-03', result: 'new', before: { date: panelMonth + '-03', explicit: false, calendar_ref: null, periods: null, day_type: null, efficiency: null, allow_normal: null, allow_urgent: null, remark: null },
        after: { date: panelMonth + '-03', explicit: true, calendar_ref: null, periods: input.fields.periods, day_type: 'workday', efficiency: 1, allow_normal: input.fields.allowNormal, allow_urgent: input.fields.allowUrgent, remark: null } },
      { date: panelMonth + '-04', result: 'update', before: { date: panelMonth + '-04', explicit: true, calendar_ref: 'c'.repeat(48), periods: [], day_type: 'holiday', efficiency: 1, allow_normal: 'no', allow_urgent: 'no', remark: '旧备注' },
        after: { date: panelMonth + '-04', explicit: true, calendar_ref: 'c'.repeat(48), periods: input.fields.periods, day_type: 'workday', efficiency: 1, allow_normal: input.fields.allowNormal, allow_urgent: input.fields.allowUrgent, remark: '旧备注' } },
    ],
    write_context: { write_token: 'range-tok', expires_at: '2026-10-20T10:00:00', capabilities: { 'operator.calendar_range': true }, blocked_reasons: [] }
  });
  routes['POST /api/workbench/v1/entities/operator/' + ref + '/calendar/range-preview'] = call => {
    rangeRequests.push(call.body.input);
    return nextRangeResponse(call.body.input);
  };
  findButton(tree, '按日期范围维护').props.onClick({ currentTarget: {} });
  tree = await panelPage.settle();
  assert.equal(timeInputs(tree).length, 4, '范围维护默认带月读的默认工作时段');
  while (findButton(tree, '移除第 1 段')) {
    findButton(tree, '移除第 1 段').props.onClick({ currentTarget: {} });
    tree = renderPanel();
  }
  assert.equal(notes(tree).length, 1, '范围设置上班且时段清空时显示零工时提醒');
  await findButton(tree, '预检要设置的日期').props.onClick({ currentTarget: {} });
  tree = await panelPage.settle();
  assert.equal(rangeRequests.length, 1, '零工时提醒不拦范围预检');
  assert.equal(JSON.stringify(rangeRequests[0].fields), JSON.stringify({ type: 'work', allowNormal: 'yes', allowUrgent: 'yes', eff: 100, periods: [] }),
    '范围设置上班显式送两项许可与空时段，未勾选替换备注不带 note');
  const confirmSetBtn = findButton(tree, '确认设置 2 天');
  assert(confirmSetBtn && confirmSetBtn.props.disabled === false, '范围设置命中新增日期时确认按钮可用');
  const previewText = visible(tree);
  assert(previewText.includes('普通件允许') && previewText.includes('急件允许') && previewText.includes('备注：旧备注'),
    '范围预检逐日展示登记的两项许可与保留备注');
  assert.equal(previewText.split('这一天排不了产').length - 1, 2, '范围设置成零工时上班：确认后两天都写明排不了产');
  // 全部不变时禁用确认按钮并给原因。
  nextRangeResponse = input => envelope({
    operator_ref: ref, range: input, counts: { selected: 1, changed: 0 },
    days: [{ date: panelMonth + '-03', result: 'unchanged',
      before: { date: panelMonth + '-03', explicit: true, calendar_ref: 'c'.repeat(48), periods: [], day_type: 'workday', efficiency: 1, allow_normal: 'yes', allow_urgent: 'yes', remark: null },
      after: { date: panelMonth + '-03', explicit: true, calendar_ref: 'c'.repeat(48), periods: [], day_type: 'workday', efficiency: 1, allow_normal: 'yes', allow_urgent: 'yes', remark: null } }],
    write_context: { write_token: 'range-tok-2', expires_at: '2026-10-20T10:00:00', capabilities: { 'operator.calendar_range': true }, blocked_reasons: [] }
  });
  await findButton(tree, '预检要设置的日期').props.onClick({ currentTarget: {} });
  tree = await panelPage.settle();
  assert.equal(findButton(tree, '确认设置 0 天').props.disabled, true, '范围预检无改动日期时禁用确认按钮');
  // 勾选替换备注并切休息：不显示时段和效率、发 note: null 与 rest 许可。
  nodes(tree).find(node => node.type === 'input' && node.props.type === 'checkbox').props.onChange({ target: { checked: true } });
  tree = renderPanel();
  findButton(tree, '休息').props.onClick({ currentTarget: {} });
  tree = renderPanel();
  assert.equal(notes(tree).length, 0, '范围切休息不显示零工时提醒');
  assert.equal(effInput(tree), undefined, '范围切休息不显示效率');
  await findButton(tree, '预检要设置的日期').props.onClick({ currentTarget: {} });
  tree = await panelPage.settle();
  assert.equal(JSON.stringify(rangeRequests[2].fields), JSON.stringify({ type: 'rest', allowNormal: 'no', allowUrgent: 'no', periods: [], note: null }),
    '勾选替换备注且留空时显式发送 note: null');
  panelPage.unmount();

  // 3c. OperatorCalendarPanel 范围设置只按目标月份一次成功的月读初始化；工作 / 休息来回切换保留上一次的工作时段草稿。
  // 月读失败时进入范围维护，刷新本月读到后才按读到的默认时段设置；翻月等新月读到再用新月的默认时段，读到之前只能清除。
  // 单日与范围里，明确清空时段的上班日点休息再点上班仍是空时段；原本是休息日第一次改上班才给默认时段，
  // 同一时机允许普通件、允许急件都给「可以」，之后手动改成「不可以」的，休息 / 上班来回切换照样保留。
  {
    const novemberDefaults = [{ start: '07:00', end: '15:00', day_offset: 0 }];
    // 第 8 天单独设成休息；十月读到两段默认时段、可翻到十一月，十一月读到另一套默认时段。
    const monthOf = (year, month, periods, adjacent) => {
      const data = operatorMonthData(year, month);
      const days = data.days.map(day => day.day === 8
        ? { ...day, default_periods: periods, explicit: true, calendar_ref: 'f'.repeat(48), periods: [], day_type: 'holiday', efficiency: 1, allow_normal: 'no', allow_urgent: 'no', remark: null }
        : { ...day, default_periods: periods });
      return { ...data, days, ...adjacent };
    };
    const october = monthOf(2026, 10, defaults, { next_month: { year: 2026, month: 11 } });
    const november = monthOf(2026, 11, novemberDefaults, { previous_month: { year: 2026, month: 10 } });
    const monthFailure = () => json(failure('storage_failure', '个人日历读取失败，请重试。', { retryable: true }), 503);
    let monthAnswer = monthFailure;
    routes['GET /api/workbench/v1/entities/operator/' + ref + '/calendar/month'] = call => monthAnswer(call);
    const rangeSent = [], daySent = [];
    routes['POST /api/workbench/v1/entities/operator/' + ref + '/calendar/range-preview'] = call => {
      rangeSent.push(call.body.input);
      return envelope({ operator_ref: ref, range: call.body.input, counts: { selected: 0, changed: 0 }, days: [],
        write_context: { write_token: 'range-tok-3', expires_at: '2026-10-20T10:00:00', capabilities: { 'operator.calendar_range': true }, blocked_reasons: [] } });
    };
    const rangeCmd = makeCommand({ async submit(...args) { daySent.push(args[4]); } });
    const rangeProps = () => ({ entity: { ref, business_code: 'OP-1' }, command: rangeCmd, onClose() {}, reloadList: async () => {},
      Feedback: w.ResourceForms.Feedback });
    context.Date = class extends RealDate { constructor(...args) { super(...(args.length ? args : [2026, 9, 15, 12])); } };
    const rangePanel = mount(w.OperatorCalendarPanel, rangeProps()), rerender = () => rangePanel.render(rangeProps());
    context.Date = RealDate;
    const ariaButton = (tree, label) => nodes(tree).find(node => node.type === 'button' && node.props['aria-label'] === label);
    const previewSet = async () => { await findButton(tree, '预检要设置的日期').props.onClick({ currentTarget: {} }); tree = await rangePanel.settle(); return rangeSent.at(-1); };
    tree = await rangePanel.settle();
    assert(visible(tree).includes('个人日历读取失败'), '十月月读失败');
    // 月读失败时进入范围维护；刷新本月读到后，设置这些日期按这次读到的两段默认时段预检。
    findButton(tree, '按日期范围维护').props.onClick({ currentTarget: {} });
    tree = await rangePanel.settle();
    monthAnswer = () => envelope(october);
    ariaButton(tree, '刷新本月').props.onClick({ currentTarget: {} });
    tree = await rangePanel.settle();
    assert.equal(JSON.stringify((await previewSet()).fields.periods), JSON.stringify(defaults), '读到默认时段后，范围设置按读到的时段预检，不送空时段');
    // 翻到十一月，新月还没读到：不能按日期范围设置，给出中文原因；清除单独设置照常预检。
    monthAnswer = monthFailure;
    await ariaButton(tree, '下一月').props.onClick({ currentTarget: {} });
    tree = await rangePanel.settle();
    assert.equal(timeInputs(tree).length, 0, '新月没读到时不显示设置用的时段');
    const blockedSet = findButton(tree, '预检要设置的日期');
    assert.equal(blockedSet.props.disabled, true, '新月没读到时不能预检范围设置');
    assert(visible(tree).includes('还没读到这个月的默认工作时段'), '说明为什么不能设置');
    findButton(tree, '清除单独设置，恢复默认').props.onClick({ currentTarget: {} });
    tree = rerender();
    await findButton(tree, '预检要清除的日期').props.onClick({ currentTarget: {} });
    tree = await rangePanel.settle();
    assert.equal(JSON.stringify(rangeSent.at(-1)), JSON.stringify({ start_date: '2026-11-01', end_date: '2026-11-30', scope: 'all', operation: 'delete' }),
      '范围清除只凭日期独立预检');
    // 十一月读到后，设置这些日期用十一月的默认时段，不沿用十月的。
    findButton(tree, '设置这些日期').props.onClick({ currentTarget: {} });
    monthAnswer = () => envelope(november);
    tree = rerender();
    ariaButton(tree, '刷新本月').props.onClick({ currentTarget: {} });
    tree = await rangePanel.settle();
    assert.equal(JSON.stringify((await previewSet()).fields.periods), JSON.stringify(novemberDefaults), '翻月后按新月读到的默认时段设置');
    // 范围里清空时段、点休息再点上班：仍是用户明确的空时段。
    while (findButton(tree, '移除第 1 段')) {
      findButton(tree, '移除第 1 段').props.onClick({ currentTarget: {} });
      tree = rerender();
    }
    segment(tree, '休息').props.onClick(); tree = rerender();
    segment(tree, '上班').props.onClick(); tree = rerender();
    assert.equal(JSON.stringify((await previewSet()).fields.periods), '[]', '范围设置休息、上班往返后保留明确的空时段');
    // 单日：明确零工时的上班日点休息再点上班，保存仍是空时段；原本休息的一天第一次改上班给默认时段。
    findButton(tree, '返回按天维护').props.onClick({ currentTarget: {} });
    tree = await rangePanel.settle();
    const cell = date => nodes(tree).find(node => node.props && node.props['data-operator-calendar-date'] === date);
    await cell('2026-11-06').props.onClick(); tree = rerender();
    segment(tree, '休息').props.onClick(); tree = rerender();
    segment(tree, '上班').props.onClick(); tree = rerender();
    await findButton(tree, '保存这一天').props.onClick({ currentTarget: {} });
    await cell('2026-11-08').props.onClick(); tree = rerender();
    segment(tree, '上班').props.onClick(); tree = rerender();
    await findButton(tree, '保存这一天').props.onClick({ currentTarget: {} });
    segment(tree, '不可以').props.onClick(); tree = rerender();
    segment(tree, '休息').props.onClick(); tree = rerender();
    segment(tree, '上班').props.onClick(); tree = rerender();
    await findButton(tree, '保存这一天').props.onClick({ currentTarget: {} });
    assert.equal(JSON.stringify(daySent.map(input => [input.fields.periods, input.fields.allowNormal, input.fields.allowUrgent])),
      JSON.stringify([[[], 'yes', 'yes'], [novemberDefaults, 'yes', 'yes'], [novemberDefaults, 'no', 'yes']]),
      '零工时上班日往返后仍送空时段；休息日首次改上班送默认时段且两类都可以；手动改的不可以往返后保留');
    rangePanel.unmount();
  }

  // 4. CalendarDefaultsDialog：本机不判时段规则（含至少一段），保存原样送出；后端 422 periods 报错由时段组整组认领、唯一呈现并聚焦，
  // 草稿保留、改一下即清掉这次拒绝；读取错误独立保留。默认工作时间由网络层回信封；弹窗读取后在 effect 里用读到的时段初始化表单。
  let defaultsAnswer = () => envelope({ periods: factoryDefault, hours: 8, write_context: calendarWriteContext });
  routes['GET /api/workbench/v1/calendar/defaults'] = () => defaultsAnswer();
  const defaultsSent = [];
  // 下一次保存时服务端回的 periods 字段错误；改草稿时命令会话清掉上一次拒绝。
  const answerDefaults = message => Object.assign(defaultsCmd, {
    async submit(...args) { defaultsSent.push(args[4].periods); Object.assign(defaultsCmd, { phase: 'rejected', error: serverFieldRejection('periods', message) }); },
    clearRejection() { const rejected = defaultsCmd.phase === 'rejected'; Object.assign(defaultsCmd, { phase: 'idle', error: null }); return rejected; }
  });
  let defaultsCmd = makeCommand();
  const defaultsProps = () => ({ command: defaultsCmd, onClose() {}, settlement: idleSettlement });
  const defaultsPage = mount(w.CalendarDefaultsDialog, defaultsProps()), renderDefaults = () => defaultsPage.render(defaultsProps());
  assert.equal(timeInputs(defaultsPage.tree).length, 0, '读到默认时段之前不显示时段表单');
  tree = await defaultsPage.settle();
  assert.equal(timeInputs(tree).length, 2, '默认工作时间弹窗加载初始时段');
  const serverDefaultMsg = '默认工作时间至少需要一个工作时段。';

  // 删空全部时段点保存：空时段原样送出，后端回「默认工作时间至少需要一个工作时段。」，只出现 1 次且带 role="alert"。
  // 组里一段都没有，唯一能操作的「新增工作时段」标红、关联这条错误并收到聚焦。
  findButton(tree, '移除第 1 段').props.onClick({ currentTarget: {} });
  tree = renderDefaults();
  answerDefaults(serverDefaultMsg);
  focused = null;
  await nodes(tree).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  tree = renderDefaults();
  assert.equal(JSON.stringify(defaultsSent), '[[]]', '空时段原样送服务端准入');
  assert.equal(fieldAlerts(tree).length, 1);
  assert.equal(visible(fieldAlerts(tree)[0]), serverDefaultMsg);
  assert.equal(countVisible(tree, serverDefaultMsg), 1, 'CalendarDefaultsDialog 空时段报错只出现 1 次');
  const addPeriod = findButton(tree, '新增工作时段');
  assert.deepEqual([addPeriod.props['aria-invalid'], addPeriod.props['aria-describedby']], [true, fieldAlerts(tree)[0].props.id],
    '空时段组的「新增工作时段」标红并关联错误正文');
  await defaultsPage.settle();
  tree = renderDefaults();
  assert.deepEqual(focusedControl(), ['button', '新增工作时段'], 'CalendarDefaultsDialog 删空时段被拒后聚焦「新增工作时段」');

  // 新增两段重叠时段点保存：改草稿先清掉上一次拒绝；重叠时段原样送出，后端重叠报错由时段组整组认领、只出现 1 次并聚焦。
  findButton(tree, '新增工作时段').props.onClick({ currentTarget: {} });
  tree = renderDefaults();
  assert.equal(fieldAlerts(tree).length, 0, '改草稿就清掉上一次的服务端拒绝');
  findButton(tree, '新增工作时段').props.onClick({ currentTarget: {} });
  tree = renderDefaults();
  times = timeInputs(tree);
  times[0].props.onChange({ target: { value: '08:00' } });
  tree = renderDefaults(); times = timeInputs(tree);
  times[1].props.onChange({ target: { value: '12:00' } });
  tree = renderDefaults(); times = timeInputs(tree);
  times[2].props.onChange({ target: { value: '11:00' } });
  tree = renderDefaults(); times = timeInputs(tree);
  times[3].props.onChange({ target: { value: '15:00' } });
  tree = renderDefaults();
  assert.equal(countVisible(tree, overlapMessage), 0, '本机不判时段重叠');
  answerDefaults(overlapMessage);
  focused = null;
  await nodes(tree).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  tree = renderDefaults();
  await defaultsPage.settle();
  tree = renderDefaults();
  assert.equal(JSON.stringify(defaultsSent.at(-1)), JSON.stringify(overlapPeriods), '重叠时段原样送服务端准入');
  assertPeriodsClaimed(tree, overlapMessage, 'CalendarDefaultsDialog');
  assert.deepEqual(focusedControl(), ['select', '默认工作时段第 1 段开始日期'], 'CalendarDefaultsDialog 收到时段 422 后聚焦时段组第一项');

  // 改为合法时段后，模拟后端返回 422 periods 错误：由 WorkPeriodFields 内联呈现且不重复。
  times = timeInputs(tree);
  times[2].props.onChange({ target: { value: '13:00' } });
  const submittedAfterLock = [];
  defaultsCmd = makeCommand({
    phase: 'rejected',
    error: serverFieldRejection('periods', serverDefaultMsg),
    async submit(...args) { submittedAfterLock.push(args); },
  });
  tree = renderDefaults();
  assert.equal(fieldAlerts(tree).length, 1);
  assert.equal(visible(fieldAlerts(tree)[0]), serverDefaultMsg);
  assert.equal(countVisible(tree, serverDefaultMsg), 1, 'CalendarDefaultsDialog 后端 422 periods 报错只出现 1 次');

  // 被拒后点「采用最新设置，重新填写」重新读取，这次读取失败：保留原时段表单不提前卸载，读取错误独立完整显示，被拒的 periods 报错也不被吞掉，且旧票锁死禁提交、刷新按钮保持可用。
  const readFailMsg = '默认工作时间读取不完整，请刷新后重试。';
  defaultsAnswer = () => json(failure('calendar_defaults_unavailable', readFailMsg, { retryable: true }), 503);
  clickButton(tree, '采用最新设置，重新填写');
  tree = await defaultsPage.settle();
  assert.equal(timeInputs(tree).length, 4, '重新读取失败时保留原时段表单不提前卸载');
  assert.equal(countVisible(tree, readFailMsg), 1, 'CalendarDefaultsDialog 读取错误独立完整显示');
  assert.equal(countVisible(tree, serverDefaultMsg), 1);
  assert.equal(findButton(tree, '保存默认工作时间').props.disabled, true, '重新读取 503 后旧票锁死保存按钮');
  assert.equal(findButton(tree, '采用最新设置，重新填写').props.disabled, false, '重新读取 503 后仍可继续刷新');
  await nodes(tree).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  assert.equal(submittedAfterLock.length, 0, '重新读取 503 后禁止携带旧 write_token 提交');
  defaultsPage.unmount();

  // 5. 校验共享当前运行时宿主（静态 React + 实时编译 ESM/JSX）同样具备相同的单点归属契约。
  spawnNodeSync([path.join(__dirname, '_support/gantt_current_runtime.cjs')], {
    cwd: root,
    timeout: 15000,
    input: JSON.stringify({
      root,
      program: `
        const APSResourceAPI = h.module('resource-api.js');
        const APSResourceSession = h.module('shared/session/command-session.js');
        const CalendarDayDialog = h.module('CalendarDayDialog.jsx').CalendarDayDialog;
        const WorkPeriodFields = h.module('WorkPeriodFields.jsx').WorkPeriodFields;
        const msg = ${JSON.stringify(effMessage)};
        h.runtime.ReactDOM = { createPortal: el => el };
        h.runtime.localStorage = h.memoryStorage();
        h.runtime.crypto = { getRandomValues: values => { values.fill(1); return values; } };
        // 节假日改工作日、移除全部时段并把效率填 0：空时段是合法的零工时工作日，后端只按 fields.eff 回 422。
        const sent = [];
        h.serve({
          'POST /api/workbench/v1/calendar/upsert': call => { sent.push(call.body.input); return h.route.json({
            ok: false, committed: false,
            error: { code: 'invalid_input', message: msg, fields: [{ path: 'fields.eff', message: msg }], retryable: false, request_ref: '1'.repeat(32) }
          }, 422); }
        });
        const dayDto = {
          date: '2026-10-01', day: 1, weekday: 3, is_weekend: false, is_today: false,
          explicit: true, calendar_ref: 'b'.repeat(48), entity: { ref: 'b'.repeat(48) },
          default_periods: [{ start: '08:00', end: '16:00', day_offset: 0 }],
          write_context: { write_token: 'tok', capabilities: { 'calendar.upsert': true, 'calendar.delete': true }, blocked_reasons: [] },
          fields: { type: 'rest', hours: 0, eff: 100, allowNormal: 'no', allowUrgent: 'no', note: null, periods: [] },
          effective: { is_working: false, window_start: '2026-10-01T00:00:00', window_end: '2026-10-01T00:00:00', periods: [] }
        };
        const { useWriteBasis } = h.module('shared/session/write-basis.js');
        const dayMonth = { data: { days: [dayDto] } };
        function DayHarness() {
          const command = APSResourceSession.useCommand(APSResourceAPI.forNamespace('calendar'));
          return h.runtime.React.createElement(CalendarDayDialog, {
            day: dayDto, basis: useWriteBasis(command.ledger, dayMonth), command, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {} }
          });
        }
        const dayMount = h.mount(DayHarness, {});
        let tree = await dayMount.settle();
        h.walk(tree).find(n => n.type === 'button' && h.text(n) === '工作日').props.onClick({ currentTarget: {}, preventDefault() {} });
        tree = dayMount.update();
        h.walk(tree).find(n => n.type === 'button' && h.text(n).includes('移除第 1 段')).props.onClick({ currentTarget: {}, preventDefault() {} });
        tree = dayMount.update();
        const effOf = root => h.walk(root).find(n => n.type === 'input' && n.props.type === 'number');
        effOf(tree).props.onChange({ target: { value: '0' } });
        tree = dayMount.update();
        await h.walk(tree).find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
        tree = await dayMount.settle();
        assert.strictEqual(JSON.stringify(sent.map(input => [input.fields.periods, input.fields.eff])), JSON.stringify([[[], 0]]));
        const alerts = h.walk(tree).filter(n => n.props && n.props.role === 'alert' && /\\bwb-field-error\\b/.test(n.props.className || ''));
        assert.strictEqual(alerts.length, 0);
        const eff = effOf(tree);
        assert.strictEqual(eff.props['aria-invalid'], true);
        assert.strictEqual(h.text(h.walk(tree).find(n => n.props && n.props.id === eff.props['aria-describedby'])), msg);
        assert.strictEqual(h.text(tree).split(msg).length - 1, 1);
        dayMount.unmount();

        let periods = [
          { start: '22:00', end: '00:00', day_offset: 0 },
          { start: '01:00', end: '03:00', day_offset: 1 }
        ];
        // 时段控件不按序号锁开始日期，也不在本机判首段规则：删掉首段后新首段从次日开始，下拉照常可改；
        // 服务端 fields.periods 的 422 整组标红，改回当天后照常显示合计。
        const selectsOf = root => h.walk(root).filter(n => n.type === 'select');
        let pfTree = h.render(WorkPeriodFields, { value: periods, path: 'fields.periods', disabled: false, onChange: next => { periods = next; } });
        assert.deepStrictEqual(selectsOf(pfTree).map(n => n.props.disabled), [false, false]);
        h.walk(pfTree).find(n => n.type === 'button' && h.text(n).includes('移除第 1 段')).props.onClick({ currentTarget: {} });
        assert.strictEqual(periods.length, 1);
        assert.strictEqual(periods[0].day_offset, 1);
        const offsetMsg = ${JSON.stringify(firstDayOffsetMessage)};
        const offsetErr = h.module('shared/contract/kit.js').failure(offsetMsg, { fields: [{ path: 'fields.periods', message: offsetMsg }] });
        pfTree = h.render(WorkPeriodFields, { value: periods, path: 'fields.periods', disabled: false, onChange: next => { periods = next; } });
        assert(!h.text(pfTree).includes(offsetMsg));
        assert.strictEqual(selectsOf(pfTree)[0].props.disabled, false);
        const invalidPfTree = h.render(WorkPeriodFields, { value: periods, path: 'fields.periods', error: offsetErr, disabled: false, onChange: next => { periods = next; } });
        assert(h.text(invalidPfTree).includes(offsetMsg));
        assert(h.walk(invalidPfTree).filter(n => n.type === 'select' || n.type === 'input').every(n => n.props['aria-invalid'] === true));
        selectsOf(pfTree)[0].props.onChange({ target: { value: '0' } });
        assert.strictEqual(periods[0].day_offset, 0);
        pfTree = h.render(WorkPeriodFields, { value: periods, path: 'fields.periods', disabled: false, onChange: next => { periods = next; } });
        assert(!h.text(pfTree).includes(offsetMsg));
        assert(h.text(pfTree).includes('实际工作 2 小时；时段之间不排产。'));
        assert.strictEqual(selectsOf(pfTree)[0].props.disabled, false);
      `
    })
  }, 'Calendar current runtime contract');

  console.log('calendar zero-hour workday notes and backend-owned period alerts verified across all 4 calendar surfaces');
})().catch(error => { console.error(error); process.exit(1); });
