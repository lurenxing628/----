'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
// 只替换网络应答：请求照样走真实的 BatchAPI / resource-api、APSWorkbenchTransport 与校验。
const { routeFetch, browser, deferred, failure: routeFailure, json } = require('./route_fetch.cjs');
const { createHookHost } = require('../_support/hook_host.cjs');
const root = path.resolve(__dirname, '../..'), app = path.join(root, 'frontend/workbench/app');
const files = ['resource-contract.js', 'shared/session/query.js', 'shared/session/command-session.js', 'WorkbenchScrollShadows.js', 'BatchContract.js', 'BatchTable.jsx', 'BatchWorkspace.jsx'];
const built = compile({
  sources: files.map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })) });
const clone = value => JSON.parse(JSON.stringify(value));
// 宿主还没对这张回执结算时交给保存窗的写后读结算（useWriteSettlement 的空闲态）。
const idleSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true };
const { commandStub } = require('../_support/command_stub.cjs');
const batchRef = 'a'.repeat(48), operationRef = 'b'.repeat(48), partRef = 'c'.repeat(48);
const scope = { page: 1, size: 20, sort: 'business_code', direction: 'asc', column_filters: {} };
// 写入上下文与后端同形（web/routes/workbench/batches.py、write_context.py；能力表 core/services/workbench/batch/projection.py）：
// 列表行只带五项能力与阻断原因、不带写令牌，不发布要看单批点查或工艺模板才判得出的拆批、撤销拆批与更新工序；详情带写令牌和
// 全部八项；新增与批量预检各自只签自己那一项。夹具批次不在当前正式计划里（不需要撤出），是没拆过的主批（没有可撤销的拆批）。
const expiresAt = '2026-10-18T02:15:00';
const notInPlan = { action: 'batch.withdraw', message: '这个批次不在当前正式计划里，不需要撤出。' };
const notSplitCard = { action: 'batch.unsplit_confirm', message: '这个批次不是拆批拆出的分卡或子卡，没有可撤销的拆批。' };
const rowCapabilities = { 'batch.update': true, 'batch.materials_update': true, 'batch.delete': true, 'batch.operation_update': true, 'batch.withdraw': false };
const detailContext = { write_token: 'latest-batch', expires_at: expiresAt, blocked_reasons: [notInPlan, notSplitCard],
  capabilities: { ...rowCapabilities, 'batch.split_confirm': true, 'batch.unsplit_confirm': false, 'batch.sync_confirm': true } };
const createContext = { write_token: 'create-batch', expires_at: expiresAt, capabilities: { 'batch.create': true }, blocked_reasons: [] };
const previewContext = { write_token: 'p'.repeat(32), expires_at: expiresAt, capabilities: { 'batch.bulk_confirm': true }, blocked_reasons: [] };
const full = { ref: batchRef, business_code: 'B001', plan_code: null, label: '试件', status: 'pending', display_ready_status: 'yes',
  fields: { quantity: 10, due_date: null, priority: 'normal', ready_status: 'yes', ready_date: null, remark: null },
  relationships: { part_ref: partRef, part_no: 'P001', part_name: '试件', operation_count: 1, completed_count: 0, gap_count: 0,
    outsourcing_reference_count: 0, execution_reference_count: 0, material_requirement_count: 0 },
  plan_membership: { state: 'not_in_plan', version: 3 }, pinned: false, pin_action: { allowed: true, reason_code: null, reason: '' },
  operations: [{ ref: operationRef, operation_ref: operationRef, business_code: '10', label: '车削', sequence: 10, source: 'internal', execution_state: 'unreported', completed: false,
    setup_hours: 1, unit_hours: 0.2, external_days: null, machine_ref: null, operator_ref: null, supplier_ref: null, op_type_ref: null,
    resources: {}, external_group: null, issues: [] }],
  all_operations_complete: false, issues: [], write_context: detailContext,
  materials: { requirements: [] }, template: { operation_count: 1, diagnostics: [] },
  split_lineage: { tier: 'main', parent: null, children: [] } };
const summary = clone(full); delete summary.operations; delete summary.materials; delete summary.template; delete summary.split_lineage;
summary.write_context = { capabilities: { ...rowCapabilities }, blocked_reasons: [notInPlan] };
const envelope = data => ({ ok: true, schema_version: 1, data, warnings: [],
  meta: { request_ref: '1'.repeat(32), snapshot_ref: 's'.repeat(32), source: 'production', time_basis: 'factory_local', as_of: '2026-10-18T02:00:00' } });
const listPayload = row => envelope({ entities: [row], create_context: clone(createContext),
  page: { number: 1, size: 20, total: 1, pages: 1, sort: [{ field: 'business_code', direction: 'asc' }] } });
function hooks() {
  let cursor = 0; const slots = [], effects = [];
  const same = (a, b) => a && b && a.length === b.length && a.every((value, index) => value === b[index]);
  const useMemo = (fn, deps) => { const index = cursor++; if (!slots[index] || !same(slots[index].deps, deps)) slots[index] = { deps, value: fn() }; return slots[index].value; };
  const useEffect = (fn, deps) => { const index = cursor++, old = slots[index]; if (!old || !same(old.deps, deps)) {
    slots[index] = { deps, cleanup: old && old.cleanup }; effects.push(() => { if (slots[index].cleanup) slots[index].cleanup(); slots[index].cleanup = fn(); });
  } };
  return { React: { createElement: (type, props, ...children) => ({ type, props: { ...props, children } }), Fragment: 'fragment',
    useRef(value) { const index = cursor++; if (!slots[index]) slots[index] = { current: value }; return slots[index]; },
    useState(value) { const index = cursor++; if (!slots[index]) slots[index] = { value: typeof value === 'function' ? value() : value };
      return [slots[index].value, update => { slots[index].value = typeof update === 'function' ? update(slots[index].value) : update; }]; },
    useMemo, useCallback: (fn, deps) => useMemo(() => fn, deps), useEffect, useLayoutEffect: useEffect, useId: () => 'id' },
    render(fn) { cursor = 0; return fn(); }, flush() { while (effects.length) effects.shift()(); },
    unmount() { effects.length = 0; slots.forEach(slot => { if (slot.cleanup) { slot.cleanup(); slot.cleanup = null; } }); } };
}
function environment(routes = {}) {
  const h = hooks();
  const resourceControls = { Button: 'button', Modal: 'modal', ErrorBox: 'error-box', Icon: 'icon', EmptyState: 'empty', Pager: 'pager', Field: 'field' };
  const workbenchFormat = {
    number: String,
    date: value => {
      if (value === null || value === undefined || value === '') return '未知';
      if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) throw new TypeError('日期格式不正确');
      return value;
    },
  };
  const workbenchTerms = { outcomes: { unavailable: '暂不可用' } };
  const workbenchGuards = { useDirtyGuard: () => ({}) };
  const window = {
    __wbStubs: {
      'ResourceControls.jsx': resourceControls,
      'WorkbenchFormat.js': workbenchFormat,
      'WorkbenchTerms.js': workbenchTerms,
      'WorkbenchGuards.js': workbenchGuards,
      'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ consumeEntry() {}, unlockSidebar() {} }) },
    },
  };
  const context = vm.createContext({ window, React: h.React, AbortController, DOMException, TypeError });
  browser(context, routeFetch(routes));
  built.outputs.forEach(file => vm.runInContext(file.code, context, { filename: file.path }));
  const getMod = rel => context.__wbRuntime.getModule(rel);
  return { h, window, context, getMod, resourceControls, workbenchFormat, workbenchTerms, workbenchGuards };
}
function nodes(node) {
  if (!node || typeof node !== 'object') return [];
  return [node, ...(node.props.children || []).flat(Infinity).flatMap(nodes)];
}
const find = (node, type, match = () => true) => nodes(node).find(item => item.type === type && match(item.props));
function text(node) {
  if (Array.isArray(node)) return node.map(text).join('');
  return node && typeof node === 'object' ? text(node.props.children) : node == null || node === false ? '' : String(node);
}
// 网络应答经 Response.json() 解析，要让出一次宏任务才能落到 useQuery。
const turns = async () => { for (let index = 0; index < 8; index++) await Promise.resolve(); await new Promise(resolve => setTimeout(resolve, 0)); };
function overview(routes, initialRow = summary) {
  const env = environment(routes), { BatchTable } = env.getMod('BatchTable.jsx');
  const table = env.h.render(() => BatchTable({ rows: [initialRow], scope, selected: [], setSelected() {} }));
  const child = nodes(table).find(node => typeof node.type === 'function' && node.type.name === 'OperationOverview');
  assert.ok(child, 'Every batch row owns its operation overview');
  env.h.unmount(); const h = hooks(); env.context.React = h.React;
  let row = initialRow, node;
  const render = () => { node = h.render(() => child.type({ row })); return node; };
  return { ...env, h, render, flush: () => h.flush(), setRow(value) { row = value; },
    toggle(open) { node.props.onToggle({ currentTarget: { open } }); return render(); } };
}
async function calendarRefreshContracts() {
  const outputs = compile({
    sources: ['OperatorCalendarPanel.jsx', 'ResourceWorkspace.jsx', 'ResourceCalendar.jsx', 'ResourceLive.jsx']
      .map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })) }).outputs;
  function calendarEnvironment(routes) {
    const env = environment(routes);
    Object.assign(env.resourceControls, { Issues: 'issues', Field: 'field' });
    Object.assign(env.workbenchFormat, { dateTime: String });
    Object.assign(env.workbenchTerms, { personal_calendar: '个人日历', data_as_of: value => value });
    Object.assign(env.workbenchGuards, { confirmLeave: async () => true });
    env.context.__wbRuntime.setStubs({
      'ResourceForms.jsx': { Feedback: 'feedback', SavedNotice: 'saved-notice', savedNotice: (kind, operation, result) => ({ kind, operation, receipt: result.receipt_ref }) },
      'ResourceTables.jsx': {},
      'ResourceRail.jsx': 'resource-rail',
      'CalendarFields.jsx': { Policy: 'calendar-policy' },
      'WorkPeriodFields.jsx': 'period-fields',
      'CalendarDayDialog.jsx': 'calendar-day-dialog', 'CalendarDefaultsDialog.jsx': 'calendar-defaults-dialog', 'CalendarRangeDialog.jsx': 'calendar-range-dialog',
      'CalendarFileActions.jsx': 'calendar-file-actions',
      'CalendarContract.js': {
        path: 'calendar', tag: () => ({ tone: 'rest', text: '休息' }),
        sameWorkdaySchedule: (a, b) => a.type === b.type && (a.type === 'rest' || (JSON.stringify(a.periods) === JSON.stringify(b.periods) && String(a.eff) === String(b.eff) && a.allowNormal === b.allowNormal && a.allowUrgent === b.allowUrgent))
      }
    });
    outputs.forEach(output => vm.runInContext(output.code, env.context, { filename: output.path }));
    return env;
  }
  const stamp = month => String(month.year).padStart(4, '0') + '-' + String(month.month).padStart(2, '0') + '-01';
  const periods = [{ start: '08:00', end: '17:00', day_offset: 0 }];
  // 月读按整月回每一天（web/routes/workbench/operator_calendars.py、calendars.py）：月历网格按 1 号的 weekday 补空格；1 号承载各场景要看的那一天。
  function monthDays(month, first, others) {
    const count = new Date(Date.UTC(month.year, month.month, 0)).getUTCDate();
    return Array.from({ length: count }, (_, index) => {
      const day = index + 1, weekday = (new Date(Date.UTC(month.year, month.month - 1, day)).getUTCDay() + 6) % 7;
      return { date: stamp(month).slice(0, 8) + String(day).padStart(2, '0'), day, weekday, is_weekend: weekday >= 5, is_today: false, ...(day === 1 ? first : others) };
    });
  }
  // 个人日历月读只签单日保存与清除；1 号单独设置成休息（备注 remark），清除后恢复按班次。
  function operatorMonth(month, remark = 'old', explicit = true) {
    const unset = { explicit: false, calendar_ref: null, periods: null, day_type: null, efficiency: null, allow_normal: null, allow_urgent: null, remark: null, default_periods: periods };
    const first = explicit ? { ...unset, explicit: true, calendar_ref: (remark === 'old' ? 'c' : 'd').repeat(48), periods: [], day_type: 'holiday', efficiency: 1, allow_normal: 'no', allow_urgent: 'no', remark } : unset;
    return envelope({ ...month, operator_ref: batchRef, as_of: '2026-10-20T09:00:00', time_basis: 'factory_local', previous_month: null, next_month: null,
      stats: { configured: explicit ? 1 : 0, work_days: 0 }, days: monthDays(month, first, unset),
      write_context: { write_token: 'current', expires_at: '2026-10-20T10:00:00', capabilities: { 'operator.calendar_upsert': true, 'operator.calendar_delete': true }, blocked_reasons: [] } });
  }
  // 全局工作日历月读：每天带自己的写入上下文与填写值 fields（备注 fields.note）。
  function calendarMonth(month, note) {
    const day = { explicit: false, calendar_ref: null, entity: null, default_periods: periods,
      write_context: { write_token: 'day', expires_at: '2026-10-20T10:00:00', capabilities: { 'calendar.upsert': true, 'calendar.delete': true }, blocked_reasons: [] },
      fields: { type: 'work', hours: 9, eff: 100, allowNormal: 'yes', allowUrgent: 'yes', note, periods }, effective: { is_working: true, periods } };
    return envelope({ ...month, as_of: '2026-10-20T09:00:00', time_basis: 'factory_local', previous_month: null, next_month: null, default_periods: periods,
      stats: { work_days: 0, configured: 0, overrides: 0, weekend_rest: 0 }, days: monthDays(month, day, { ...day, fields: { ...day.fields, note: null } }) });
  }
  const askedMonth = call => ({ year: Number(call.query.year), month: Number(call.query.month) });
  for (const action of ['calendar_upsert', 'calendar_delete', 'calendar_range']) {
    const requests = [], submissions = [], rangeInputs = [];
    const env = calendarEnvironment({
      'GET /api/workbench/v1/entities/operator/*/calendar/month': call => {
        const month = askedMonth(call);
        if (!requests.length) { requests.push({ path: call.path, month, signal: call.signal }); return operatorMonth(month); }
        const answer = deferred(); requests.push({ path: call.path, month, signal: call.signal, ...answer }); return answer.promise;
      },
      // 范围设置与清除的能力和令牌只由范围预检签发（operator_calendar_range_preview）；逐日给出结果与前后安排。
      'POST /api/workbench/v1/entities/operator/*/calendar/range-preview': call => rangeInputs.push(call.body.input) &&
        envelope({ operator_ref: batchRef, range: call.body.input, counts: { selected: 1, changed: 1 },
          days: [{ date: call.body.input.start_date, result: 'update',
            before: { date: call.body.input.start_date, explicit: true, calendar_ref: 'c'.repeat(48), periods: [], day_type: 'holiday', efficiency: 1, allow_normal: 'no', allow_urgent: 'no', remark: 'old' },
            after: { date: call.body.input.start_date, explicit: true, calendar_ref: 'c'.repeat(48), periods, day_type: 'workday', efficiency: 1, allow_normal: 'yes', allow_urgent: 'yes', remark: 'old' } }],
          write_context: { write_token: 'range', expires_at: '2026-10-20T10:00:00', capabilities: { 'operator.calendar_range': true }, blocked_reasons: [] } })
    }), { OperatorCalendarPanel } = env.getMod('OperatorCalendarPanel.jsx');
    // 宿主只交出重读人员列表的入口（reloadList）；本面板按确收回执把本月与宿主列表一起重读（写后读结算），都读到才算刷新完。
    let listReads = 0, listFails = 0, closes = 0;
    const command = commandStub({ phase: 'idle', locked: false, isUnconfirmed: () => false, frozen: () => null, runRefresh: fn => fn(), reset: () => true, clearRejection: () => false, submit: (...args) => submissions.push(args) });
    const props = { entity: { ref: batchRef, business_code: 'OP-1' }, command, onClose() { closes++; }, Feedback: 'feedback',
      reloadList: () => { listReads++; if (!listFails) return Promise.resolve(); listFails--; return Promise.reject(new Error('list failed')); } };
    let tree;
    const render = () => { tree = env.h.render(() => OperatorCalendarPanel(props)); env.h.flush(); return tree; };
    const settle = async () => { for (let index = 0; index < 3; index++) { render(); await turns(); } return render(); };
    const editor = () => nodes(tree).find(node => typeof node.type === 'function' && ['DayEditor', 'RangeEditor'].includes(node.type.name));
    const SavedResult = env.getMod('shared/ui/SavedResult.jsx').SavedResult;
    const saved = () => find(tree, SavedResult).props.settlement, refreshed = () => text(tree).includes('已刷新，显示最新个人日历。');
    await settle();
    if (action === 'calendar_range') {
      await find(tree, 'button', props => text(props.children) === '按日期范围维护').props.onClick(); render();
      await editor().props.onPreview(); render();
      // 范围设置默认上班：带上月读给的默认工作时段、效率和显式的两项许可（界面默认都允许）；没勾替换备注就不带备注。
      assert.equal(JSON.stringify(rangeInputs.map(input => [input.scope, input.operation, input.fields])),
        JSON.stringify([['all', 'upsert', { type: 'work', allowNormal: 'yes', allowUrgent: 'yes', eff: 100, periods }]]));
      assert.equal(editor().props.reason, '', '范围设置凭范围预检签的写入上下文放行，月读不签这项能力');
      editor().props.onConfirm();
    } else {
      await nodes(tree).find(node => node.props['data-operator-calendar-date']).props.onClick(); render();
      if (action === 'calendar_delete') { editor().props.onClearing(true); render(); editor().props.onClear(); }
      else { editor().props.setDraft({ ...editor().props.draft, note: 'saved' }); render(); editor().props.onSave(); }
    }
    assert.equal(submissions.length, 1); assert.equal(submissions[0][1], action);
    command.phase = 'done'; command.result = { receipt_ref: action };
    await settle();
    assert.deepEqual([requests.length, listReads], [2, 1], 'A terminal receipt reads the personal month and the host list exactly once: ' + action);
    assert.equal(saved().loading, true); assert(!refreshed(), 'A still-loading month is never announced as refreshed');
    // 写后重读进行中关不掉个人日历：弹窗锁住关闭，底部按钮禁用，弹窗的关闭入口也不关窗。
    const lockedModal = find(tree, 'modal').props;
    assert.equal(lockedModal.locked, true, 'The personal calendar modal is locked while its receipt is being read back: ' + action);
    assert.equal(lockedModal.footer.props.disabled, true, 'The footer close button is disabled while the receipt is being read back: ' + action);
    await lockedModal.onClose(); render();
    assert.equal(closes, 0, 'Closing during the readback does not close the personal calendar: ' + action);
    assert.equal(editor().props.disabled, true); assert(find(tree, 'feedback'));
    if (action === 'calendar_delete') assert.equal(editor().props.clearing, true);
    requests[1].reject(new Error('month failed')); await settle();
    assert(editor(), 'A failed readback preserves the completed editor and receipt');
    assert(saved().error, 'The failed month readback keeps the saved result unsettled'); assert(!refreshed());
    assert.equal(find(tree, 'modal').props.locked, false, 'A failed readback lets the user close the personal calendar again: ' + action);
    assert.equal(editor().props.disabled, true);
    if (action === 'calendar_range') { assert.equal(editor().props.preview.data.counts.changed, 1); assert.equal(editor().props.reason, ''); }
    else { assert.equal(editor().props.saveReason, ''); assert.equal(editor().props.clearReason, ''); }
    // 「刷新保存结果」只重读、不重新提交；宿主列表没读到也算没刷新完。
    listFails = 1; saved().retry(); await settle();
    assert.deepEqual([requests.length, listReads, submissions.length], [3, 2, 1]);
    requests[2].resolve(operatorMonth(requests[2].month, 'fresh', action !== 'calendar_delete')); await settle();
    assert.equal(saved().error.message, 'list failed', 'The host list readback failure keeps the saved result unsettled'); assert(!refreshed());
    saved().retry(); await settle(); assert.deepEqual([requests.length, listReads], [4, 3]);
    requests[3].resolve(operatorMonth(requests[3].month, 'fresh', action !== 'calendar_delete')); await settle();
    assert.equal(saved().done, true); assert(refreshed(), 'Both readbacks landing announces the refreshed personal calendar');
    if (action === 'calendar_delete') assert.equal(editor().props.clearing, true, 'Successful deletion keeps the frozen clearing confirmation');
    assert(!text(tree).includes('这一天已被修改'), 'Completed drafts never show the unsaved-stale warning');
    render(); await turns(); assert.deepEqual([requests.length, listReads], [4, 3], 'The settled receipt is not read again'); env.h.unmount();
  }
  {
    let months = 0, summaries = 0, note = 'old', rootTree, parentTree, calendarTree, calendarProps, monthFails = 0, heldMonth = null;
    const env = calendarEnvironment({
      'GET /api/workbench/v1/resources/summary': () => { summaries++; return envelope({ counts: {} }); },
      'GET /api/workbench/v1/calendar/month': async call => {
        months++;
        if (monthFails) { monthFails--; return json(routeFailure('storage_failure', '工作日历暂时读不到。'), 503); }
        if (heldMonth) await heldMonth.promise;
        return calendarMonth(askedMonth(call), note);
      }
    }), host = env.h, workspace = hooks(), calendar = hooks();
    const { ResourceLive } = env.getMod('ResourceLive.jsx'), { ResourceWorkspace } = env.getMod('ResourceWorkspace.jsx'), { ResourceCalendar } = env.getMod('ResourceCalendar.jsx');
    // 日历命令与真实命令会话一样：关窗 reset() 回到空闲、清掉回执，写后读结算随之取消。
    const idle = commandStub({ phase: 'idle', busy: false, reset: () => true });
    const calendarCommand = commandStub({ phase: 'idle', busy: false, reset() { Object.assign(this, { phase: 'idle', result: null, intent: null }); return true; } });
    const calendarApi = env.getMod('resource-api.js').forNamespace('calendar');
    env.context.__wbRuntime.setStubs({
      'shared/session/command-session.js': { useCommand: api => api === calendarApi ? calendarCommand : idle },
    });
    const now = new Date(), month = { year: now.getFullYear(), month: now.getMonth() + 1 };
    const props = { initialContext: { source: 'production', kind: 'calendar', month: stamp(month).slice(0, 7) } };
    function render() {
      env.context.React = host.React; rootTree = host.render(() => ResourceLive(props)); host.flush();
      const parent = find(rootTree, ResourceWorkspace);
      env.context.React = workspace.React;
      parentTree = workspace.render(() => ResourceWorkspace(parent.props)); workspace.flush();
      calendarProps = find(parentTree, ResourceCalendar).props;
      env.context.React = calendar.React;
      calendarTree = calendar.render(() => ResourceCalendar(calendarProps)); calendar.flush();
    }
    const settle = async () => { for (let index = 0; index < 4; index++) { render(); await turns(); } render(); };
    const reads = () => [months, summaries];
    const calendarButton = label => find(calendarTree, 'button', props => text(props.children) === label || props['aria-label'] === label);
    const fileWindow = () => find(rootTree, 'calendar-file-actions');
    // 资源页上方的提示位（导入提示由宿主交回这里）；日历页自己保存的提示在日历页里。
    const pageNotices = () => nodes(parentTree).filter(node => node.type === 'saved-notice').map(node => node.props.notice.message);
    await settle(); assert.deepEqual(reads(), [1, 1]);
    // 日历文件窗由日历页按钮打开：只有导入交出重读本页（本月与资料汇总）的入口；导出与取消不读任何事实。
    for (const label of ['导出日历', '导入日历']) {
      calendarButton(label).props.onClick(); await settle();
      const file = fileWindow();
      assert.equal(file.props.request.onCommitted, undefined, 'Calendar files deliver through the host settlement, never a second local callback');
      assert.equal(typeof file.props.request.reload, label === '导入日历' ? 'function' : 'undefined', 'Only an import hands over the page readback: ' + label);
      file.props.onClose(); await settle(); assert.deepEqual(reads(), [1, 1], 'Cancelling or exporting never invalidates saved facts');
    }
    const importReceipt = receipt => ({ result: 'committed', receipt_ref: receipt, warnings: [], data: { summary: { new: 0, update: 1, unchanged: 0 } } });
    const importMessage = '工作日历导入已完成：更新 1 条。';
    const commitImport = async receipt => {
      calendarButton('导入日历').props.onClick(); await settle();
      assert(fileWindow(), 'A calendar import is owned by the shared host');
      fileWindow().props.onCommitted(importReceipt(receipt)); await settle();
      return fileWindow();
    };
    // 导入确收：导入窗按这张回执等日历页重读本月与资料汇总；重读进行中锁住关闭，读到才关窗并在页面上方给导入提示（只给一次）。
    note = 'imported'; heldMonth = deferred();
    let file = await commitImport('import-receipt');
    assert.equal(file.props.settlement.loading, true, 'The import window waits for the calendar page readback');
    file.props.onClose(); await settle();
    assert(fileWindow(), 'Closing is refused while the page is still reading back');
    assert.deepEqual(pageNotices(), [], 'No import notice before the readback lands');
    const held = heldMonth; heldMonth = null; held.resolve(); await settle();
    assert.equal(fileWindow(), undefined, 'The import window closes once the month and summary are read again');
    assert.deepEqual(reads(), [2, 2], 'Each import refreshes the month and shared summary exactly once');
    assert.deepEqual(pageNotices(), [importMessage], 'The import notice is delivered to the page once');
    await settle(); assert.deepEqual(reads(), [2, 2], 'The settled import is not read again through a host revision');
    find(parentTree, 'saved-notice').props.onClose(); await settle(); assert.deepEqual(pageNotices(), []);
    // 重读失败：导入窗留着显示失败；「刷新保存结果」只重读，读到后关窗并给提示。
    monthFails = 1; file = await commitImport('retried-import');
    assert(file.props.settlement.error, 'A failed readback keeps the import window open with the failure');
    assert.deepEqual([reads(), pageNotices()], [[3, 3], []]);
    file.props.settlement.retry(); await settle();
    assert.equal(fileWindow(), undefined, 'Refreshing the saved result closes the import window');
    assert.deepEqual([reads(), pageNotices()], [[4, 4], [importMessage]]);
    find(parentTree, 'saved-notice').props.onClose(); await settle();
    // 重读失败后手动关窗：补交这张回执的导入提示，只交一次。
    monthFails = 1; file = await commitImport('dismissed-import');
    assert(file.props.settlement.error); file.props.onClose(); await settle();
    assert.equal(fileWindow(), undefined, 'A failed readback can be dismissed by closing the window');
    assert.deepEqual(pageNotices(), [importMessage], 'Dismissing the failed readback delivers the import notice');
    find(parentTree, 'saved-notice').props.onClose(); await settle();
    assert.deepEqual([reads(), pageNotices()], [[5, 5], []], 'The dismissed receipt is delivered once and not read again');
    calendarButton('刷新本月').props.onClick(); await settle(); assert.deepEqual(reads(), [6, 5]);
    nodes(calendarTree).find(node => node.props['data-calendar-date']).props.onClick(); await settle();
    const dayDialog = find(calendarTree, 'calendar-day-dialog'); assert.equal(dayDialog.props.day.fields.note, 'imported',
      'A newly opened day editor starts from the imported month');
    // 单日窗按回执重读：重读进行中锁住关闭；读到后留窗显示最新的这一天，不给保存提示。
    heldMonth = deferred(); calendarCommand.phase = 'done'; calendarCommand.result = { receipt_ref: 'own-calendar-command' };
    await settle(); assert.deepEqual(reads(), [7, 6],
      'A calendar-owned command reloads once; parent internal revision is not a second month invalidation');
    assert.equal(find(calendarTree, 'calendar-day-dialog').props.settlement.loading, true);
    find(calendarTree, 'calendar-day-dialog').props.onClose(); await settle();
    assert(find(calendarTree, 'calendar-day-dialog'), 'The single-day dialog cannot be closed while reading back');
    const dayHeld = heldMonth; heldMonth = null; dayHeld.resolve(); await settle();
    assert.equal(find(calendarTree, 'calendar-day-dialog').props.settlement.done, true, 'The single-day dialog stays open with its settled readback');
    find(calendarTree, 'calendar-day-dialog').props.onClose(); await settle();
    assert.equal(find(calendarTree, 'calendar-day-dialog'), undefined);
    assert.equal(find(calendarTree, 'saved-notice'), undefined, 'The single-day dialog gives no saved notice');
    // 默认工作时间与批量维护按该次回执自动关窗：月历重读成功即关窗并给保存提示；重读失败留窗，「刷新保存结果」只重读，
    // 手动关窗补交一次保存提示；重读进行中锁住关闭，读到后照常关窗并给提示。
    const saveIn = async (open, dialogType, receipt, action) => {
      calendarCommand.phase = 'idle'; calendarCommand.result = null; calendarCommand.intent = null; await settle();
      find(calendarTree, 'button', open).props.onClick(); await settle(); assert(find(calendarTree, dialogType), dialogType + ' opens');
      calendarCommand.phase = 'done'; calendarCommand.intent = { kind: 'calendar', action };
      calendarCommand.result = { result: 'committed', receipt_ref: receipt, warnings: [], data: {} };
    };
    const calendarNotice = () => { const shown = find(calendarTree, 'saved-notice'); return shown && shown.props.notice.receipt; };
    const defaultsButton = props => text(props.children) === '修改默认工作时间', rangeButton = props => text(props.children) === '批量维护';
    await saveIn(defaultsButton, 'calendar-defaults-dialog', 'defaults-receipt', 'defaults'); await settle();
    assert.equal(find(calendarTree, 'calendar-defaults-dialog'), undefined, 'The defaults dialog closes once the month is read again');
    assert.deepEqual(clone(find(calendarTree, 'saved-notice').props.notice), { kind: 'calendar', operation: 'defaults', receipt: 'defaults-receipt' });
    monthFails = 1; await saveIn(rangeButton, 'calendar-range-dialog', 'range-receipt', 'confirm'); await settle();
    const failedRange = find(calendarTree, 'calendar-range-dialog');
    assert(failedRange && failedRange.props.settlement.error, 'A failed month readback keeps the range dialog open with the failure');
    assert.equal(calendarNotice(), 'defaults-receipt', 'No new notice before the readback succeeds');
    failedRange.props.settlement.retry(); await settle();
    assert.equal(find(calendarTree, 'calendar-range-dialog'), undefined, 'Refreshing the saved result closes the range dialog');
    assert.equal(calendarNotice(), 'range-receipt');
    find(calendarTree, 'saved-notice').props.onClose(); await settle(); assert.equal(find(calendarTree, 'saved-notice'), undefined);
    monthFails = 1; await saveIn(defaultsButton, 'calendar-defaults-dialog', 'dismissed-receipt', 'defaults'); await settle();
    assert(find(calendarTree, 'calendar-defaults-dialog').props.settlement.error);
    find(calendarTree, 'calendar-defaults-dialog').props.onClose(); await settle();
    assert.equal(find(calendarTree, 'calendar-defaults-dialog'), undefined, 'A failed readback can be dismissed by closing the dialog');
    assert.equal(calendarNotice(), 'dismissed-receipt', 'Dismissing the failed readback delivers the saved notice');
    find(calendarTree, 'saved-notice').props.onClose(); await settle(); assert.equal(calendarNotice(), undefined, 'The dismissed receipt is delivered once');
    heldMonth = deferred(); await saveIn(defaultsButton, 'calendar-defaults-dialog', 'late-receipt', 'defaults'); await settle();
    assert.equal(find(calendarTree, 'calendar-defaults-dialog').props.settlement.loading, true, 'The month readback is still pending');
    find(calendarTree, 'calendar-defaults-dialog').props.onClose(); await settle();
    assert(find(calendarTree, 'calendar-defaults-dialog'), 'The defaults dialog cannot be closed while reading back');
    assert.equal(calendarNotice(), undefined, 'No notice while the readback is pending');
    const late = heldMonth; heldMonth = null; late.resolve(); await settle();
    assert.equal(find(calendarTree, 'calendar-defaults-dialog'), undefined, 'The pending readback closes the dialog once it lands');
    assert.equal(calendarNotice(), 'late-receipt');
    calendar.unmount(); workspace.unmount(); host.unmount();
  }
}
async function main() {
  const env = environment();
  const zero = { ...summary, relationships: { ...summary.relationships, operation_count: 0 } };
  // “齐套显示”列显示有效齐套：后端按物料记录算不出时 display_ready_status 是 null（字段原值仍是 yes），单元格与列筛选值都读作“待核对”。
  const { BatchTable: ReadyTable } = env.getMod('BatchTable.jsx');
  const { columnSpec } = env.getMod('BatchContract.js');
  // 1280 桌面实测表框 1045px，给原生竖滚动条留出 17px。标题行保留筛选和列宽拖柄。
  {
    const resizeEnv = environment();
    const { BatchTable: ResizeTable } = resizeEnv.getMod('BatchTable.jsx');
    const renderResize = () => resizeEnv.h.render(() => ResizeTable({ rows: [summary], scope, selected: [], setSelected() {} }));
    let rTree = renderResize();
    const frameNode = find(rTree, 'div', p => p.className && p.className.includes('batch-table-frame'));
    assert.equal(frameNode.props.style, undefined, 'BatchTable frame no longer sets shadowed --wb-table-min or --wb-table-max-height');
    const table = find(rTree, 'table');
    const heads = nodes(table).filter(node => node.type === 'th');
    assert.equal(heads.length, 11);
    assert.equal(table.props.style.width, heads.reduce((total, head) => total + head.props.style.width, 0));
    assert(table.props.style.width <= 1045 - 17);
    const sortable = heads.filter(head => find(head, 'button', p => p.className.includes('batch-sort-btn')));
    assert.equal(sortable.length, 8);
    for (const head of sortable) {
      const { minWidth, defaultWidth, label } = columnSpec[head.props['data-column']];
      assert(defaultWidth >= minWidth && minWidth >= label.length * 14 + 16 + 7 + 2 + 12 + 1, label + '预留文字、排序三角、筛选、内边距和分隔线');
      assert.equal(find(head, 'span', p => p.role === 'separator').props['aria-valuemin'], minWidth);
      assert(find(head, 'button', p => p['aria-label'] === '筛选' + label));
    }
    assert(columnSpec.due_date.minWidth >= 100 && columnSpec.due_date.defaultWidth >= 100, '交期列单行日期下限与默认宽不少于 100px，防止 1280px 下 YYYY-MM-DD 折成两行');
    const qtySep = tree => find(tree, 'span', p => p.role === 'separator' && p.className === 'batch-column-resizer' && p['aria-label'] === '调整数量列宽');
    const sep0 = qtySep(rTree);
    assert.equal(sep0.props['aria-valuenow'], columnSpec.quantity.defaultWidth);
    assert.equal(sep0.props['aria-valuemin'], columnSpec.quantity.minWidth);
    assert.equal(sep0.props['aria-valuemax'], columnSpec.quantity.maxWidth);
    assert.equal(sep0.props['aria-valuenow'], 68);
    sep0.props.onKeyDown({ key: 'ArrowLeft', preventDefault() {} });
    rTree = renderResize();
    assert.equal(qtySep(rTree).props['aria-valuenow'], 66, 'ArrowLeft shrinks quantity to the readable minimum');
    qtySep(rTree).props.onKeyDown({ key: 'ArrowRight', preventDefault() {} });
    rTree = renderResize();
    assert.equal(qtySep(rTree).props['aria-valuenow'], 78, 'ArrowRight expands quantity by 12px');
    // 列头 7px 拖柄防遮挡契约：所有可调列头带 batch-col-resizable、排序按钮保留完整可访问名称与 batch-sort-btn，CSS 留出右侧净空且移除死选择器 .batch-head > button:first-child。
    const qtyTh = find(rTree, 'th', p => p.className && p.className.includes('batch-col-resizable') && p['data-column'] === 'quantity');
    assert(qtyTh && qtyTh.props['aria-sort'] === 'none', 'Resizable header preserves aria-sort and batch-col-resizable');
    const sortBtn = find(qtyTh, 'button', p => p.className && p.className.includes('batch-sort-btn'));
    assert(sortBtn && sortBtn.props['aria-label'] === '数量' && text(sortBtn) === '数量', 'Sort button keeps full accessible name');
    const filterBtn = find(qtyTh, 'button', p => p.className && p.className.includes('wb-column-filter'));
    assert(filterBtn && filterBtn.props['aria-label'] === '筛选数量', 'Filter button keeps full accessible name');
    // 横滚步长单一事实源（WorkbenchScrollShadows.attach + scrollStep）：由真实 attach 按表框与固定列宽判定 data-sticky-release，再扣减仍贴边的固定列宽算步长。
    resizeEnv.context.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
    resizeEnv.context.MutationObserver = class { observe() {} disconnect() {} };
    const { attach, scrollStep } = resizeEnv.getMod('WorkbenchScrollShadows.js');
    const makeAttachedFrame = ({ clientWidth, scrollWidth = 1026, keyWidths = [110], actionWidths = [242] }) => {
      const attrs = new Map([['data-sticky-actions', '']]);
      const scrolled = [];
      const tableNode = { closest: sel => (sel === '.wb-table-frame' ? frame : null) };
      const frame = {
        nodeType: 1,
        clientWidth,
        scrollWidth,
        scrollLeft: 0,
        scrolled,
        scrollBy(arg) { scrolled.push(arg); },
        matches: sel => sel === '.wb-table-frame',
        closest: sel => (sel === '.wb-table-frame' ? frame : null),
        hasAttribute: name => attrs.has(name),
        getAttribute: name => (attrs.has(name) ? attrs.get(name) : null),
        setAttribute(name, value) { attrs.set(name, String(value)); },
        removeAttribute(name) { attrs.delete(name); },
        addEventListener() {},
        removeEventListener() {},
        querySelector: sel => (sel === 'table' ? tableNode : null),
        querySelectorAll(sel) {
          if (sel === '.wb-table-frame') return [];
          const widths = sel.includes('wb-col-key') ? keyWidths : sel.includes('wb-col-actions') ? actionWidths : [];
          return widths.map(width => ({ getBoundingClientRect: () => ({ width }), closest: () => frame }));
        },
      };
      const dispose = attach(frame);
      return { frame, dispose };
    };
    // 左右都贴边：room = 560 - 110 = 450，room - 242 = 208 >= 160，步长 = floor(208 * 0.85) = 176px（绝不跳过中间列）。
    const sticky = makeAttachedFrame({ clientWidth: 560 });
    assert.equal(sticky.frame.getAttribute('data-sticky-release'), null);
    assert.equal(scrollStep(sticky.frame), 176);
    assert(scrollStep(sticky.frame) > 0 && scrollStep(sticky.frame) <= 208);
    // 释放操作列：room = 420 - 110 = 310 >= 160，room - 242 = 68 < 160 -> attach 写 "right"，中间可见宽 = 310px，步长 = floor(310 * 0.85) = 263px。
    const rightReleased = makeAttachedFrame({ clientWidth: 420 });
    assert.equal(rightReleased.frame.getAttribute('data-sticky-release'), 'right');
    assert.equal(scrollStep(rightReleased.frame), 263);
    rightReleased.dispose();
    // 左右全释放：room = 260 - 110 = 150 < 160 -> attach 写 "both"，中间可见宽 = 260px，步长 = floor(260 * 0.85) = 221px。
    const bothReleased = makeAttachedFrame({ clientWidth: 260 });
    assert.equal(bothReleased.frame.getAttribute('data-sticky-release'), 'both');
    assert.equal(scrollStep(bothReleased.frame), 221);
    bothReleased.dispose();
    // BatchTable 表头与表框外侧辅助横滚条的「向左滚动」「向右滚动」均走同一 scrollStep 原语。
    frameNode.props.ref.current = sticky.frame;
    const scrollRightBtns = nodes(rTree).filter(n => n.type === 'button' && text(n) === '向右滚动');
    const scrollLeftBtns = nodes(rTree).filter(n => n.type === 'button' && text(n) === '向左滚动');
    assert.equal(scrollRightBtns.length, 2, 'Header and released scroll bar both provide 向右滚动');
    assert.equal(scrollLeftBtns.length, 2, 'Header and released scroll bar both provide 向左滚动');
    for (const btn of scrollRightBtns) btn.props.onClick();
    for (const btn of scrollLeftBtns) btn.props.onClick();
    assert.deepEqual(clone(sticky.frame.scrolled), [{ left: 176 }, { left: 176 }, { left: -176 }, { left: -176 }]);
    sticky.dispose();
    resizeEnv.h.unmount();
  }
  const readyPill = row => text(nodes(env.h.render(() => ReadyTable({ rows: [row], scope, selected: [], setSelected() {} })))
    .filter(node => node.type === 'span' && /^pill /.test(node.props.className))[1]);
  assert.equal(readyPill({ ...summary, display_ready_status: null }), '待核对');
  assert.equal(readyPill({ ...summary, display_ready_status: 'partial' }), '部分齐套');
  const cells = row => nodes(env.h.render(() => ReadyTable({ rows: [row], scope, selected: [], setSelected() {} }))).filter(node => node.type === 'td');
  // 计划号列在批次号之后：没填写显示“未填写”。
  assert.equal(text(cells(summary)[2]), '未填写');
  assert.equal(text(cells({ ...summary, plan_code: 'JH-01' })[2]), 'JH-01');
  const dueCell = row => text(cells(row)[5]);
  assert.equal(dueCell({ ...summary, fields: { ...summary.fields, due_date: '9999-12-31' } }), '未指定交期');
  assert.equal(dueCell({ ...summary, fields: { ...summary.fields, due_date: null } }), '未知');
  assert.equal(dueCell({ ...summary, fields: { ...summary.fields, due_date: 'bad-date' } }), '交期无效');
  assert.equal(dueCell({ ...summary, fields: { ...summary.fields, due_date: '2026-10-21 12:30:00' } }), '交期无效');
  const facets = environment({ 'POST /api/workbench/v1/entities/batch/facets': call => envelope({ field: call.body.field, values: ['yes', null], count: 2 }) });
  const { ColumnFilter } = facets.getMod('BatchTable.jsx');
  const facetProps = { scope: { ...scope, snapshot_ref: 's'.repeat(32) }, field: 'ready_status', onApply() {}, onClose() {} };
  facets.h.render(() => ColumnFilter(facetProps)); facets.h.flush(); await turns();
  assert.deepEqual(nodes(facets.h.render(() => ColumnFilter(facetProps))).filter(node => node.type === 'label').map(text), ['齐套', '待核对']);
  facets.h.unmount();

  const wsCommandStub = { useCommand: () => commandStub({ phase: 'idle', locked: false }) };
  const wsQueryStub = { useQuery: () => ({ result: listPayload(summary), loading: false, error: null }) };
  const links = [], bulkPatches = [], bulkInputs = [], hiddenRef = 'd'.repeat(48);
  const nextWorkspace = environment({ 'POST /api/workbench/v1/entities/batch/bulk-preview': call => {
    const input = call.body.input;
    bulkPatches.push(input.patch); bulkInputs.push(clone(input));
    // 批量生成工序没有可生成的批次时后端不登记这份预检（can_confirm 为假，预检编号、有效期与写票都是 null）。
    if (input.action === 'generate_operations') return envelope({ operation: 'batch.bulk_confirm', action: input.action, preview_ref: null,
      count: input.refs.length, groups: { generate: 0, has_operations: input.refs.length, template_incomplete: 0 }, warnings: [], can_confirm: false,
      expires_at: null, write_context: null,
      rows: input.refs.map(ref => ({ entity_ref: ref, business_code: 'B001', group: 'has_operations', reason: '这个批次已经有工序，没有重复生成；要按新工艺更新，请到批次详情更新工序。' })) });
    return envelope({ operation: 'batch.bulk_confirm', preview_ref: 'p'.repeat(32), write_context: clone(previewContext), expires_at: expiresAt,
      action: input.action, count: input.refs.length, warnings: [], can_confirm: true,
      rows: input.refs.map(ref => ({ entity_ref: ref, before: { ...full, ref }, after: { ...full, ref } })) });
  } });
  nextWorkspace.workbenchGuards.confirmLeave = async () => true;
  nextWorkspace.context.__wbRuntime.setStubs({
    'shared/session/command-session.js': { useCommand: () => commandStub({ phase: 'idle', locked: false, reset: () => true, isUnconfirmed: () => false, frozen: () => null, runRefresh: fn => fn() }) },
    'shared/session/query.js': wsQueryStub,
    'BatchForms.jsx': { Preview: 'batch-preview', default: { Preview: 'batch-preview' } },
  });
  const { BatchWorkspace: NextBatchWorkspace } = nextWorkspace.getMod('BatchWorkspace.jsx'), { BatchTable: NextBatchTable } = nextWorkspace.getMod('BatchTable.jsx');
  const nextProps = { onNav: (...args) => links.push(args), initialContext: {} };
  let nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
  const tableHooks = hooks();
  const sortClick = (key, expected, direction) => {
    const tableProps = find(nextTree, NextBatchTable).props;
    nextWorkspace.context.React = tableHooks.React;
    const tableTree = tableHooks.render(() => NextBatchTable(tableProps));
    const th = find(tableTree, 'th', p => p['data-column'] === key);
    assert(th, 'Header exists for sortable column: ' + key);
    const sortBtn = find(th, 'button', p => p.className && p.className.includes('batch-sort-btn'));
    assert(sortBtn, 'Real .batch-sort-btn exists in header: ' + key);
    sortBtn.props.onClick();
    nextWorkspace.context.React = nextWorkspace.h.React;
    nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
    const updatedProps = find(nextTree, NextBatchTable).props;
    const current = updatedProps.scope;
    assert.deepEqual([current.sort, current.direction, current.page], [expected, direction, 1]);
    nextWorkspace.context.React = tableHooks.React;
    const updatedTh = find(tableHooks.render(() => NextBatchTable(updatedProps)), 'th', p => p['data-column'] === expected);
    assert.equal(updatedTh.props['aria-sort'], direction === 'asc' ? 'ascending' : 'descending');
    nextWorkspace.context.React = nextWorkspace.h.React;
  };
  sortClick('business_code', 'business_code', 'desc');
  sortClick('business_code', 'business_code', 'asc');
  for (const key of ['plan_code', 'part_no', 'quantity', 'due_date', 'priority', 'ready_status', 'status']) {
    sortClick(key, key, 'asc');
    sortClick(key, key, 'desc');
    sortClick(key, 'business_code', 'asc');
  }
  tableHooks.unmount();
  find(nextTree, NextBatchTable).props.setSelected([batchRef, hiddenRef]);
  nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
  find(nextTree, 'button', props => text(props.children) === '下一步 · 去排产').props.onClick();
  assert.deepEqual(clone(links.at(-1)), ['run', { scope: { source: 'production', batch_refs: [batchRef, hiddenRef] } }],
    'The next step carries the complete cross-page selection');
  const bulkModal = tree => find(tree, 'modal', props => props.title === '批量修改批次');
  const remarkInput = tree => find(find(tree, 'field', props => props.label === '批量备注'), 'input');
  for (const dismiss of [tree => bulkModal(tree).props.onClose(),
    tree => find(bulkModal(tree).props.footer, 'button', props => text(props.children) === '取消').props.onClick()]) {
    find(nextTree, 'button', props => text(props.children) === '批量修改').props.onClick();
    nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
    assert.equal(remarkInput(nextTree).props.value, '');
    remarkInput(nextTree).props.onChange({ target: { value: 'PHASE6A-Bulk-X-应放弃' } });
    nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
    assert.equal(remarkInput(nextTree).props.value, 'PHASE6A-Bulk-X-应放弃');
    await dismiss(nextTree);
    nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
    assert.equal(bulkModal(nextTree), undefined);
  }
  find(nextTree, 'button', props => text(props.children) === '批量修改').props.onClick();
  nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
  assert.equal(remarkInput(nextTree).props.value, '');
  await find(bulkModal(nextTree).props.footer, 'button', props => text(props.children) === '预览变更').props.onClick();
  assert.deepEqual(clone(bulkPatches), [{}]);
  nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
  assert.equal(find(nextTree, 'batch-preview').props.drafted, false, '没填条件就预览，确认窗没有宿主持有的草稿');
  find(nextTree, 'batch-preview').props.onClose();
  nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
  // 填了批量备注再点「预览变更」：这份条件交给确认窗当草稿，确认窗离开前照样提醒；关窗后条件清掉。
  find(nextTree, 'button', props => text(props.children) === '批量修改').props.onClick();
  nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
  remarkInput(nextTree).props.onChange({ target: { value: '改备注' } });
  nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
  await find(bulkModal(nextTree).props.footer, 'button', props => text(props.children) === '预览变更').props.onClick();
  assert.deepEqual(clone(bulkPatches.at(-1)), { remark: '改备注' });
  nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
  assert.equal(find(nextTree, 'batch-preview').props.drafted, true, '从输入阶段进入确认阶段，填的条件仍是草稿');
  find(nextTree, 'batch-preview').props.onClose();
  nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
  // 「批量生成工序」用列表票发批量预检；不签写票的预检照样发布进确认窗，由确认窗按 can_confirm 只供查看。
  await find(nextTree, 'button', props => text(props.children) === '批量生成工序').props.onClick();
  assert.deepEqual(bulkInputs.at(-1), { action: 'generate_operations', refs: [batchRef, hiddenRef], patch: {} });
  nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
  const generationDialog = find(nextTree, 'batch-preview');
  assert.equal(generationDialog.props.action, 'bulk_confirm');
  assert.equal(generationDialog.props.preview.can_confirm, false);
  assert.equal(generationDialog.props.confirmable, true, '没签写票的预检也是本次发布的那一份');
  generationDialog.props.onClose();
  nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
  find(nextTree, NextBatchTable).props.setSelected([]);
  nextTree = nextWorkspace.h.render(() => NextBatchWorkspace(nextProps));
  find(nextTree, 'button', props => text(props.children) === '下一步 · 去排产').props.onClick();
  assert.deepEqual(clone(links.at(-1)), ['run', {}], 'An unselected next step opens a fresh form rather than resuming an old run result');
  nextWorkspace.h.unmount();
  // A return entry is always { view, context? }; the removed bare-string form is not restored.
  for (const returnTarget of [{ view: 'run' }, { view: 'dashboard', context: { tab: 'analysis' } }]) {
    const returning = environment(), snapshots = [];
    returning.context.__wbRuntime.setStubs({
      'shared/session/command-session.js': wsCommandStub,
      'shared/session/query.js': wsQueryStub,
      'WorkbenchPageContext.jsx': { useSnapshot(value, enabled) { if (enabled) snapshots.push(value); }, usePageLocate: () => ({ consumeEntry() {}, unlockSidebar() {} }) },
    });
    const { BatchWorkspace: RetBatchWorkspace } = returning.getMod('BatchWorkspace.jsx'), { BatchTable: RetBatchTable } = returning.getMod('BatchTable.jsx');
    const returnProps = { initialContext: { focus: 'gaps', batchIds: ['B1'], return_to: returnTarget }, onNav: (...args) => links.push(args) };
    let returned = returning.h.render(() => RetBatchWorkspace(returnProps));
    find(returned, RetBatchTable).props.setSelected([hiddenRef]);
    returned = returning.h.render(() => RetBatchWorkspace(returnProps));
    find(returned, 'button', props => ['返回排产', '返回值班台'].includes(text(props.children))).props.onClick();
    assert.deepEqual(clone(links.at(-1)), clone([returnTarget.view, returnTarget.context]),
      'Returning to a source preserves its original navigation protocol');
    // The return envelope is remembered at the top level like every page, beside the restorable read view and
    // independent of which batch is open; restoring that memory keeps the same exit.
    const remembered = snapshots.at(-1);
    assert.deepEqual(Object.keys(remembered), ['read_view', 'return_to']); assert.strictEqual(remembered.return_to, returnTarget);
    assert(!('source_context' in remembered.read_view));
    assert(!('sort_state' in remembered.read_view), 'New batch snapshots no longer emit redundant sort_state'); returning.h.unmount();
    const restoring = environment();
    restoring.context.__wbRuntime.setStubs({ 'shared/session/command-session.js': wsCommandStub, 'shared/session/query.js': wsQueryStub });
    const restored = restoring.h.render(() => restoring.getMod('BatchWorkspace.jsx').BatchWorkspace({ ...returnProps, initialContext: remembered }));
    find(restored, 'button', props => ['返回排产', '返回值班台'].includes(text(props.children))).props.onClick();
    assert.deepEqual(clone(links.at(-1)), clone([returnTarget.view, returnTarget.context]), 'Page memory keeps the return chain');
    restoring.h.unmount();
  }

  const requests = [], reader = { 'GET /api/workbench/v1/entities/batch/*': call => {
    const answer = deferred(); requests.push({ path: call.path, signal: call.signal, ...answer }); return answer.promise; } };
  for (const gaps of [0, 1, 11, 14]) {
    const row = overview(reader, { ...summary, relationships: { ...summary.relationships, operation_count: 14, gap_count: gaps } });
    const caption = find(row.render(), 'summary');
    assert.equal(text(caption), gaps ? '待补 ' + gaps : '工序概况');
    if (gaps) {
      assert.equal(caption.props['aria-label'], '工序概况 · 待补 ' + gaps + ' 道');
      assert.equal(caption.props.title, caption.props['aria-label']);
    }
    row.h.unmount();
  }
  const ui = overview(reader);
  ui.render(); ui.flush(); await turns(); assert.equal(requests.length, 0, 'Collapsed rows do not request details');
  ui.toggle(true); ui.flush(); await turns(); assert.match(text(ui.render()), /正在读取工序/);
  assert.equal(requests.length, 1); assert.equal(requests[0].path, '/api/workbench/v1/entities/batch/' + batchRef);
  assert.equal(requests[0].signal.aborted, false);
  requests[0].resolve(envelope(clone(full))); await turns();
  const expanded = ui.render();
  const operations = find(expanded, 'div', p => p.role === 'group' && p['aria-label'] === '工序明细');
  assert.equal(operations.props.tabIndex, 0, '键盘可以单独进入工序明细并滚动');
  assert.match(text(operations), /10 · 车削/);
  assert.ok(find(expanded, 'summary') && !find(operations, 'summary'), '标题应在滚动明细之外');
  ui.toggle(false); ui.flush(); ui.toggle(true); ui.flush(); await turns();
  assert.equal(requests.length, 1, 'Reopening the same successful row reuses its detail');
  ui.setRow(clone(summary));
  assert.doesNotMatch(text(ui.render()), /10 · 车削/); ui.flush(); await turns(); assert.equal(requests.length, 2, 'A refreshed row invalidates detail even when its ref is unchanged');
  ui.toggle(false); ui.flush(); assert.equal(requests[1].signal.aborted, true);
  const stale = clone(full); stale.operations[0].label = '旧响应'; requests[1].resolve(envelope(stale)); await turns();
  assert.doesNotMatch(text(ui.render()), /旧响应/);
  ui.toggle(true); ui.flush(); await turns(); assert.equal(requests.length, 3);
  requests[2].resolve(json(routeFailure('storage_failure', '读取工序失败', { retryable: true }), 500)); await turns();
  const failed = ui.render(); assert.match(find(failed, 'error-box').props.error.message, /读取工序失败/);
  assert.doesNotMatch(text(failed), /尚未生成工序/);
  find(failed, 'button', props => text(props.children) === '重新读取工序').props.onClick();
  assert.match(text(ui.render()), /正在读取工序/); ui.flush(); await turns(); assert.equal(requests.length, 4);
  const current = clone(full); current.operations[0].label = '铣削'; requests[3].resolve(envelope(current)); await turns();
  assert.match(text(ui.render()), /10 · 铣削/);
  ui.setRow(zero); assert.match(text(ui.render()), /尚未生成工序/); ui.flush(); await turns();
  assert.equal(requests.length, 4); assert.doesNotMatch(text(ui.render()), /铣削/);
  ui.setRow(clone(summary)); ui.render(); ui.flush(); await turns(); assert.equal(requests.length, 5);
  ui.h.unmount(); assert.equal(requests[4].signal.aborted, true); requests[4].resolve(envelope(stale)); await turns();

  const empty = overview(reader, zero); empty.render(); empty.flush(); empty.toggle(true); empty.flush(); await turns();
  assert.match(text(empty.render()), /尚未生成工序/); assert.equal(requests.length, 5, 'Zero-operation rows keep their empty state without a detail request'); empty.h.unmount();
  const changed = overview(reader); changed.render(); changed.flush(); changed.toggle(true); changed.flush(); await turns();
  const emptied = clone(full); emptied.relationships.operation_count = 0; emptied.operations = [];
  requests[5].resolve(envelope(emptied)); await turns();
  assert.match(text(changed.render()), /尚未生成工序/, 'A newer empty detail also shows the empty state'); changed.h.unmount();
  // 批次状态是报工台账归约的执行进度；批次工序的“执行状态”列只读该工序台账的 execution_state，按共同词表显示。
  const started = clone(full); started.status = 'processing'; started.operations[0].execution_state = 'started';
  // 有现场报工的批次过不了结构门：删除、逐道改工序、更新工序与拆批按同一条原因关闭（batch_detail_action_policy 与 BLOCKER_MESSAGES）。
  const reportsReason = '这个批次已有现场报工，不能删除、重建工序、拆批或改数量。';
  const blockSync = (entity, actions, message) => {
    actions.forEach(action => { entity.write_context.capabilities['batch.' + action] = false; });
    entity.write_context.blocked_reasons = entity.write_context.blocked_reasons.filter(row => !actions.includes(row.action.slice('batch.'.length)))
      .concat(actions.map(action => ({ action: 'batch.' + action, message })));
    return entity;
  };
  started.relationships.execution_reference_count = 1;
  blockSync(started, ['delete', 'operation_update', 'sync_confirm', 'split_confirm'], reportsReason);
  // 详情由宿主经真实 BatchAPI / transport 读取，BatchDetail 只渲染宿主写入依据的现值。
  const opened = [];
  const detailProps = { read: { loading: false, error: null, reload() {} }, onBack() {}, onEdit() {}, onDelete() {}, onWithdraw() {}, onSplit() {}, onUnsplit() {},
    onOperation() {}, onSync() {}, onMaterials() {}, onOpenBatch: ref => opened.push(ref), disabled: false };
  async function renderDetail(entity) {
    const detailEnv = environment({ 'GET /api/workbench/v1/entities/batch/*': () => envelope(entity) });
    const { BatchDetail } = detailEnv.getMod('BatchDetail.jsx');
    const result = await detailEnv.getMod('BatchAPI.js').default.detail(batchRef);
    const tree = detailEnv.h.render(() => BatchDetail({ ...detailProps, result })); detailEnv.h.unmount();
    return tree;
  }
  const detailButton = (tree, label) => find(tree, 'button', props => text(props.children) === label);
  const detailTree = await renderDetail(started);
  assert.match(text(detailTree), /批次状态加工中/);
  // 限制提示直接显示后端关闭工序编辑的那条结构门原因：外协登记、现场报工、在当前正式计划里由后端按先后给出，页面不按计数自选文案。
  const restriction = tree => text(find(find(tree, 'div', props => props.className === 'batch-restriction'), 'p'));
  assert.equal(restriction(detailTree), reportsReason);
  assert.equal(detailButton(detailTree, '拆批').props.reason, reportsReason);
  const outsourcingReason = '这个批次已有外协发出或回厂登记，不能删除、重建工序、改数量或更换工序供应商，以免原登记无法继续核对回厂。';
  const outsourced = clone(started); outsourced.relationships.outsourcing_reference_count = 1;
  blockSync(outsourced, ['delete', 'operation_update', 'sync_confirm', 'split_confirm'], outsourcingReason);
  blockSync(outsourced, ['withdraw'], '这个批次已有外协发出或回厂登记，不能从当前计划撤出。');
  const outsourcedTree = await renderDetail(outsourced);
  assert.equal(restriction(outsourcedTree), outsourcingReason);
  assert.equal(detailButton(outsourcedTree, '从当前计划撤出').props.reason, '这个批次已有外协发出或回厂登记，不能从当前计划撤出。');
  const operationCells = nodes(find(detailTree, 'table', props => props['aria-label'] === '批次工序')).filter(node => ['th', 'td'].includes(node.type)).map(text);
  assert(operationCells.includes('执行状态') && operationCells.includes('已开工') && operationCells.includes('自制'), operationCells.join(' | '));
  // 浏览态自制工序工时最多 3 位小数，极小非零正数写“不到 0.001 小时”，精确原值保留在 title。
  const fineHours = clone(started);
  fineHours.operations[0].setup_hours = 0.0004;
  fineHours.operations[0].unit_hours = 5 / 60;
  const fineTree = await renderDetail(fineHours);
  const hoursBox = find(fineTree, 'div', props => typeof props.title === 'string' && props.title.startsWith('精确原值：'));
  assert(hoursBox, 'BatchDetail renders exact hours tooltip on internal operation');
  assert.equal(text(hoursBox), '换型 不到 0.001 小时 / 单件 0.083 小时');
  assert.equal(hoursBox.props.title, '精确原值：换型 0.0004 小时 / 单件 ' + String(5 / 60) + ' 小时');
  // 工艺详情有效活动工序的换型/单件工时共用 WorkbenchFormat.hoursWithTitle({ unit: false })，表头已带单位不重复“小时”，
  // title 保留完整原值；null 保持“未填写”、外协保持“不适用”、已停用历史工序保持原值。
  {
    const processBuilt = compile({
      sources: ['shared/contract/kit.js', 'WorkbenchFormat.js', 'resource-contract.js', 'ProcessContract.js', 'ProcessStageEditor.jsx', 'ProcessDetail.jsx']
        .map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })),
    });
    const ph = hooks();
    const stamped = { state: 'confirmed', confirmed_at: '2026-10-12T08:00:00Z' };
    const unconfirmed = { state: 'unconfirmed', confirmed_at: null };
    const partEntity = {
      ref: partRef, business_code: 'P001', label: '主轴',
      fields: { route_raw: '10车削20磨削30热处理', route_parsed: 'yes', remark: null },
      relationships: { batch_count: 1, operation_count: 3 },
      external_groups: [], issues: [],
      workflow: { stage: 'hours', ready: false, route: stamped, source: stamped, hours: unconfirmed },
      operations: [
        { ref: '1'.repeat(48), sequence: 10, label: '车削', status: 'active', source: 'internal', op_type_label: '车削', supplier_label: null, external_group_ref: null, external_days_source: null, setup_hours: 1 / 3, unit_hours: 0.0004, external_days: null, confirmation: { source: stamped, hours: stamped }, issues: [], pending: null },
        { ref: '2'.repeat(48), sequence: 20, label: '磨削', status: 'active', source: 'internal', op_type_label: '磨削', supplier_label: null, external_group_ref: null, external_days_source: null, setup_hours: 0, unit_hours: null, external_days: null, confirmation: { source: stamped, hours: unconfirmed }, issues: [{ code: 'value_missing', message: '单件工时未填写。' }], pending: null },
        { ref: '3'.repeat(48), sequence: 30, label: '热处理', status: 'active', source: 'external', op_type_label: '热处理', supplier_label: '热处理厂', external_group_ref: null, external_days_source: 'operation', setup_hours: null, unit_hours: null, external_days: 3, confirmation: { source: stamped, hours: stamped }, issues: [], pending: null },
        { ref: '4'.repeat(48), sequence: 40, label: '历史车削', status: 'deleted', source: 'internal', op_type_label: '车削', supplier_label: null, external_group_ref: null, external_days_source: null, setup_hours: 1 / 3, unit_hours: 0.0004, external_days: null, confirmation: { source: unconfirmed, hours: unconfirmed }, issues: [], pending: null },
      ],
    };
    const pCtx = vm.createContext({
      window: {
        __wbStubs: {
          'ProcessAPI.js': { detail: async () => envelope(partEntity) },
          'shared/session/query.js': { useQuery: () => ({ result: envelope(partEntity), loading: false, error: null, reload() {} }) },
          'shared/session/command-session.js': { useCommand: () => commandStub({ phase: 'idle', locked: false }) },
          'shared/session/write-basis.js': { useWriteBasis: (_l, r) => ({ current: r, publish() {}, fail() {} }) },
          'shared/session/write-settlement.js': { useWriteSettlement: () => idleSettlement },
          'shared/session/subject-lifecycle.js': { isEntityNotFound: () => false, useSubjectLifecycle: () => ({ retired: false, retire() {}, guardDirty: v => v }) },
          'shared/ui/SavedResult.jsx': { SavedResult: 'saved-result' },
          'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error-box', Issues: 'issues', FieldCell: 'field-cell', Search: 'search' },
          'ResourceTables.jsx': { Pager: 'pager' },
          'ResourceForms.jsx': { Feedback: 'feedback', SavedNotice: 'saved-notice' },
          'WorkbenchReferences.jsx': { WorkbenchReference: 'reference' },
          'WorkbenchTerms.js': { merge_modes: { separate: '分别设置', merged: '合并设置' } },
          'WorkbenchGuards.js': { useDirtyGuard: () => 'g' },
          'ProcessControls.jsx': 'file-buttons',
          'ProcessSourceEditor.jsx': 'source-editor',
          'ProcessHoursEditor.jsx': 'hours-editor',
          'ProcessRouteEntry.jsx': 'route-entry',
          'ProcessFileActions.jsx': 'file-actions',
        },
      },
      React: ph.React, AbortController, DOMException, TypeError, requestAnimationFrame: () => 0, cancelAnimationFrame() {},
    });
    processBuilt.outputs.forEach(file => vm.runInContext(file.code, pCtx, { filename: file.path }));
    const { ProcessDetailView } = pCtx.__wbRuntime.getModule('ProcessDetail.jsx');
    const expand = node => {
      if (!node || typeof node !== 'object') return node;
      if (Array.isArray(node)) return node.map(expand);
      if (typeof node.type === 'function') return expand(node.type(node.props));
      return { ...node, props: { ...node.props, children: (node.props.children || []).flat(Infinity).map(expand) } };
    };
    const procTree = expand(ph.render(() => ProcessDetailView({ partRef, onClose() {}, initialStage: 'hours' })));
    ph.unmount();
    const rowOf = ref => find(procTree, 'tr', props => props['data-process-location'] === ref);
    const tdsOf = ref => nodes(rowOf(ref)).filter(node => node.type === 'td');
    const activeRounded = tdsOf('1'.repeat(48));
    assert.equal(text(activeRounded[4]), '0.333');
    assert.equal(activeRounded[4].props.title, String(1 / 3));
    assert.equal(text(activeRounded[5]), '不到 0.001');
    assert.equal(activeRounded[5].props.title, '0.0004');
    const activeZeroNull = tdsOf('2'.repeat(48));
    assert.equal(text(activeZeroNull[4]), '0');
    assert.equal(activeZeroNull[4].props.title, '0');
    assert.equal(text(activeZeroNull[5]), '未填写');
    assert.equal(activeZeroNull[5].props.title, undefined);
    const activeExternal = tdsOf('3'.repeat(48));
    assert.equal(text(activeExternal[4]), '不适用');
    assert.equal(activeExternal[4].props.title, undefined);
    assert.equal(text(activeExternal[5]), '不适用');
    assert.equal(activeExternal[5].props.title, undefined);
    const inactiveHistory = tdsOf('4'.repeat(48));
    assert.equal(text(inactiveHistory[4]), String(1 / 3));
    assert.equal(inactiveHistory[4].props.title, undefined);
    assert.equal(text(inactiveHistory[5]), '0.0004');
    assert.equal(inactiveHistory[5].props.title, undefined);
    assert.equal(text(inactiveHistory[7]), '已停用工序');
  }
  // 「更新条件」与「预检工序更新」的禁用原因都直接显示后端发布的 sync_confirm 阻断原因：结构门与工艺缺项按后端的先后
  // 只给一条，页面不自己重判；没有阻断才说可以预检。
  const syncCondition = tree => text(find(find(tree, 'div', props => props.className === 'batch-fact-full'
    && text(props.children).startsWith('更新条件')), 'dd'));
  const syncButton = tree => find(tree, 'button', props => props['aria-label'] === '预检工序更新');
  assert.equal(syncCondition(detailTree), reportsReason);
  assert.equal(syncButton(detailTree).props.reason, reportsReason);
  const incomplete = entity => { entity.template = { operation_count: 1, diagnostics: [{ code: 'data_gap', message: '工序 10 未填单件工时。' }] }; return entity; };
  const reportedGap = incomplete(clone(started));
  assert.equal(syncCondition(await renderDetail(reportedGap)), reportsReason, 'The structure gate outranks a template gap');
  // 在当前正式计划里的批次：结构门给出“先撤出”的原因，撤出能力打开；头部按三态显示当前计划并带版本号。
  const inPlanReason = '这个批次在当前正式计划里，请先在批次详情点「从当前计划撤出」，再删除、改数量、拆批或更新工序。';
  const inPlan = incomplete(clone(full)); inPlan.plan_membership = { state: 'in_plan', version: 3 };
  inPlan.write_context.capabilities['batch.withdraw'] = true;
  inPlan.write_context.blocked_reasons = inPlan.write_context.blocked_reasons.filter(row => row.action !== 'batch.withdraw');
  blockSync(inPlan, ['delete', 'operation_update', 'sync_confirm', 'split_confirm'], inPlanReason);
  const inPlanTree = await renderDetail(inPlan);
  assert.equal(syncCondition(inPlanTree), inPlanReason, 'The in-plan gate outranks a template gap');
  assert.equal(syncButton(inPlanTree).props.reason, inPlanReason);
  assert.equal(restriction(inPlanTree), inPlanReason);
  assert.equal(detailButton(inPlanTree, '从当前计划撤出').props.reason, '');
  assert.equal(detailButton(inPlanTree, '拆批').props.reason, inPlanReason);
  assert.match(text(inPlanTree), /当前计划在当前正式计划里（当前正式计划第 3 版）/);
  const withdrawn = clone(full); withdrawn.plan_membership = { state: 'withdrawn', version: 4 };
  blockSync(withdrawn, ['withdraw'], '这个批次已经从当前正式计划撤出。');
  const withdrawnTree = await renderDetail(withdrawn);
  assert.match(text(withdrawnTree), /当前计划已从当前正式计划撤出（当前正式计划第 4 版）/);
  assert.equal(detailButton(withdrawnTree, '从当前计划撤出').props.reason, '这个批次已经从当前正式计划撤出。');
  const unplanned = clone(full); unplanned.plan_membership = { state: 'not_in_plan', version: null };
  assert.match(text(await renderDetail(unplanned)), /当前计划不在当前正式计划里（还没有正式计划）/);
  const gapReason = '工艺资料还有缺项，请先补齐下列内容。';
  const gapOnly = blockSync(incomplete(clone(full)), ['sync_confirm'], gapReason);
  const gapTree = await renderDetail(gapOnly);
  assert.equal(syncCondition(gapTree), gapReason);
  assert.equal(syncButton(gapTree).props.reason, gapReason);
  const readyTree = await renderDetail(clone(full));
  assert.equal(syncCondition(readyTree), '工艺资料齐全，可以预检本次更新。');
  assert.equal(syncButton(readyTree).props.reason, '');
  // 没拆过的主批：可以拆批，没有可撤销的拆批，不在计划里不需要撤出；计划号没填写。
  assert.equal(detailButton(readyTree, '拆批').props.reason, '');
  assert.equal(detailButton(readyTree, '撤销拆批').props.reason, '这个批次不是拆批拆出的分卡或子卡，没有可撤销的拆批。');
  assert.equal(detailButton(readyTree, '从当前计划撤出').props.reason, '这个批次不在当前正式计划里，不需要撤出。');
  assert.match(text(readyTree), /计划号未填写/);
  assert.match(text(readyTree), /拆批关系主批 · 没有拆批/);
  assert.equal(find(readyTree, 'div', props => props.className === 'batch-restriction'), undefined, '没有结构门原因就不显示限制提示');
  // 分卡：原批与拆出的子卡都能点开，子卡数量是拆出时的件数。
  const card = clone(full); card.plan_code = 'JH-01';
  card.split_lineage = { tier: 'sub', parent: { ref: 'f'.repeat(48), business_code: 'B000' }, children: [{ ref: 'g'.repeat(48), business_code: 'B001-A', quantity: 2 }] };
  const cardTree = await renderDetail(card);
  assert.match(text(cardTree), /拆批关系分卡 · 原批 B000 · 拆出：B001-A（拆出时 2 件）/);
  assert.match(text(cardTree), /计划号JH-01/);
  detailButton(cardTree, 'B000').props.onClick(); detailButton(cardTree, 'B001-A').props.onClick();
  assert.deepEqual(opened, ['f'.repeat(48), 'g'.repeat(48)]);
  const expand = node => {
    if (Array.isArray(node)) return node.flatMap(expand);
    if (!node || typeof node !== 'object') return node;
    if (typeof node.type === 'function') return expand(node.type(node.props));
    return { ...node, props: { ...node.props, children: expand(node.props.children) } };
  };
  const dueFact = tree => text(find(find(tree, 'div', props => text(props.children).startsWith('交期')), 'dd'));
  const readyFact = tree => text(find(find(tree, 'div', props => text(props.children).startsWith('齐套日期')), 'dd'));
  assert.equal(dueFact(readyTree), '未知');
  assert.equal(readyFact(readyTree), '未知');
  assert.equal(find(expand(readyTree), 'details', props => props.className === 'wb-ref'), undefined);
  const unspecBatch = clone(full); unspecBatch.fields.due_date = '9999-12-31'; unspecBatch.fields.ready_date = '9999-12-31';
  const unspecTree = expand(await renderDetail(unspecBatch));
  assert.equal(dueFact(unspecTree), '未指定交期');
  assert.equal(readyFact(unspecTree), '9999-12-31', '9999-12-31 不是齐套日期哨兵，按合法日期正常显示');
  assert.equal(find(unspecTree, 'details', props => props.className === 'wb-ref'), undefined);
  const invalidDueBatch = clone(full);
  invalidDueBatch.fields.quantity = 37;
  invalidDueBatch.fields.due_date = '2026-10-21 12:30:00';
  invalidDueBatch.fields.ready_date = 'not-a-date';
  const invalidDetailTree = expand(await renderDetail(invalidDueBatch));
  assert.equal(dueFact(invalidDetailTree), '交期无效');
  assert.equal(readyFact(invalidDetailTree), '齐套日期无效');
  const rawRefNode = find(invalidDetailTree, 'details', props => props.className === 'wb-ref');
  assert.ok(rawRefNode, '非法原交期与原齐套日期在 <dl> 下方附原值折叠说明');
  const rawDetailText = text(rawRefNode);
  assert.match(rawDetailText, /原值/);
  assert.match(rawDetailText, /原交期.*2026-10-21 12:30:00/);
  assert.match(rawDetailText, /原齐套日期.*not-a-date/);
  assert.doesNotMatch(rawDetailText, /37|normal|yes|quantity|priority|ready_status/, '普通数值/枚举字段不被误标为原日期');

  // BatchForms.Preview 的各预检窗（工序更新、批量生成工序、拆批、撤销拆批）按后端预检同形的数据渲染；
  // BatchMaterialEditor 展示物料行自身 issues（到料日期原值不合法），每行都按当前选择提交用料工序，移除登记过到料的需求时点名提醒。
  {
    const extraBuilt = compile({
      sources: ['BatchForms.jsx', 'BatchMaterialEditor.jsx'].map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })),
    });
    const extraEnv = environment(), feedbackActions = [], guardCalls = [];
    extraEnv.context.__wbRuntime.setStubs({
      'BatchControls.jsx': { BaseFields: () => null, display: (_k, v) => String(v || ''), rawDateEntry: () => null, rawDateEntries: () => null },
      'ResourceForms.jsx': { Feedback: props => { feedbackActions.push(props.action); return null; } },
      'ResourceControls.jsx': {
        Button: props => extraEnv.h.React.createElement('button', props, props.children),
        Modal: props => extraEnv.h.React.createElement('div', props, props.children, props.footer),
        ErrorBox: () => null,
        Field: props => extraEnv.h.React.createElement('label', props, props.children),
        FieldCell: props => props.children,
        Pager: () => null,
        Issues: ({ issues }) => issues && issues.length ? extraEnv.h.React.createElement('div', { 'data-issues': true }, issues.map(i => i.message).join('；')) : null,
      },
      'WorkbenchGuards.js': { useDirtyGuard: options => { guardCalls.push(options); return 'owner'; }, confirmLeave: async () => true },
      'WorkbenchTerms.js': {
        operation_sources: { internal: '自制', external: '外协' },
        execution_states: { unreported: '未报工' },
        refresh_latest: '刷新最新资料',
        accept_latest: '采用最新资料',
      },
      'WorkbenchFormat.js': { hours: String, number: String },
      'shared/session/query.js': { useQuery: () => ({ loading: false, error: null, reload() {}, result: { meta: { snapshot_ref: 's' }, data: { page: { number: 1, size: 20, total: 0, pages: 1 }, entities: [] } } }) },
    });
    extraBuilt.outputs.forEach(out => vm.runInContext(out.code, extraEnv.context, { filename: out.path }));
    const { Preview } = extraEnv.getMod('BatchForms.jsx');
    const validExpiry = () => new Date(Date.now() + 15 * 60 * 1000).toISOString();
    const signed = { write_token: 'q'.repeat(32), expires_at: validExpiry(), capabilities: {}, blocked_reasons: [] };
    const emptySyncDraft = { choices: {}, materials: {} };
    let hostSyncDraft = emptySyncDraft, hostSubmittedSync = emptySyncDraft;
    const renderPreview = (action, preview, extra = {}) => expand(extraEnv.h.render(() => Preview({
      action, preview, confirmable: true, loading: false, error: null, subjectRetired: false,
      syncDraft: hostSyncDraft, submittedSync: hostSubmittedSync,
      command: commandStub({ phase: 'idle', locked: false }),
      onRepreview() {}, onEdit() {}, onClose() {}, settlement: idleSettlement, ...extra,
    })));
    const confirmButton = (tree, label) => find(tree, 'button', props => text(props.children) === label);
    const noCheckbox = tree => assert.equal(find(tree, 'input', props => props.type === 'checkbox'), undefined, '整批不能提交时不出现核对勾选');
    const cannotConfirm = '这次预检没有通过，请按上面列出的问题或原因处理。';
    // 工序更新预检（夹具按后端 template_preview 的真实形状造）：按判定类别分组；由你选择的工序逐道单选，用料去处用下拉；
    // 本次同步草稿（syncDraft）与已提交预检输入（submittedSync）由宿主统一持有，任一选择变化都交由宿主更新草稿并重新预检。更新后一列照后端给的确认后结果画：还没选的写“待选择”并列两种选择
    // 各自的样子，删除的写“删除”，其余画 after（已定行 candidates 为 null）。指定区按 assignment.handling 分“更新时清除”“看选择而定”，展示后端写好的说明。
    // 摘要按确认后的处置计数，人工选择另说选了几道、还剩几道；整批不能提交、待重检或已过期时不显示“确认后按上表更新”。
    const op = (sequence, label, extra = {}) => ({ sequence, piece_id: null, label, source: 'internal', setup_hours: 1, unit_hours: 0.2, external_days: null,
      external_group: null, machine_ref: null, operator_ref: null, supplier_ref: null, op_type_ref: null, resources: {}, ...extra });
    const machine = label => ({ ref: 'm'.repeat(48), business_code: label, label, status: 'active' });
    const syncPreview = {
      entity_ref: batchRef, business_code: 'B001', operation: 'batch.sync_confirm',
      changes: [
        { outcome: 'keep', choice: null, disposition: 'kept', sequence: 5, template_operation_ref: 't5', operation_ref: 'o5', before: op(5, '下料'), after: op(5, '下料'),
          candidates: null, assignment: null, message: null },
        { outcome: 'replace', choice: null, disposition: 'replaced', sequence: 10, template_operation_ref: 't10', operation_ref: 'o10', before: op(10, '车削'),
          after: op(10, '车削', { unit_hours: 0.3 }), candidates: null,
          assignment: { machine: machine('M1'), operator: null, handling: 'clear', message: '原来指定的设备、人员不再适用：设备 M1 不能做这个工种。按新工艺替换后不带指定，更新后请重新指定。' }, message: null },
        { outcome: 'choose', choice: null, disposition: 'pending', sequence: 20, template_operation_ref: 't20', operation_ref: 'o20', before: op(20, '铣削', { setup_hours: 1.25 }), after: null,
          candidates: { keep_batch: op(20, '铣削', { setup_hours: 1.25 }), use_template: op(20, '磨削', { setup_hours: 0.5 }) },
          assignment: { machine: machine('M2'), operator: null, handling: 'pending', message: '选“保留批次现状”时原来的设备、人员指定照旧；选“用新工艺”时不再适用：这道工序的归属或工种变了。选用新工艺后请重新指定。' },
          message: '工艺改了，批次也改过这道工序或改过数量，系统无法判明这道工序的值是不是有人手改过，请选择用新工艺还是保留批次现状。' },
        { outcome: 'remove', choice: null, disposition: 'removed', sequence: 30, template_operation_ref: null, operation_ref: 'o30', before: op(30, '钻孔'), after: null, candidates: null,
          assignment: { machine: machine('M3'), operator: null, handling: 'clear', message: '这道工序更新后删除，原来的设备、人员指定随之去掉。' },
          message: '新工艺里已经没有这道工序，更新后删除。' },
      ],
      choice_counts: { total: 1, pending: 1 }, disposition_counts: { kept: 1, replaced: 1, added: 0, removed: 1 },
      external_groups: { before: [], after: [] },
      materials: [{ row_key: 'rk-1', business_code: 'MAT-1', label: '钢板', sequence: 30, handling: 'choose', target_key: null, chosen: false }],
      material_targets: [{ target_key: 't5', sequence: 5, label: '下料' }, { target_key: 't10', sequence: 10, label: '车削' }, { target_key: 't20', sequence: 20, label: '铣削' }],
      problems: [
        { code: 'choice_missing', message: '第 20 道（铣削）工艺改了，批次也改过这道工序或改过数量，请选用新工艺还是保留批次现状。' },
        { code: 'material_choice_missing', message: '物料“钢板”用在第 30 道，这道工序更新后会删除。请选它改用在哪道工序，或改为开工前用料。' },
      ],
      warnings: [], can_confirm: false, preview_ref: null, expires_at: null, write_context: null,
    };
    const repreviews = [], onRepreview = input => { hostSyncDraft = input; repreviews.push(clone(input)); };
    const assignmentItems = (tree, title) => nodes(find(tree, 'section', props => props['aria-label'] === title)).filter(node => node.type === 'li').map(text);
    const syncRow = (tree, sequence) => nodes(tree).filter(node => node.type === 'tr' && text(node.props.children[0]) === String(sequence))[0];
    const afterCell = (tree, sequence) => text(syncRow(tree, sequence).props.children[2]);
    const summaryText = tree => text(find(tree, 'div', props => props.className === 'batch-sync-summary'));
    const blockedSync = renderPreview('sync_confirm', syncPreview, { onRepreview });
    assert.ok(find(blockedSync, 'div', props => props['data-issues']), '首次无票活跃预检正常渲染 data-issues');
    assert.match(text(blockedSync), /第 20 道（铣削）工艺改了，批次也改过这道工序或改过数量，请选用新工艺还是保留批次现状。/, '问题照常列出');
    assert.match(text(blockedSync), /物料“钢板”用在第 30 道/);
    assert.doesNotMatch(text(blockedSync), /确认后按上表更新/, '整批不能提交时不写“确认后将……”');
    noCheckbox(blockedSync);
    assert.equal(confirmButton(blockedSync, '确认更新工序').props.disabled, true);
    assert.equal(confirmButton(blockedSync, '确认更新工序').props.reason, cannotConfirm);
    assert.equal(summaryText(blockedSync), '保留 1 道按新工艺替换 1 道新增 0 道删除 1 道由你选择 1 道，还有 1 道待选择');
    assert.equal(afterCell(blockedSync, 5), '下料 · 自制换型 1 / 单件 0.2', '保留的工序画确认后的样子');
    assert.equal(afterCell(blockedSync, 10), '车削 · 自制换型 1 / 单件 0.3');
    assert.equal(afterCell(blockedSync, 20), '待选择选“用新工艺”：磨削 · 自制换型 0.5 / 单件 0.2选“保留批次现状”：铣削 · 自制换型 1.25 / 单件 0.2', '还没选的并列两种选择各自的样子');
    assert.equal(afterCell(blockedSync, 30), '删除');
    assert.deepEqual(assignmentItems(blockedSync, '更新时清除'), ['第 10 道（车削）：设备 M1。原来指定的设备、人员不再适用：设备 M1 不能做这个工种。按新工艺替换后不带指定，更新后请重新指定。',
      '第 30 道（钻孔）：设备 M3。这道工序更新后删除，原来的设备、人员指定随之去掉。'], '随工序删除而消失的指定也列为清除');
    assert.deepEqual(assignmentItems(blockedSync, '看选择而定'), ['第 20 道（铣削）：设备 M2。选“保留批次现状”时原来的设备、人员指定照旧；选“用新工艺”时不再适用：这道工序的归属或工种变了。选用新工艺后请重新指定。'],
      '还没选的工序不宣告“更新时清除”');
    assert.doesNotMatch(text(blockedSync), /没有需要清除的设备或人员指定/);
    const radios = tree => nodes(tree).filter(node => node.type === 'input' && node.props.name === 'sync-choice-o20');
    assert.deepEqual(radios(blockedSync).map(node => node.props.checked), [false, false], '还没选时两项都不勾');
    assert.equal(guardCalls.at(-1).dirty, false, '还没做选择不算草稿');
    const keepBatch = nodes(blockedSync).find(node => node.type === 'label' && text(node) === '保留批次现状');
    find(keepBatch, 'input').props.onChange();
    const afterFirstChoice = renderPreview('sync_confirm', syncPreview, { onRepreview, confirmable: false, loading: true });
    assert.deepEqual(radios(afterFirstChoice).map(node => node.props.checked), [false, true], '点选后立刻反映在草稿单选上，不等重检回包');
    assert.equal(guardCalls.at(-1).dirty, true, '首次选择在途即算草稿受离开保护');
    assert.equal(confirmButton(afterFirstChoice, '确认更新工序').props.reason, '正在重新预检，请稍候。');
    assert.match(text(afterFirstChoice), /当前显示的是上次预检结果/);
    assert.doesNotMatch(text(afterFirstChoice), /确认后按上表更新/);
    // 503/断连失败后 confirmable 仍为 false，提供「重新预检」按当前完整草稿重试；继续选用料时合并已有工序选择。
    const failedSync = renderPreview('sync_confirm', syncPreview, { onRepreview, confirmable: false, loading: false });
    assert.equal(confirmButton(failedSync, '确认更新工序').props.reason, '当前预检已失效，请点「重新预检」重新核对。');
    assert.equal(confirmButton(failedSync, '重新预检').props.disabled, false);
    find(failedSync, 'select', props => props['aria-label'] === 'MAT-1更新后用在').props.onChange({ target: { value: '__start__' } });
    assert.deepEqual(repreviews, [{ choices: { o20: 'keep_batch' }, materials: {} }, { choices: { o20: 'keep_batch' }, materials: { 'rk-1': null } }]);
    const failedBoth = renderPreview('sync_confirm', syncPreview, { onRepreview, confirmable: false, loading: false });
    assert.equal(find(failedBoth, 'select', props => props['aria-label'] === 'MAT-1更新后用在').props.value, '__start__');
    confirmButton(failedBoth, '重新预检').props.onClick();
    assert.deepEqual(repreviews[2], { choices: { o20: 'keep_batch' }, materials: { 'rk-1': null } }, '点「重新预检」按当前完整草稿重试');
    // 重新预检发布成功：问题清空、签了写票；第 20 道确认后保留批次现状（candidates 为 null），指定照旧；全部选完后摘要不再出现待办话，
    // 设备人员指定只剩确认后清除的；做过的选择是确认窗的草稿，自动预检成功后照样受离开保护。再改用料去处时交出完整选择。
    const chosen = clone(syncPreview);
    Object.assign(chosen.changes[2], { choice: 'keep_batch', disposition: 'kept', after: chosen.changes[2].candidates.keep_batch, candidates: null,
      assignment: { ...chosen.changes[2].assignment, handling: 'keep', message: null } });
    Object.assign(chosen.materials[0], { chosen: true, target_key: null });
    Object.assign(chosen, { choice_counts: { total: 1, pending: 0 }, disposition_counts: { kept: 2, replaced: 1, added: 0, removed: 1 },
      problems: [], can_confirm: true, preview_ref: 'p'.repeat(32), expires_at: validExpiry(), write_context: signed });
    hostSubmittedSync = hostSyncDraft;
    const readySync = renderPreview('sync_confirm', chosen, { onRepreview });
    assert.equal(summaryText(readySync), '保留 2 道按新工艺替换 1 道新增 0 道删除 1 道由你选择 1 道，已全部选择');
    assert.doesNotMatch(text(readySync), /待选择/, '选完后不再出现待选择');
    assert.equal(afterCell(readySync, 20), '铣削 · 自制换型 1.25 / 单件 0.2', '选了保留批次现状，更新后就是本批现值');
    assert.deepEqual(assignmentItems(readySync, '更新时清除').length, 2);
    assert.equal(find(readySync, 'section', props => props['aria-label'] === '看选择而定'), undefined);
    assert.equal(guardCalls.at(-1).dirty, true, '做过选择，自动预检成功后仍受离开保护');
    assert.equal(find(readySync, 'select', props => props['aria-label'] === 'MAT-1更新后用在').props.value, '__start__');
    assert.equal(confirmButton(readySync, '确认更新工序').props.disabled, false);
    assert.equal(confirmButton(readySync, '确认更新工序').props.reason, '');
    assert.match(text(readySync), /确认后按上表更新/);
    assert.equal(confirmButton(readySync, '重新预检'), undefined, '当前预检可确认且未过期时不显示重新预检');
    noCheckbox(readySync);
    // 写票过期后隐藏“确认后按上表更新”，禁用原因指向「重新预检」，并给出可点击的「重新预检」按钮。
    const expiredChosen = { ...chosen, expires_at: '2000-01-01T00:00:00', write_context: { ...signed, expires_at: '2000-01-01T00:00:00' } };
    const expiredSync = renderPreview('sync_confirm', expiredChosen, { onRepreview });
    assert.doesNotMatch(text(expiredSync), /确认后按上表更新/, '写票到期后不显示“确认后按上表更新”');
    assert.equal(confirmButton(expiredSync, '确认更新工序').props.disabled, true);
    assert.equal(confirmButton(expiredSync, '确认更新工序').props.reason, '当前预检已过期，请点「重新预检」重新核对。');
    assert.equal(confirmButton(expiredSync, '重新预检').props.disabled, false);
    // done（确认已成功，含刷新保存结果失败留窗）与 command.unconfirmed 下隐藏“确认后按上表更新”、“请点「重新预检」重新核对”和「重新预检」按钮；
    // subjectRetired=true 后同步窗禁用首次确认、隐藏重检并放行关闭，但保留 unconfirmed 重放。
    for (const [label, extra] of [
      ['done+valid', { command: commandStub({ phase: 'done', busy: false, unconfirmed: false, result: { receipt_ref: 'r'.repeat(32) } }) }],
      ['done+stale', { confirmable: false, command: commandStub({ phase: 'done', busy: false, unconfirmed: false, result: { receipt_ref: 'r'.repeat(32) } }) }],
      ['unconfirmed+valid', { command: commandStub({ phase: 'rejected', busy: false, unconfirmed: true }) }],
      ['unconfirmed+stale', { confirmable: false, command: commandStub({ phase: 'rejected', busy: false, unconfirmed: true }) }],
    ]) {
      const targetPreview = label.includes('valid') ? chosen : expiredChosen;
      const tree = renderPreview('sync_confirm', targetPreview, { onRepreview, ...extra });
      assert.doesNotMatch(text(tree), /确认后按上表更新/, label + ': 不显示“确认后按上表更新”');
      assert.doesNotMatch(text(tree), /请点「重新预检」重新核对/, label + ': 不显示“请点「重新预检」重新核对”');
      assert.doesNotMatch(text(tree), /由你选择的工序请逐道选择/, label + ': 非交互态不显示选择操作指引');
      assert.doesNotMatch(text(tree), /请选择用新工艺还是保留批次现状/, label + ': 非交互态隐藏待选行催选说明');
      assert.match(text(tree), /内容不变和保留批次修改的工序沿用原来的工序编号、设备人员指定和用料绑定。/, label + ': 保留客观事实说明');
      assert.match(text(tree), /新工艺里已经没有这道工序，更新后删除。/, label + ': 保留非选择行客观说明');
      assert.equal(confirmButton(tree, '重新预检'), undefined, label + ': 不显示「重新预检」按钮');
      if (label.startsWith('unconfirmed')) {
        assert.equal(confirmButton(tree, '确认更新工序').props.disabled, false, label + ': 保留原键重放按钮');
        assert.equal(confirmButton(tree, '确认更新工序').props.reason, '');
      }
    }
    const retiredSync = renderPreview('sync_confirm', syncPreview, { onRepreview, confirmable: false, subjectRetired: true });
    assert.equal(confirmButton(retiredSync, '确认更新工序').props.disabled, true, '退役后禁用首次确认');
    assert.equal(confirmButton(retiredSync, '确认更新工序').props.reason, '该批次已不存在，请关闭后返回批次列表。');
    assert.equal(confirmButton(retiredSync, '重新预检'), undefined, '退役后隐藏「重新预检」');
    assert.doesNotMatch(text(retiredSync), /确认后按上表更新/);
    assert.doesNotMatch(text(retiredSync), /请点「重新预检」重新核对/);
    assert.doesNotMatch(text(retiredSync), /由你选择的工序请逐道选择/);
    assert.doesNotMatch(text(retiredSync), /请选择用新工艺还是保留批次现状/);
    assert.equal(find(retiredSync, 'div', props => props['data-issues']), undefined, '退役后隐藏旧待选阻塞问题列表');
    assert.doesNotMatch(text(retiredSync), /请选用新工艺还是保留批次现状/);
    assert.doesNotMatch(text(retiredSync), /物料“钢板”用在第 30 道/);
    assert.ok(radios(retiredSync).every(node => node.props.disabled === true), '退役后禁用单选控件');
    assert.equal(find(retiredSync, 'select', props => props['aria-label'] === 'MAT-1更新后用在').props.disabled, true, '退役后禁用用料下拉控件');
    assert.ok(confirmButton(retiredSync, '关闭'), '退役后关闭按钮改为「关闭」');
    assert.equal(guardCalls.at(-1).dirty, false, '退役且无未决提交时不阻拦关闭');
    const retiredUnconfirmedSync = renderPreview('sync_confirm', expiredChosen, {
      onRepreview, subjectRetired: true, command: commandStub({ phase: 'rejected', busy: false, unconfirmed: true }),
    });
    assert.equal(confirmButton(retiredUnconfirmedSync, '确认更新工序').props.disabled, false, '退役后仍保留未决重放');
    find(readySync, 'select', props => props['aria-label'] === 'MAT-1更新后用在').props.onChange({ target: { value: 't10' } });
    assert.deepEqual(repreviews[3], { choices: { o20: 'keep_batch' }, materials: { 'rk-1': 't10' } });
    assert.equal(confirmButton(renderPreview('sync_confirm', chosen, { confirmable: false, loading: true }), '确认更新工序').props.reason, '正在重新预检，请稍候。');
    // 选了新工艺：计入按新工艺替换（candidates 为 null）；原指定带得上时写“带到新工序”。外协段把还要看选择才落定的工序列为待选择。
    const replaced = clone(syncPreview);
    Object.assign(replaced.changes[2], { choice: 'use_template', disposition: 'replaced', after: replaced.changes[2].candidates.use_template, candidates: null,
      assignment: { ...replaced.changes[2].assignment, handling: 'keep', message: null } });
    Object.assign(replaced, { choice_counts: { total: 1, pending: 0 }, disposition_counts: { kept: 1, replaced: 2, added: 0, removed: 1 },
      external_groups: { before: [{ start_sequence: 50, end_sequence: 50, merge_mode: 'separate', total_days: null, member_sequences: [50], pending_sequences: [] }],
        after: [{ start_sequence: 50, end_sequence: 50, merge_mode: 'separate', total_days: null, member_sequences: [], pending_sequences: [50] }] } });
    hostSubmittedSync = hostSyncDraft;
    const replacedSync = renderPreview('sync_confirm', replaced, { onRepreview });
    assert.equal(summaryText(replacedSync), '保留 1 道按新工艺替换 2 道新增 0 道删除 1 道由你选择 1 道，已全部选择');
    assert.match(text(syncRow(replacedSync, 20)), /原指定的设备 M2带到新工序。/);
    const segmentCells = nodes(find(replacedSync, 'section', props => props['aria-label'] === '外协段更新前后对照')).filter(node => node.type === 'li').map(text);
    assert.deepEqual(segmentCells, ['工序 50 至 50；成员：50；按各工序周期分别计算', '工序 50 至 50；待选择：第 50 道；按各工序周期分别计算'], '未决的独立外协段不从更新后消失');
    // 宿主剪枝后 syncDraft !== submittedSync（即使 confirmable 为 true 且 can_confirm 为 false、窗内 0 个选择控件）：
    // 草稿清空、确认禁用且原因指向「重新预检」、显示并启用「重新预检」、不显示“确认后按上表更新”。
    const prunedPreview = clone(chosen);
    prunedPreview.changes[2] = { ...prunedPreview.changes[2], outcome: 'keep', choice: null, disposition: 'kept' };
    prunedPreview.materials = [];
    prunedPreview.material_targets = [{ target_key: 't5', sequence: 5, label: '下料' }];
    prunedPreview.can_confirm = false; prunedPreview.preview_ref = null; prunedPreview.expires_at = null; prunedPreview.write_context = null;
    prunedPreview.problems = [{ code: 'choice_unexpected', message: '提交的工序选择里有不需要选的工序，资料可能已变化。请按这次预检重新选择。' }];
    hostSubmittedSync = hostSyncDraft;
    hostSyncDraft = { choices: {}, materials: {} };
    const afterPrune = renderPreview('sync_confirm', prunedPreview, { onRepreview, confirmable: true });
    assert.equal(guardCalls.at(-1).dirty, false, '全部旧键清理后草稿为空');
    assert.equal(confirmButton(afterPrune, '确认更新工序').props.disabled, true);
    assert.equal(confirmButton(afterPrune, '确认更新工序').props.reason, '当前预检与当前选择不一致，请点「重新预检」重新核对。');
    assert.equal(confirmButton(afterPrune, '重新预检').props.disabled, false, '剪枝后 0 个选择控件仍显示并启用「重新预检」');
    assert.doesNotMatch(text(afterPrune), /确认后按上表更新/);
    // 没有任何指定要清除或待定时才说没有。
    const quiet = clone(chosen); quiet.changes = quiet.changes.map(row => ({ ...row, assignment: null }));
    hostSubmittedSync = hostSyncDraft;
    assert.match(text(renderPreview('sync_confirm', quiet, { onRepreview })), /没有需要清除的设备或人员指定。/);

    // 批量生成工序：三组计数与逐批原因；没有可生成的批次时后端不签写票，只供查看，不出现勾选、确认禁用并写明原因。
    const generation = { operation: 'batch.bulk_confirm', action: 'generate_operations', preview_ref: null, count: 2,
      groups: { generate: 0, has_operations: 1, template_incomplete: 1 }, warnings: [], can_confirm: false, expires_at: null, write_context: null,
      rows: [{ entity_ref: batchRef, business_code: 'B001', group: 'has_operations', reason: '这个批次已经有工序，没有重复生成；要按新工艺更新，请到批次详情更新工序。' },
        { entity_ref: operationRef, business_code: 'B002', group: 'template_incomplete', reason: '零件工艺的工时还没齐，请先到工艺详情查看具体缺项，补齐并保存。' }] };
    const generationTree = renderPreview('bulk_confirm', generation);
    assert.match(text(generationTree), /将生成工序 0 批已有工序，跳过 1 批工艺未齐，跳过 1 批/);
    assert.match(text(generationTree), /B002工艺未齐，跳过零件工艺的工时还没齐/);
    assert.match(text(generationTree), /这次没有可以生成工序的批次，只供查看/);
    noCheckbox(generationTree);
    assert.equal(confirmButton(generationTree, '确认生成工序').props.disabled, true);
    assert.equal(confirmButton(generationTree, '确认生成工序').props.reason, cannotConfirm);
    const generating = clone(generation);
    Object.assign(generating, { groups: { generate: 1, has_operations: 1, template_incomplete: 0 }, can_confirm: true, preview_ref: 'p'.repeat(32), expires_at: validExpiry(), write_context: signed });
    generating.rows[1] = { entity_ref: operationRef, business_code: 'B002', group: 'generate', reason: null };
    const generatingTree = renderPreview('bulk_confirm', generating);
    assert.match(text(generatingTree), /B002将生成工序按零件工艺生成工序/);
    assert.equal(confirmButton(generatingTree, '确认生成工序').props.disabled, false);
    // 批量窗口把所选批量动作交给完成提示；其余预检窗不覆盖，完成提示按命令自身的动作取词。
    assert.equal(feedbackActions.at(-1), 'generate_operations');
    renderPreview('split_confirm', null);
    assert.equal(feedbackActions.at(-1), null);

    // 详情拆批：先填数量再预检。空数量按最多可拆数量预检，填错不发预检、错误标在数量框，改数量交宿主撤下旧预检；还没预检时确认按钮禁用。
    // 填了数量就是确认窗的草稿，离开前提醒（与基础信息等编辑窗同一套判断）。
    const splitCalls = [], splitEdits = [], invalidQuantity = '请填写有效的数量。有物料需求时，数量留空按最多可拆数量预检；没有物料需求时必须填写。';
    const splitExtra = { onRepreview: input => splitCalls.push(clone(input)), onEdit: () => splitEdits.push(1) };
    let splitTree = renderPreview('split_confirm', null, splitExtra);
    assert.equal(confirmButton(splitTree, '确认拆批').props.reason, '请先预检可开工数量。');
    assert.equal(guardCalls.at(-1).dirty, false, '还没填数量不算草稿');
    const quantityField = find(splitTree, 'label', props => props.path === 'quantity');
    assert.equal(quantityField.props.label, '拆出数量');
    assert.equal(quantityField.props.hint, '有物料需求时，数量留空按最多可拆数量预检；没有物料需求时必须填写。');
    noCheckbox(splitTree);
    confirmButton(splitTree, '预检可开工数量').props.onClick();
    const quantityBox = tree => find(tree, 'input', props => props.inputMode === 'numeric');
    quantityBox(splitTree).props.onChange({ target: { value: '三件' } });
    splitTree = renderPreview('split_confirm', null, splitExtra);
    assert.equal(guardCalls.at(-1).dirty, true, '填了数量即受离开保护');
    confirmButton(splitTree, '预检可开工数量').props.onClick();
    splitTree = renderPreview('split_confirm', null, splitExtra);
    assert.equal(find(splitTree, 'label', props => props.path === 'quantity').props.error.message, invalidQuantity);
    quantityBox(splitTree).props.onChange({ target: { value: '4' } });
    confirmButton(renderPreview('split_confirm', null, splitExtra), '预检可开工数量').props.onClick();
    assert.deepEqual(splitCalls, [{ quantity: null }, { quantity: 4 }]);
    assert.equal(splitEdits.length, 2);
    // 运行页拆批面板与详情拆批窗共用这一种数量解析：留空按最多可拆数量预检，十进制数照收，0x10 这类写法同样标成数量框错误。
    const { readSplitQuantity } = extraEnv.getMod('BatchPreviewBodies.jsx');
    assert.deepEqual(JSON.parse(JSON.stringify(readSplitQuantity('  '))), { quantity: null, invalid: null });
    assert.deepEqual(JSON.parse(JSON.stringify(readSplitQuantity(' 2.5 '))), { quantity: 2.5, invalid: null });
    ['0x10', '三件', 'Infinity'].forEach(value => {
      const read = readSplitQuantity(value);
      assert.equal(read.quantity, null, value);
      assert.deepEqual(JSON.parse(JSON.stringify(read.invalid.fields)), [{ path: 'quantity', message: invalidQuantity }], value);
    });
    // 拆批预检分开给两个数：可开工数量（截至所选日全部用料够做几件，无料批为 null）与最多可拆数量（原批至少留 1 件）。
    // 物料份额是后端实际写入的值，按详情口径原样显示；已有到料与分次到料分开列，页面不相加。
    const splitPlan = { entity_ref: batchRef, operation: 'batch.split_confirm', preview_ref: 'p'.repeat(32), expires_at: validExpiry(), source_code: 'B001', child_code: 'B001-1', child_tier: 'sub',
      has_materials: true, original_quantity: 10, quantity: 4, remaining_quantity: 6, startable_quantity: 10, maximum_quantity: 9, as_of_date: '2026-10-18', warnings: [], can_confirm: true, write_context: signed,
      materials: [{ business_code: 'MAT-1', label: '钢板', source_required: 0.6, child_required: 0.4, child_available: 0.1, source_available: 0.2,
        child_arrivals: [{ arrival_date: '2026-10-18', quantity: 0.3 }], source_arrivals: [{ arrival_date: '2026-10-18', quantity: 0.1 }, { arrival_date: '2026-10-20', quantity: 0.3 }] }] };
    const planTree = renderPreview('split_confirm', splitPlan, splitExtra);
    assert.match(text(planTree), /B001 原有 10 件：B001-1 先做 4 件，原批保留 6 件。/);
    assert.match(text(planTree), /这次拆出的是分卡，编为 B001-1。/);
    assert.match(text(planTree), /按 2026-10-18 前的到料，可开工数量 10 件。原批要至少留 1 件，最多可拆数量 9 件。/);
    const shareCells = nodes(find(planTree, 'table', props => props['aria-label'] === '拆分物料分配')).filter(node => node.type === 'td').map(text);
    assert.deepEqual(shareCells, ['MAT-1 · 钢板', '0.4', '0.6', '已有到料 0.1；分次到料 2026-10-18 0.3', '已有到料 0.2；分次到料 2026-10-18 0.1、2026-10-20 0.3'],
      '到料逐笔列出，不在页面相加（0.1 + 0.3 不会显示成 0.4000000000000001）');
    assert.equal(confirmButton(planTree, '确认拆批').props.disabled, false);
    noCheckbox(planTree);
    const plainPlan = { ...splitPlan, has_materials: false, materials: [], startable_quantity: null, maximum_quantity: 9 };
    const plainTree = renderPreview('split_confirm', plainPlan, splitExtra);
    assert.equal(find(plainTree, 'table', props => props['aria-label'] === '拆分物料分配'), undefined, '没有物料需求时不列物料分配');
    assert.doesNotMatch(text(plainTree), /可开工数量 /, '无料批不显示可开工数量');
    assert.match(text(plainTree), /原批要至少留 1 件，最多可拆数量 9 件。/);
    assert.match(text(plainTree), /这个批次没有物料需求，按填写的数量拆出。/);
    assert.equal(confirmButton(renderPreview('split_confirm', splitPlan, { ...splitExtra, confirmable: false }), '确认拆批').props.reason, '当前预检已失效，请重新点「预检可开工数量」。');
    // 批次退役后详情拆批窗禁用数量输入、「预检可开工数量」与首次确认。
    const retiredSplitTree = renderPreview('split_confirm', splitPlan, { ...splitExtra, subjectRetired: true });
    assert.equal(quantityBox(retiredSplitTree).props.disabled, true, '退役后拆批数量框禁用');
    assert.equal(confirmButton(retiredSplitTree, '预检可开工数量').props.disabled, true, '退役后禁用「预检可开工数量」');
    assert.equal(confirmButton(retiredSplitTree, '确认拆批').props.disabled, true, '退役后禁用首次「确认拆批」');
    assert.equal(confirmButton(retiredSplitTree, '确认拆批').props.reason, '该批次已不存在，请关闭后返回批次列表。');
    assert.equal(confirmButton(renderPreview('split_confirm', splitPlan, {
      ...splitExtra, subjectRetired: true, command: commandStub({ phase: 'rejected', busy: false, unconfirmed: true }),
    }), '确认拆批').props.disabled, false, '退役后拆批未决重放仍可用');

    // 撤销拆批：归还数量、原批前后数量、物料归并前后与要复核的行、要删除的工序及其指定。齐套照后端分开的两个结论说：
    // 撤销后详情与列表显示的有效齐套（parent_display_ready_status，null 显示“待核对”）与落库的维护齐套标记。
    const unsplit = { entity_ref: batchRef, operation: 'batch.unsplit_confirm', preview_ref: 'p'.repeat(32), expires_at: validExpiry(), child_code: 'B001-1', parent_ref: operationRef, parent_code: 'B001',
      returned_quantity: 4, parent_quantity_before: 6, parent_quantity: 10, parent_ready_status: 'no', parent_display_ready_status: null, deleted_operation_count: 3, warnings: [], can_confirm: true, write_context: signed,
      materials: [{ business_code: 'MAT-1', label: '钢板', sequence: null,
        parent: { required_quantity: 6, available_quantity: 0, arrivals: [{ arrival_date: '2026-10-20', quantity: 6 }] }, child: null,
        after: { required_quantity: 6, available_quantity: 0, arrivals: [{ arrival_date: '2026-10-20', quantity: 6 }] }, review_required: true }] };
    const unsplitTree = renderPreview('unsplit_confirm', unsplit);
    assert.match(text(unsplitTree), /B001-1 的 4 件归回 B001：原批 6 件 → 10 件。/);
    assert.match(text(unsplitTree), /撤销后删除 B001-1 和它的 3 道工序，这些工序上的设备、人员指定一并删除。/);
    assert.match(text(unsplitTree), /撤销后 B001 的齐套显示为待核对；维护齐套标记为未齐套。/, '预告页面将显示的有效齐套，维护标记另标');
    assert.match(text(unsplitTree), /开工前用料需求 6 · 已有到料 0；分次到料 2026-10-20 6无需求 6 · 已有到料 0；分次到料 2026-10-20 6需复核/);
    assert.match(text(unsplitTree), /1 条物料需求归并后要复核需求量/);
    assert.match(text(renderPreview('unsplit_confirm', { ...unsplit, parent_display_ready_status: 'yes', parent_ready_status: 'yes', materials: [] })),
      /齐套显示为齐套；维护齐套标记为齐套。/);
    assert.equal(confirmButton(unsplitTree, '确认撤销拆批').props.disabled, false);
    noCheckbox(unsplitTree);
    extraEnv.h.unmount();

    // BatchForms Preview 依据 write_context.expires_at 过期后双锁删除勾选框与非 unconfirmed 确认按钮，但保持 unconfirmed 重放出口可用。
    const delEnv = environment();
    delEnv.context.__wbRuntime.setStubs({
      'BatchControls.jsx': { BaseFields: () => null, display: (_k, v) => String(v || ''), rawDateEntry: () => null, rawDateEntries: () => null },
      'ResourceForms.jsx': { Feedback: () => null },
      'ResourceControls.jsx': {
        Button: props => delEnv.h.React.createElement('button', props, props.children),
        Modal: props => delEnv.h.React.createElement('div', props, props.children, props.footer),
        ErrorBox: () => null,
        Issues: () => null,
      },
      'WorkbenchGuards.js': { useDirtyGuard: () => 'owner', confirmLeave: async () => true },
      'WorkbenchTerms.js': { operation_sources: { internal: '自制', external: '外协' }, execution_states: { unreported: '未报工' } },
      'WorkbenchFormat.js': { hours: String, number: String },
    });
    vm.runInContext(extraBuilt.outputs[0].code, delEnv.context, { filename: extraBuilt.outputs[0].path });
    const { Preview: DelPreview } = delEnv.getMod('BatchForms.jsx');
    const expiredDeletePreview = {
      operation: 'batch.bulk_confirm', preview_ref: 'p'.repeat(32), action: 'delete', count: 2,
      write_context: { ...previewContext, expires_at: '2000-01-01T00:00:00' }, expires_at: '2000-01-01T00:00:00', can_confirm: true,
      rows: [{ entity_ref: batchRef, before: full, after: null }, { entity_ref: 'e'.repeat(48), before: full, after: null }], warnings: [],
    };
    // 单条删除没有勾选框，危险色的「确认删除」就是确认（过期时照样锁住）。
    const singleTree = expand(delEnv.h.render(() => DelPreview({
      action: 'bulk_confirm', preview: { ...expiredDeletePreview, count: 1, rows: expiredDeletePreview.rows.slice(0, 1) }, confirmable: true, loading: false, error: null,
      command: commandStub({ phase: 'idle', busy: false, unconfirmed: false, revoked: false }),
      onClose() {}, settlement: idleSettlement,
    })));
    assert.equal(find(singleTree, 'input', props => props.type === 'checkbox'), undefined, 'Single delete preview has no acknowledgement checkbox');
    assert.equal(find(singleTree, 'button', props => text(props.children) === '确认删除').props.disabled, true, 'Expired single delete preview still disables confirm');
    const expiredTree = expand(delEnv.h.render(() => DelPreview({
      action: 'bulk_confirm', preview: expiredDeletePreview, confirmable: true, loading: false, error: null,
      command: commandStub({ phase: 'idle', busy: false, unconfirmed: false, revoked: false }),
      onClose() {}, settlement: idleSettlement,
    })));
    assert.equal(find(expiredTree, 'input', props => props.type === 'checkbox').props.disabled, true, 'Expired preview disables acknowledgement checkbox');
    assert.equal(find(expiredTree, 'button', props => text(props.children) === '确认删除').props.disabled, true, 'Expired preview disables non-unconfirmed confirm button');
    let replayed = 0;
    const unconfirmedTree = expand(delEnv.h.render(() => DelPreview({
      action: 'bulk_confirm', preview: expiredDeletePreview, confirmable: true, loading: false, error: null,
      command: commandStub({ phase: 'rejected', busy: false, unconfirmed: true, revoked: false, replay() { replayed++; } }),
      onClose() {}, settlement: idleSettlement,
    })));
    const replayBtn = find(unconfirmedTree, 'button', props => text(props.children) === '确认删除');
    assert.equal(replayBtn.props.disabled, false, 'Unconfirmed command keeps replay button active even after preview expiry');
    replayBtn.props.onClick();
    assert.equal(replayed, 1);
    delEnv.h.unmount();

    const matEnv = environment();
    matEnv.context.__wbRuntime.setStubs({
      'BatchControls.jsx': { BaseFields: () => null, display: (_k, v) => String(v || ''), rawDateEntry: () => null, rawDateEntries: () => null },
      'ResourceForms.jsx': { Feedback: () => null },
      'ResourceControls.jsx': {
        Button: props => matEnv.h.React.createElement('button', props, props.children),
        Modal: props => matEnv.h.React.createElement('div', props, props.children, props.footer),
        ErrorBox: () => null,
        Field: props => matEnv.h.React.createElement('label', props, props.children),
        FieldCell: props => props.children,
        Pager: () => null,
        Issues: ({ issues }) => issues && issues.length ? matEnv.h.React.createElement('div', { 'data-issues': true }, issues.map(i => i.message).join('；')) : null,
      },
      'WorkbenchGuards.js': { useDirtyGuard: () => 'owner', confirmLeave: async () => true },
      'WorkbenchTerms.js': { refresh_latest: '刷新最新资料' },
      'shared/session/query.js': { useQuery: () => ({ loading: false, error: null, reload() {}, result: { meta: { snapshot_ref: 's' }, data: { page: { number: 1, size: 20, total: 0, pages: 1 }, entities: [] } } }) },
    });
    vm.runInContext(extraBuilt.outputs[1].code, matEnv.context, { filename: extraBuilt.outputs[1].path });
    const { BatchMaterialEditor: MatEditor } = matEnv.getMod('BatchMaterialEditor.jsx');
    const submittedPayloads = [];
    const matEntity = clone(full);
    // 详情物料行的问题只有到料日期原值不合法一种（core/services/workbench/batch/projection.py 的 date_text）：原值原样回显、行上标出。
    matEntity.materials.requirements = [{
      row_key: 'rk-cross', material_ref: 'e'.repeat(48), business_code: 'MAT-9', label: '特钢', unit: 'kg',
      required_quantity: 5, available_quantity: 2, operation_ref: null, review_required: false, ready_status: 'no',
      issues: [{ code: 'data_gap', message: '到料日期原值不合法，请核对。' }],
      arrivals: [{ arrival_date: '2026/10/18', quantity: 1 }],
    }, {
      row_key: 'rk-plain', material_ref: 'f'.repeat(48), business_code: 'MAT-8', label: '螺栓', unit: '件',
      required_quantity: 0.3, available_quantity: 0, operation_ref: null, review_required: false, ready_status: 'no', issues: [], arrivals: [],
    }];
    const matCommand = commandStub({ phase: 'idle', locked: false, clearRejection() {}, reset() {}, submit: async (_k, _a, _r, _c, payload) => { submittedPayloads.push(payload); } });
    // 编辑器从宿主的批次详情写入依据取开窗现值（真实 useWriteBasis，与宿主同一张拒绝登记表）。
    const { useWriteBasis: matBasisOf } = matEnv.getMod('shared/session/write-basis.js'), matSource = envelope(matEntity);
    const renderMatEditor = () => expand(matEnv.h.render(() => MatEditor({ basis: matBasisOf(matCommand.ledger, matSource), command: matCommand, onClose() {}, settlement: idleSettlement })));
    const matTree = renderMatEditor();
    assert(text(matTree).includes('到料日期原值不合法，请核对。'), 'BatchMaterialEditor renders material row issues');
    assert.deepEqual(['MAT-9需求量', 'MAT-9到料量'].map(label => find(matTree, 'input', props => props['aria-label'] === label).props.value), ['5', '2'],
      '需求量与已有到料按详情同一种写法放进输入框');
    assert.equal(find(matTree, 'input', props => props['aria-label'] === 'MAT-8需求量').props.value, '0.3');
    const stageSelect = find(matTree, 'select', props => props['aria-label'] === 'MAT-9使用工序');
    assert.equal(stageSelect.props.value, '', 'operation_ref 为空的行选中“开工前用料”');
    await find(matTree, 'form').props.onSubmit({ preventDefault() {} });
    assert.strictEqual(submittedPayloads[0].rows[0].operation_ref, null, '没改用料工序也按当前选择提交（开工前为 null）');
    assert.equal(Object.prototype.hasOwnProperty.call(submittedPayloads[0].rows[0], 'arrivals'), false, '既有行未改分次到料时不提交 arrivals 键');
    assert.equal(Object.prototype.hasOwnProperty.call(submittedPayloads[0].rows[1], 'arrivals'), false, '既有空到料行未改动时同样省略 arrivals 键');
    stageSelect.props.onChange({ target: { value: operationRef } });
    let updatedMatTree = renderMatEditor();
    await find(updatedMatTree, 'form').props.onSubmit({ preventDefault() {} });
    assert.strictEqual(submittedPayloads[1].rows[0].operation_ref, operationRef, '选了本批工序就提交这道工序');
    assert.equal(Object.prototype.hasOwnProperty.call(submittedPayloads[1].rows[0], 'arrivals'), false, '仅改用料工序仍省略 arrivals 键');
    // 只改需求量不改分次到料：仍省略 arrivals；修改分次到料后才校验并提交 arrivals。
    find(updatedMatTree, 'input', props => props['aria-label'] === 'MAT-9需求量').props.onChange({ target: { value: '6' } });
    updatedMatTree = renderMatEditor();
    await find(updatedMatTree, 'form').props.onSubmit({ preventDefault() {} });
    assert.equal(submittedPayloads[2].rows[0].required_quantity, 6);
    assert.equal(Object.prototype.hasOwnProperty.call(submittedPayloads[2].rows[0], 'arrivals'), false, '仅改需求量未改分次到料时省略 arrivals 键');
    find(updatedMatTree, 'input', props => props['aria-label'] === 'MAT-9第1次到料日期').props.onChange({ target: { value: '2026-10-18' } });
    updatedMatTree = renderMatEditor();
    find(updatedMatTree, 'input', props => props['aria-label'] === 'MAT-9第1次到料数量').props.onChange({ target: { value: '2' } });
    updatedMatTree = renderMatEditor();
    await find(updatedMatTree, 'form').props.onSubmit({ preventDefault() {} });
    assert.deepEqual(clone(submittedPayloads[3].rows[0].arrivals), [{ arrival_date: '2026-10-18', quantity: 2 }], '修改分次到料后提交最新 arrivals');
    assert.equal(Object.prototype.hasOwnProperty.call(submittedPayloads[3].rows[1], 'arrivals'), false, '未动的兄弟既有行仍省略 arrivals 键');
    // 移除已有需求：只点名登记过到料的那几条，说清它们的初始到料和分日到料随需求一并删除。
    const removeButton = (tree, index) => nodes(tree).filter(node => node.type === 'button' && text(node) === '移除需求')[index];
    let removeTree = renderMatEditor();
    removeButton(removeTree, 1).props.onClick();
    removeTree = renderMatEditor();
    assert.match(text(removeTree), /本次将移除 1 条已有需求，请核对后保存。/);
    assert.doesNotMatch(text(removeTree), /一并删除/, '没登记到料的需求不提到料删除');
    removeButton(removeTree, 0).props.onClick();
    removeTree = renderMatEditor();
    assert.match(text(removeTree), /本次将移除 2 条已有需求，请核对后保存。其中“MAT-9 · 特钢”已登记到料，移除后这条需求的初始到料和分日到料会一并删除。/);
    matEnv.h.unmount();

    // 撤出登记：接入 WorkbenchHandlerMemory.useFormMemory()，开窗预填且预填本身不算草稿；修改经办人或填写撤出原因即算草稿；
    // 服务端确收（committed）用冻结提交的经办人写回一次记忆，被拒或未决绝不写，写入失败显示 memory.notice。
    const { memoryStorage } = require('../_support/memory_storage.cjs');
    const withdrawBuilt = compile({ sources: ['WorkbenchHandlerMemory.js', 'BatchWithdrawDialog.jsx'].map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })) });
    const wdEnv = environment(), wdGuards = [];
    const wdStorage = memoryStorage([['aps_workbench_handler_v1', '王班长']]);
    wdEnv.window.localStorage = wdStorage;
    wdEnv.context.__wbRuntime.setStubs({
      'ResourceForms.jsx': { Feedback: () => null }, 'shared/ui/SavedResult.jsx': { SavedResult: 'saved-result' },
      'ResourceControls.jsx': {
        Button: props => wdEnv.h.React.createElement('button', props, props.children),
        Modal: props => wdEnv.h.React.createElement('div', props, props.children, props.footer),
        Field: props => wdEnv.h.React.createElement('label', props, props.children, props.hint ? wdEnv.h.React.createElement('span', { className: 'fhint' }, props.hint) : null),
        focusFirstInvalid: () => false,
      },
      'WorkbenchGuards.js': { useDirtyGuard: options => { wdGuards.push(options); return 'owner'; }, confirmLeave: async () => true },
    });
    withdrawBuilt.outputs.forEach(out => vm.runInContext(out.code, wdEnv.context, { filename: out.path }));
    const { BatchWithdrawDialog } = wdEnv.getMod('BatchWithdrawDialog.jsx');
    const withdrawals = [];
    const wdCommand = commandStub({ phase: 'idle', busy: false, refreshing: false, unconfirmed: false, clearRejection() {},
      submit: async (...args) => { withdrawals.push(args); } });
    const { useWriteBasis: wdBasisOf } = wdEnv.getMod('shared/session/write-basis.js'), wdSource = envelope(inPlan);
    const renderWithdraw = () => expand(wdEnv.h.render(() => BatchWithdrawDialog({ basis: wdBasisOf(wdCommand.ledger, wdSource), subjectRetired: false,
      command: wdCommand, onClose() {}, settlement: idleSettlement })));
    let wdTree = renderWithdraw();
    assert.match(text(wdTree), /当前计划：在当前正式计划里（当前正式计划第 3 版）/, '窗里按详情口径显示当前计划');
    assert.match(text(wdTree), /撤出后不能撤销；要做时在排产里重新勾选这个批次；历史版本照常可以回看。/);
    assert.equal(find(wdTree, 'input').props.value, '王班长', '开窗自动按本机经办人记忆预填');
    assert.match(text(wdTree), /已按本机上次填写的经办人预填，可以直接改。/, '预填后展示记忆提示');
    assert.equal(confirmButton(wdTree, '确认撤出').props.reason, '请填写经办人和撤出原因。');
    assert.equal(wdGuards.at(-1).dirty, false, '预填经办人本身不算未保存草稿');
    find(wdTree, 'input').props.onChange({ target: { value: '张三' } });
    wdTree = renderWithdraw();
    assert.equal(wdGuards.at(-1).dirty, true, '修改了经办人即算草稿，离开前提醒');
    assert.equal(confirmButton(wdTree, '确认撤出').props.disabled, true, '只填经办人还不能确认');
    assert.equal(confirmButton(wdTree, '确认撤出').props.reason, '请填写经办人和撤出原因。');
    find(wdTree, 'textarea').props.onChange({ target: { value: '客户取消' } });
    wdTree = renderWithdraw();
    assert.equal(confirmButton(wdTree, '确认撤出').props.reason, '');
    find(wdTree, 'form').props.onSubmit({ preventDefault() {} });
    assert.deepEqual(clone(withdrawals.map(args => [args[1], args[2], args[3].write_token, args[4]])),
      [['withdraw', batchRef, 'latest-batch', { declared_operator: '张三', reason: '客户取消' }]]);
    assert.equal(wdStorage.getItem('aps_workbench_handler_v1'), '王班长', '提交未确收前绝不覆写本机记忆');
    // 后端判写票过期（409）后，命令会话把这张票登记为被拒：窗内填写保留，提示关窗重开，不再拿旧票重交，且不写记忆。
    wdCommand.ledger.reject('latest-batch');
    wdTree = renderWithdraw();
    assert.equal(confirmButton(wdTree, '确认撤出').props.reason, '批次资料已变化，请关闭后重新打开撤出，会先读取最新资料。');
    assert.equal(confirmButton(wdTree, '确认撤出').props.disabled, true);
    assert.equal(find(wdTree, 'input').props.value, '张三', '过期提示不清掉已填内容');
    assert.equal(wdGuards.at(-1).dirty, true);
    find(wdTree, 'form').props.onSubmit({ preventDefault() {} });
    assert.equal(withdrawals.length, 1, '旧票被拒后不再提交');
    assert.equal(wdStorage.getItem('aps_workbench_handler_v1'), '王班长', '写票被拒绝不写入本机记忆');
    // 撤出确收后和其他批次窗同一套保存关窗协议：宿主按回执做写后读结算，窗内用宿主交来的结算显示「刷新保存结果」（只重读），
    // 并按冻结提交值写入一次本机记忆。
    const wdSettlement = { ...idleSettlement, error: new Error('list failed') };
    Object.assign(wdCommand, { phase: 'done', intent: { kind: 'batch', action: 'withdraw', input: withdrawals[0][4] },
      result: { result: 'committed', receipt_ref: 'withdraw-receipt', data: {}, warnings: [] } });
    const wdDoneTree = expand(wdEnv.h.render(() => BatchWithdrawDialog({ basis: wdBasisOf(wdCommand.ledger, wdSource), subjectRetired: false,
      command: wdCommand, onClose() {}, settlement: wdSettlement })));
    wdEnv.h.flush();
    assert.equal(wdStorage.getItem('aps_workbench_handler_v1'), '张三', '服务端确收 committed 后按冻结提交经办人写入本机记忆');
    assert.equal(find(wdDoneTree, 'saved-result').props.settlement, wdSettlement, '撤出确收后窗内显示宿主的写后读结算');
    // 重读进行中锁住全部关闭入口：窗口锁定、关闭按钮不可点，关窗请求不交给宿主。
    let wdClosed = 0;
    const wdLoadingTree = expand(wdEnv.h.render(() => BatchWithdrawDialog({ basis: wdBasisOf(wdCommand.ledger, wdSource), subjectRetired: false,
      command: wdCommand, onClose() { wdClosed++; }, settlement: { ...idleSettlement, loading: true } })));
    wdEnv.h.flush();
    const wdModal = find(wdLoadingTree, 'div', props => 'locked' in props);
    assert.equal(wdModal.props.locked, true, '重读进行中撤出窗锁定');
    assert.equal(find(wdLoadingTree, 'button', props => text(props.children) === '关闭').props.disabled, true, '重读进行中关闭按钮不可点');
    await wdModal.props.onClose();
    assert.equal(wdClosed, 0, '重读进行中关窗请求不交给宿主');
    wdEnv.h.unmount();
    // 写入本机存储失败时，展示 memory.notice 但不影响已确认回执。
    const failStorage = memoryStorage([['aps_workbench_handler_v1', '王班长']]);
    failStorage.setItem = () => { throw new Error('quota'); };
    wdEnv.window.localStorage = failStorage;
    const failHooks = hooks(); wdEnv.context.React = failHooks.React;
    const failCmd = commandStub({ phase: 'done', busy: false, refreshing: false, unconfirmed: false,
      intent: { kind: 'batch', action: 'withdraw', input: { declared_operator: '李四', reason: '变更' } },
      result: { result: 'committed', receipt_ref: 'committed-fail-receipt', data: {}, warnings: [] } });
    const renderFail = () => expand(failHooks.render(() => BatchWithdrawDialog({ basis: wdBasisOf(failCmd.ledger, wdSource), subjectRetired: false,
      command: failCmd, onClose() {}, settlement: idleSettlement })));
    renderFail();
    failHooks.flush();
    assert.match(text(renderFail()), /本机经办人记忆无法写入，下次仍需手填。/, '本机存储写入失败时窗内展示 memory.notice');
    failHooks.unmount();
    // 撤出资格按窗里这份详情的 batch.withdraw 判：不在当前正式计划里的批次照后端原因挡住，填没填都一样。
    wdEnv.window.localStorage = memoryStorage();
    const wdIdle = commandStub({ phase: 'idle', busy: false, refreshing: false, unconfirmed: false, submit: async () => {} });
    const outHooks = hooks(); wdEnv.context.React = outHooks.React;
    const outTree = expand(outHooks.render(() => BatchWithdrawDialog({ basis: wdBasisOf(wdIdle.ledger, envelope(full)), subjectRetired: false,
      command: wdIdle, onClose() {}, settlement: idleSettlement })));
    assert.equal(confirmButton(outTree, '确认撤出').props.reason, '这个批次不在当前正式计划里，不需要撤出。');
    outHooks.unmount();

    // R2-M5：BatchControls / BatchForms / BatchFiles / PreflightBatchPicker 对存量非 YYYY-MM-DD 交期与齐套日期展示无效文案、附原值折叠说明，且未改旧日期时允许修改其他字段正常保存。
    const dateBuilt = compile({
      sources: ['BatchControls.jsx', 'BatchForms.jsx', 'BatchFiles.jsx', 'PreflightBatchPicker.jsx']
        .map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })),
    });
    const dateEnv = environment();
    dateEnv.context.__wbRuntime.setStubs({
      'ResourceForms.jsx': { Feedback: () => null },
      'ResourceControls.jsx': {
        Button: props => dateEnv.h.React.createElement('button', props, props.children),
        Modal: props => dateEnv.h.React.createElement('div', props, props.children, props.footer),
        ErrorBox: () => null,
        Field: props => dateEnv.h.React.createElement('label', props, props.children),
        FieldCell: props => props.children,
        Pager: () => null,
        EmptyState: () => null,
        Icon: () => null,
        Issues: () => null,
        Search: props => dateEnv.h.React.createElement('input', props),
        focusFirstInvalid: () => false,
      },
      'PreflightControls.jsx': {
        Button: props => dateEnv.h.React.createElement('button', props, props.children),
        ErrorBox: () => null,
      },
      'PreflightAPI.js': { preferences: async () => ({ data: { input: null, chassis_batch_refs: [] } }) },
      'WorkbenchGuards.js': { useDirtyGuard: () => 'owner', confirmLeave: async () => true },
      'WorkbenchFormat.js': { hours: String, number: String },
    });
    dateBuilt.outputs.forEach(out => vm.runInContext(out.code, dateEnv.context, { filename: out.path }));
    const { display: batchDisplay } = dateEnv.getMod('BatchControls.jsx');
    assert.equal(batchDisplay('due_date', '2026-10-21 12:30:00'), '交期无效');
    assert.equal(batchDisplay('ready_date', 'not-a-date'), '齐套日期无效');
    assert.equal(batchDisplay('ready_date', '9999-12-31'), '9999-12-31');

    const { BaseEditor, Preview: RealPreview } = dateEnv.getMod('BatchForms.jsx');
    const badBatch = clone(full);
    badBatch.fields.quantity = 37;
    badBatch.fields.due_date = '2026-10-21 12:30:00';
    badBatch.fields.ready_date = 'not-a-date';
    const editorSubmits = [];
    const editorCmd = commandStub({ phase: 'idle', busy: false, refreshing: false, stale: false, unconfirmed: false, error: null, clearRejection() {}, reset() {}, runRefresh: fn => fn(), submit: async (...args) => { editorSubmits.push(args); } });
    const { useWriteBasis: baseBasisOf } = dateEnv.getMod('shared/session/write-basis.js'), badSource = envelope(badBatch);
    const baseProps = { creating: false, command: editorCmd, onClose() {}, settlement: idleSettlement };
    const renderBaseEditor = () => expand(dateEnv.h.render(() => BaseEditor({ ...baseProps, basis: baseBasisOf(editorCmd.ledger, badSource) })));
    const editorTree = renderBaseEditor();
    const editorRefs = nodes(editorTree).filter(n => n.type === 'details' && n.props.className === 'wb-ref').map(text).join(' | ');
    assert.match(editorRefs, /原交期.*2026-10-21 12:30:00/);
    assert.match(editorRefs, /原齐套日期.*not-a-date/);
    assert.doesNotMatch(editorRefs, /37|normal|yes|quantity|priority|ready_status/, '编辑窗原值说明不把普通字段误标为原日期');
    const qtyInput = find(editorTree, 'input', props => props.type === 'number');
    qtyInput.props.onChange({ target: { value: '15' } });
    const editedTree = renderBaseEditor();
    await find(editedTree, 'form').props.onSubmit({ preventDefault() {} });
    assert.equal(editorSubmits.length, 1);
    assert.deepEqual(clone(editorSubmits[0][4]), { fields: { quantity: 15 } }, '未改旧非法日期时修改数量正常提交保存');

    // 批量预检窗是另一个组件实例，换一个 hook 宿主挂载，不与上面的编辑窗共用 hook 槽位。
    const bulkHost = hooks(); dateEnv.context.React = bulkHost.React;
    const bulkPreviewTree = expand(bulkHost.render(() => RealPreview({
      action: 'bulk_confirm', loading: false, error: null,
      preview: {
        operation: 'batch.bulk_confirm', preview_ref: 'p'.repeat(32), action: 'update', count: 1, can_confirm: true, expires_at: expiresAt,
        write_context: previewContext,
        rows: [{ entity_ref: batchRef, before: { ...badBatch, display_ready_status: 'partial' },
          after: { ...badBatch, display_ready_status: null, fields: { ...badBatch.fields, due_date: '2026-10-22', ready_date: '2026-10-20' } } }],
        warnings: [],
      },
      confirmable: true, command: commandStub({ phase: 'idle', busy: false, unconfirmed: false, revoked: false }),
      onClose() {}, settlement: idleSettlement,
    })));
    assert.match(text(bulkPreviewTree), /交期无效/);
    assert.match(text(bulkPreviewTree), /齐套日期无效/);
    // 批量修改前后的齐套和详情、列表同一个有效齐套显示（display_ready_status，null 读作“待核对”），不显示维护值。
    const bulkCells = nodes(find(bulkPreviewTree, 'tbody')).filter(node => node.type === 'td').map(cell => text(cell).split('原值')[0]);
    assert.match(bulkCells[0], / · 部分齐套 · /);
    assert.match(bulkCells[1], / · 待核对 · /);
    const bulkRefText = text(find(bulkPreviewTree, 'details', props => props.className === 'wb-ref'));
    assert.match(bulkRefText, /原交期.*2026-10-21 12:30:00/);
    assert.match(bulkRefText, /原齐套日期.*not-a-date/);
    assert.doesNotMatch(bulkRefText, /37|normal|yes|quantity|priority|ready_status/, '批量预检原值说明不把普通字段误标为原日期');

    dateEnv.context.__wbRuntime.setStubs({
      'shared/session/query.js': {
        useQuery: () => ({
          loading: false, error: null,
          result: listPayload({ ...summary, fields: { ...summary.fields, quantity: 37, due_date: '2026-10-21 12:30:00' } }),
          shown: listPayload({ ...summary, fields: { ...summary.fields, quantity: 37, due_date: '2026-10-21 12:30:00' } }),
        }),
      },
      'shared/session/preview-session.js': {
        usePublishedPreview: () => ({
          loading: false, error: null, clear() {}, cancel() {}, clearError() {},
          value: {
            preview_ref: 'p'.repeat(32), count: 1, can_confirm: true, warnings: [], deleted: [], expires_at: expiresAt,
            write_context: previewContext,
            rows: [{ row: 2, business_code: 'B001', plan_code: null, action: 'update', errors: [], entity_ref: batchRef, before: badBatch, will_generate_operations: false,
              input: { fields: { due_date: '2026-10-22', ready_date: '2026-10-20' } }, readiness: null }],
          },
        }),
      },
    });
    const { BatchFiles } = dateEnv.getMod('BatchFiles.jsx');
    // 查询模块只替换了 useQuery，持票原语仍是真实的 useSnapshotTicket；本例展示已发布预检，不应续票。
    const { useSnapshotTicket } = dateEnv.getMod('shared/session/query.js');
    const filesHost = hooks(); dateEnv.context.React = filesHost.React;
    const filesTree = expand(filesHost.render(() => BatchFiles({
      mode: 'import', scope, selected: [], ticket: useSnapshotTicket('s'.repeat(32), async () => { throw new Error('本例不应续票'); }),
      command: commandStub({ phase: 'idle', busy: false, unconfirmed: false, revoked: false, stale: false, clearRejection() {} }),
      onClose() {}, onCommitted() {},
    })));
    assert.match(text(filesTree), /交期：交期无效 → 2026-10-22/);
    assert.match(text(filesTree), /齐套日期：齐套日期无效 → 2026-10-20/);
    const fileRefs = nodes(filesTree).filter(n => n.type === 'details' && n.props.className === 'wb-ref').map(text).join(' | ');
    assert.match(fileRefs, /原交期.*2026-10-21 12:30:00/);
    assert.match(fileRefs, /原齐套日期.*not-a-date/);
    assert.doesNotMatch(fileRefs, /37|normal|yes|quantity|priority|ready_status/, '导入预检原值说明不把普通字段误标为原日期');
    filesHost.unmount();

    // 「先清除再重导」遇到有错值的行（数量填“三件”）：预检 can_confirm 为假、不签写票。将删除的批次与逐行错误照常列出，
    // 但不出现“已核对将删除的全部批次”的勾选，确认按钮的禁用原因始终是“存在未通过检查的行”，不随勾选状态消失。
    dateEnv.context.__wbRuntime.setStubs({
      'shared/session/preview-session.js': {
        usePublishedPreview: () => ({
          loading: false, error: null, clear() {}, cancel() {}, clearError() {},
          value: {
            preview_ref: 'p'.repeat(32), count: 1, can_confirm: false, warnings: [], write_context: null, expires_at: expiresAt,
            deleted: [{ entity_ref: batchRef, before: { ref: batchRef, business_code: 'B009', operation_count: 2, material_requirement_count: 0 }, errors: [] }],
            rows: [{ row: 2, business_code: 'B001', plan_code: null, action: 'rejected', errors: ['数量请填写正整数。'], input: null,
              entity_ref: null, before: null, will_generate_operations: false, readiness: null }],
          },
        }),
      },
    });
    const replaceHost = hooks(); dateEnv.context.React = replaceHost.React;
    const replaceCommand = commandStub({ phase: 'idle', busy: false, unconfirmed: false, revoked: false, stale: false, clearRejection() {} });
    const renderReplace = () => expand(replaceHost.render(() => BatchFiles({
      mode: 'import', scope, selected: [], ticket: useSnapshotTicket('s'.repeat(32), async () => { throw new Error('本例不应续票'); }),
      command: replaceCommand, onClose() {}, onCommitted() {},
    })));
    await find(renderReplace(), 'select').props.onChange({ target: { value: 'replace' } });
    const replaceTree = renderReplace();
    assert.match(text(replaceTree), /将删除的全部批次/);
    assert.match(text(replaceTree), /B009/);
    assert.match(text(replaceTree), /数量请填写正整数。/);
    assert.equal(find(replaceTree, 'input', props => props.type === 'checkbox'), undefined, '整批不能提交时不出现核对勾选');
    const blockedImport = find(replaceTree, 'button', props => text(props.children) === '确认导入');
    assert.equal(blockedImport.props.disabled, true);
    assert.equal(blockedImport.props.reason, '存在未通过检查的行，请修正后重新预检。', '确认按钮的禁用原因是真实原因');
    replaceHost.unmount();

    // 导入预检的齐套与清除重导的后果（形状取自后端真实回包 core/services/workbench/batch/file_preview.py、files.py）：
    // 齐套列导入的是维护齐套标记；更新行改了数量或维护标记时 readiness 预告确认后的有效齐套（null 显示“待核对”）与物料要不要复核。
    // 清除重导逐批写出要删的工序与物料需求条数，工序上的设备、人员指定随工序删除；清料提醒按后端原句只显示一次，紧挨核对勾选。
    const purge = { code: 'deleted_materials_purged', message: '要删除的批次里有物料需求，物料需求和到料登记会随批次一起删除，删除后不能恢复。' };
    const sheetOnly = { code: 'first_sheet_only', message: '这个文件里有 2 张工作表，只读了第一张，其余的没有导入。' };
    const importExpiry = () => new Date(Date.now() + 15 * 60 * 1000).toISOString();
    const importContext = { write_token: 'w'.repeat(32), expires_at: importExpiry(), capabilities: { 'batch.import_confirm': true }, blocked_reasons: [] };
    const createInput = code => ({ business_code: code, plan_code: null, part_ref: partRef,
      fields: { quantity: 3, due_date: null, priority: 'normal', ready_status: 'yes', ready_date: null, remark: null } });
    const importDocument = (mode, extra) => ({ operation: 'batch.import_confirm', mode, preview_ref: 'p'.repeat(32), expires_at: importExpiry(),
      write_context: importContext, can_confirm: true, deleted: [], warnings: [sheetOnly], ...extra, count: extra.rows.length });
    let shownImport = null;
    dateEnv.context.__wbRuntime.setStubs({
      'ResourceControls.jsx': {
        Button: props => dateEnv.h.React.createElement('button', props, props.children),
        Modal: props => dateEnv.h.React.createElement('div', props, props.children, props.footer),
        ErrorBox: () => null, Field: props => dateEnv.h.React.createElement('label', props, props.children), Icon: () => null,
        Issues: ({ issues }) => issues.length ? dateEnv.h.React.createElement('div', { 'data-issues': true }, issues.map(item => item.message).join('；')) : null,
      },
      'shared/session/preview-session.js': {
        usePublishedPreview: () => ({ loading: false, error: null, clear() {}, cancel() {}, clearError() {}, value: shownImport }),
      },
    });
    const renderImport = (host, command) => expand(host.render(() => BatchFiles({
      mode: 'import', scope, selected: [], ticket: useSnapshotTicket('s'.repeat(32), async () => { throw new Error('本例不应续票'); }),
      command, onClose() {}, onCommitted() {},
    })));
    shownImport = importDocument('overwrite', { rows: [
      { row: 2, business_code: 'B001', plan_code: null, action: 'update', errors: [], entity_ref: batchRef, before: full, will_generate_operations: false,
        input: { fields: { quantity: 9, ready_status: 'no' } }, readiness: { ready_status: 'no', display_ready_status: null, material_review_required: true } },
      { row: 3, business_code: 'B002', plan_code: null, action: 'update', errors: [], entity_ref: operationRef, will_generate_operations: false,
        before: { ...full, business_code: 'B002', fields: { ...full.fields, ready_status: 'no' } },
        input: { fields: { ready_status: 'yes' } }, readiness: { ready_status: 'yes', display_ready_status: 'yes', material_review_required: false } },
      { row: 4, business_code: 'NEW-001', plan_code: null, action: 'create', errors: [], entity_ref: null, before: null, will_generate_operations: false,
        input: createInput('NEW-001'), readiness: null },
    ] });
    const overwriteHost = hooks(); dateEnv.context.React = overwriteHost.React;
    const overwriteRows = nodes(renderImport(overwriteHost, commandStub({ phase: 'idle', busy: false, unconfirmed: false, revoked: false, clearRejection() {} })))
      .filter(node => node.type === 'tr').slice(1).map(text);
    assert.match(overwriteRows[0], /数量：10 → 9维护齐套标记：齐套 → 未齐套确认后页面显示：待核对改了数量，这个批次的物料需求要逐行复核需求量，复核前齐套显示待核对。/);
    assert.match(overwriteRows[1], /维护齐套标记：未齐套 → 齐套确认后页面显示：齐套$/);
    assert.match(overwriteRows[2], /维护齐套标记：/);
    assert.doesNotMatch(overwriteRows[2], /确认后页面显示/, '新增行不预告有效齐套');
    overwriteHost.unmount();

    shownImport = importDocument('replace', {
      warnings: [sheetOnly, purge],
      deleted: [{ entity_ref: batchRef, before: { ref: batchRef, business_code: 'B009', operation_count: 2, material_requirement_count: 3 }, errors: [] },
        { entity_ref: operationRef, before: { ref: operationRef, business_code: 'B010', operation_count: 0, material_requirement_count: 0 }, errors: [] }],
      rows: [{ row: 2, business_code: 'NEW-002', plan_code: null, action: 'create', errors: [], entity_ref: null, before: null, will_generate_operations: false,
        input: createInput('NEW-002'), readiness: null }],
    });
    const purgeHost = hooks(); dateEnv.context.React = purgeHost.React;
    const purgeCommand = commandStub({ phase: 'idle', busy: false, unconfirmed: false, revoked: false, clearRejection() {} });
    await find(renderImport(purgeHost, purgeCommand), 'select').props.onChange({ target: { value: 'replace' } });
    const purgeTree = renderImport(purgeHost, purgeCommand);
    const purgeText = text(purgeTree);
    assert.match(purgeText, /将删除的全部批次批次的工序随批次一起删除，工序上的设备、人员指定一并删除。B009 · 2 道工序 · 3 条物料需求B010 · 0 道工序 · 0 条物料需求/);
    assert.equal(purgeText.split(purge.message).length, 2, '清料提醒只显示一次');
    const flat = nodes(purgeTree), issueBoxes = flat.filter(node => node.props && node.props['data-issues']);
    assert.deepEqual(issueBoxes.map(text), [sheetOnly.message, purge.message], '其余提示照常列出，清料提醒单列');
    const ackIndex = flat.findIndex(node => node.type === 'input' && node.props.type === 'checkbox');
    assert.deepEqual(flat.slice(ackIndex - 2, ackIndex + 1), [issueBoxes[1], flat[ackIndex - 1], flat[ackIndex]], '清料提醒紧挨“已核对将删除的全部批次”勾选');
    assert.equal(flat[ackIndex - 1].props.className, 'rm-check');
    purgeHost.unmount();

    const { PreflightBatchPicker } = dateEnv.getMod('PreflightBatchPicker.jsx');
    const pickerHost = hooks(); dateEnv.context.React = pickerHost.React;
    const pickerTree = expand(pickerHost.render(() => PreflightBatchPicker({
      selected: [], onChange() {}, disabled: false, startDate: '2026-10-18', knownCodes: new Map(), onRememberCodes() {}, chassisRefs: [],
    })));
    assert.match(text(pickerTree), /交期：交期无效/);
    const pickerRefText = text(find(pickerTree, 'details', props => props.className === 'wb-ref'));
    assert.match(pickerRefText, /原交期.*2026-10-21 12:30:00/);
    assert.doesNotMatch(pickerRefText, /37|normal|yes|quantity|priority|ready_status/, '排产选批原值说明不把普通字段误标为原日期');
    pickerHost.unmount();
    dateEnv.h.unmount();
  }

  // 批次的撤出、拆批、撤销拆批、更新工序、生成工序完成后各说自己的名字，不再统一说“保存”。
  {
    const feedbackEnv = environment();
    feedbackEnv.context.__wbRuntime.setStubs({ 'WorkbenchTerms.js': undefined });
    const { Feedback } = feedbackEnv.getMod('ResourceForms.jsx');
    const finished = (intentAction, action) => text(Feedback({ action, command: { phase: 'done', intent: { kind: 'batch', action: intentAction },
      result: { result: 'committed', receipt_ref: 'r', data: {}, warnings: [] }, error: null, unconfirmed: false, busy: false, replay() {} } }));
    assert.equal(finished('withdraw'), '撤出已完成。');
    assert.equal(finished('split_confirm'), '拆批已完成。');
    assert.equal(finished('unsplit_confirm'), '撤销拆批已完成。');
    assert.equal(finished('sync_confirm'), '更新工序已完成。');
    assert.equal(finished('import_confirm'), '导入已完成。');
    assert.equal(finished('bulk_confirm', 'generate_operations'), '生成工序已完成。');
    assert.equal(finished('bulk_confirm', 'copy'), '复制已完成。');
    assert.equal(finished('bulk_confirm', 'delete'), '删除已完成。');
    assert.equal(finished('bulk_confirm', 'update'), '保存已完成。');
    assert.equal(finished('materials_update'), '保存已完成。');
    const sending = text(Feedback({ command: { phase: 'sending', intent: { kind: 'batch', action: 'unsplit_confirm' }, result: null, error: null, unconfirmed: false, busy: true, replay() {} } }));
    assert.equal(sending, '正在提交撤销拆批，请勿重复操作…');
  }

  await calendarRefreshContracts();
  await batchFilesImportContracts();
  await resourceListHoldContracts();
  await resourceSidebarKeyContracts();
  console.log('batch summary/detail and lazy operation request contracts passed');
}

async function batchFilesImportContracts() {
  // S9：BatchFiles 问题来源区分（文件行错 / 库内待删受阻 / 两类都有）、顶层 expires_at 过期锁定问题单按钮，
  // 以及下载问题清单返回 409 snapshot_stale 时按本次 preview_ref 撤掉失效预检（保留本机已选 file 供重新预检），非 409 与晚到 409 不误撤。
  const outputs = compile({
    sources: ['shared/contract/kit.js', 'shared/ui/file-input.js', 'shared/session/preview-session.js', 'shared/session/write-basis.js', 'BatchFiles.jsx']
      .map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })),
  }).outputs;
  const saved = [], downloads = [], previewCalls = [], importSubmits = [];
  let previewResponder = null, downloadResponder = null;
  const env = environment();
  let fakeNow = Date.parse('2026-10-12T10:00:00Z'), timerSeq = 1;
  const fakeTimers = new Map();
  const FakeDate = class extends Date {
    constructor(...args) { super(...(args.length ? args : [fakeNow])); }
    static now() { return fakeNow; }
  };
  env.context.Date = FakeDate;
  env.context.setTimeout = (_fn, delay = 0) => {
    const id = timerSeq++;
    fakeTimers.set(id, { delay: Math.max(0, Number(delay) || 0) });
    return id;
  };
  env.context.clearTimeout = id => { fakeTimers.delete(id); };
  const isoAfter = ms => new Date(fakeNow + ms).toISOString();
  const advanceClock = ms => { fakeNow += ms; };
  env.context.__wbRuntime.setStubs({
    'BatchAPI.js': {
      importPreview: async (file, mode, sc, snap) => {
        previewCalls.push({ file: file.name, mode, snap });
        return { data: await previewResponder(file, mode, sc, snap) };
      },
    },
    'BatchControls.jsx': { display: String, rawDateEntry: () => null },
    'ResourceControls.jsx': {
      Button: props => env.h.React.createElement('button', props, props.children),
      Modal: ({ children, footer }) => env.h.React.createElement('div', {}, children, footer),
      ErrorBox: ({ error }) => error ? env.h.React.createElement('div', { 'data-error': true }, error.message) : null,
      Issues: () => null,
      Icon: () => null,
      Field: props => env.h.React.createElement('label', props, props.children),
    },
    'ResourceForms.jsx': { Feedback: () => null },
    'WorkbenchTerms.js': { download_started: name => '已下载 ' + name },
    'WorkbenchGuards.js': { useDirtyGuard: () => 'bf-s9', confirmLeave: async () => true },
    'WorkbenchFormat.js': { number: String },
    'shared/network/transport.js': {
      saveBlob: name => saved.push(name),
      types: { csv: 'text/csv' },
      download: async (reqPath, query, options) => {
        downloads.push({ path: reqPath, previewRef: query.preview_ref, types: options.types });
        return downloadResponder(reqPath, query, options);
      },
    },
  });
  outputs.forEach(out => vm.runInContext(out.code, env.context, { filename: out.path }));
  const { BatchFiles } = env.getMod('BatchFiles.jsx');
  const { useSnapshotTicket } = env.getMod('shared/session/query.js');
  const cmd = commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false,
    isUnconfirmed: () => false, frozen: () => null, abandon() {}, runRefresh: fn => fn(), clearRejection: () => true,
    submit: async (...args) => { importSubmits.push(args); } });
  const expand = node => {
    if (Array.isArray(node)) return node.flatMap(expand);
    if (!node || typeof node !== 'object') return node;
    if (typeof node.type === 'function') return expand(node.type(node.props));
    return { ...node, props: { ...node.props, children: expand(node.props.children) } };
  };
  let tree;
  const render = () => {
    tree = expand(env.h.render(() => BatchFiles({
      mode: 'import', scope, selected: [],
      ticket: useSnapshotTicket('s'.repeat(32), async () => 's'.repeat(32)),
      command: cmd, onClose() {}, onCommitted() {},
    })));
    env.h.flush();
    return tree;
  };
  const settle = async () => { for (let i = 0; i < 3; i++) { render(); await turns(); } return render(); };
  const btn = label => find(tree, 'button', props => text(props.children) === label);
  const blockedB1 = { entity_ref: batchRef, before: { ref: batchRef, business_code: 'B1', operation_count: 1, material_requirement_count: 0 },
    errors: ['这个批次在当前正式计划里，请先在批次详情点「从当前计划撤出」，再删除、改数量、拆批或更新工序。'] };
  const okRow = { row: 2, business_code: '723-P1', plan_code: '723', action: 'create', errors: [], input: null, entity_ref: null, before: null, will_generate_operations: true, readiness: null };
  const badRow = { row: 3, business_code: 'NEW-2', plan_code: null, action: 'rejected', errors: ['数量请填写正整数。'], input: null, entity_ref: null, before: null, will_generate_operations: false, readiness: null };

  render();
  await find(tree, 'select').props.onChange({ target: { value: 'replace' } });
  render();
  await find(tree, 'input', props => props.type === 'file').props.onChange({ target: { files: [{ name: 'replace.xlsx', size: 64 }], value: '' } });
  await settle();

  // 1) 仅库内待删批次受阻（文件行全通过）：顶栏、确认按钮 reason、问题清单区均点明库内存在无法清除的批次，不误称“存在未通过检查的行”。
  previewResponder = async () => ({ preview_ref: '1'.repeat(32), can_confirm: false, count: 1, rows: [okRow], deleted: [blockedB1], warnings: [],
    expires_at: isoAfter(15 * 60 * 1000), write_context: null });
  downloadResponder = async () => ({ filename: '批次导入问题.csv', blob: {} });
  await btn('开始预检').props.onClick();
  await settle();
  const deleteOnlyText = text(tree);
  assert.match(deleteOnlyText, /文件行已通过，但库内存在无法清除的批次/);
  assert.doesNotMatch(deleteOnlyText, /存在未通过检查的行/);
  assert.doesNotMatch(deleteOnlyText, /这份文件有没通过检查的地方/);
  assert.match(deleteOnlyText, /库内存在无法清除的批次/);
  assert.equal(btn('确认导入').props.disabled, true);
  assert.equal(btn('确认导入').props.reason, '库内存在无法清除的批次，请先处理后再重新预检。');
  assert.equal(btn('下载问题清单').props.disabled, false);
  await btn('下载问题清单').props.onClick();
  await settle();
  assert.deepEqual(clone(downloads.at(-1)), { path: '/api/workbench/v1/entities/batch/import-errors', previewRef: '1'.repeat(32), types: ['text/csv'] });
  assert.deepEqual(saved.at(-1), '批次导入问题.csv');

  // 2) 文件行错 + 库内待删受阻同时存在：两类来源一并说明。
  previewResponder = async () => ({ preview_ref: '2'.repeat(32), can_confirm: false, count: 2, rows: [okRow, badRow], deleted: [blockedB1], warnings: [],
    expires_at: isoAfter(15 * 60 * 1000), write_context: null });
  await btn('重新预检').props.onClick();
  await settle();
  const bothText = text(tree);
  assert.match(bothText, /存在未通过检查的行，且库内存在无法清除的批次/);
  assert.match(bothText, /文件行和库内待删批次都有未通过检查的项/);
  assert.equal(btn('确认导入').props.reason, '文件存在未通过检查的行，且库内存在无法清除的批次，请先处理后再重新预检。');

  // 3) 不可确认预检（write_context 为 null）但顶层 expires_at 已过期：下载问题清单按钮被禁用并给出过期原因。
  previewResponder = async () => ({ preview_ref: '3'.repeat(32), can_confirm: false, count: 1, rows: [okRow], deleted: [blockedB1], warnings: [],
    expires_at: '2000-01-01T00:00:00', write_context: null });
  await btn('重新预检').props.onClick();
  await settle();
  const expiredSheetBtn = btn('下载问题清单');
  assert.equal(expiredSheetBtn.props.disabled, true, '顶层 expires_at 到期后禁用问题单下载按钮');
  assert.equal(expiredSheetBtn.props.reason, '当前预检已过期，请重新预检。');

  // 4) 顶层未过期但下载问题单返回 500（非 409）：不撤票，保留预检供重试。
  previewResponder = async () => ({ preview_ref: '4'.repeat(32), can_confirm: false, count: 1, rows: [okRow], deleted: [blockedB1], warnings: [],
    expires_at: isoAfter(15 * 60 * 1000), write_context: null });
  await btn('重新预检').props.onClick();
  await settle();
  downloadResponder = async () => { throw Object.assign(new Error('暂时读不到问题清单。'), { status: 500, code: 'storage_failure' }); };
  await btn('下载问题清单').props.onClick();
  await settle();
  assert.ok(btn('下载问题清单'), '非 409 下载失败不撤票');
  assert.match(text(find(tree, 'div', props => props['data-error'])), /暂时读不到问题清单/);

  // 5) 下载问题单在途返回 409 前点击「重新预检」拿到新票：晚到的旧票 409 不误撤新预检。
  const late409 = deferred();
  downloadResponder = async () => late409.promise;
  const inflight = btn('下载问题清单').props.onClick();
  previewResponder = async () => ({ preview_ref: '5'.repeat(32), can_confirm: false, count: 1, rows: [okRow], deleted: [blockedB1], warnings: [],
    expires_at: isoAfter(15 * 60 * 1000), write_context: null });
  await btn('重新预检').props.onClick();
  await settle();
  late409.reject(Object.assign(new Error('预检结果已过期，问题清单没有下载。请重新预检后再点「下载问题清单」。'), { status: 409, code: 'snapshot_stale' }));
  await inflight;
  await settle();
  assert.ok(btn('下载问题清单'), '晚到的旧票 409 不误撤新预检');

  // 6) 下载当前票返回 409 snapshot_stale：按本次 preview_ref 撤掉失效预检，保留本机已选 file 供「重新预检」，重检后以新票下载成功。
  downloadResponder = async () => {
    throw Object.assign(new Error('预检结果已过期，问题清单没有下载。请重新预检后再点「下载问题清单」。'), { status: 409, code: 'snapshot_stale' });
  };
  await btn('下载问题清单').props.onClick();
  await settle();
  assert.equal(btn('下载问题清单'), undefined, '409 snapshot_stale 撤掉失效预检及旧下载按钮');
  assert.equal(btn('确认导入'), undefined, '409 snapshot_stale 撤掉失效预检后不保留确认按钮');
  assert.match(text(find(tree, 'div', props => props['data-error'])), /问题清单没有下载/);
  assert.match(text(tree), /replace\.xlsx/);
  assert.match(text(tree), /上次预检已失效，请重新预检或更换文件/);
  assert.ok(btn('重新预检'), '撤票后保留本机已选文件供重新预检');
  previewResponder = async () => ({ preview_ref: '6'.repeat(32), can_confirm: false, count: 1, rows: [okRow], deleted: [blockedB1], warnings: [],
    expires_at: isoAfter(15 * 60 * 1000), write_context: null });
  downloadResponder = async () => ({ filename: '批次导入问题.csv', blob: {} });
  await btn('重新预检').props.onClick();
  await settle();
  assert.equal(previewCalls.at(-1).file, 'replace.xlsx', '重新预检直接复用保留的本机文件');
  await btn('下载问题清单').props.onClick();
  await settle();
  assert.equal(downloads.at(-1).previewRef, '6'.repeat(32), '重新预检后按新票下载问题清单');

  // 7) BatchFiles 接入共享 useWriteExpiry：重绘前时钟跨过 expires_at 时点击「确认导入」由 checkExpired() 实时拦截（0 次提交）并刷新禁用态。
  await find(tree, 'select').props.onChange({ target: { value: 'overwrite' } });
  render();
  await find(tree, 'input', props => props.type === 'file').props.onChange({ target: { files: [{ name: 'ok.xlsx', size: 64 }], value: '' } });
  await settle();
  const shortExpiry = isoAfter(5000);
  previewResponder = async () => ({
    preview_ref: '7'.repeat(32), can_confirm: true, count: 1, rows: [okRow], deleted: [], warnings: [],
    expires_at: shortExpiry,
    write_context: { write_token: 'w'.repeat(32), expires_at: shortExpiry, capabilities: { 'batch.import_confirm': true }, blocked_reasons: [] },
  });
  await btn('开始预检').props.onClick();
  await settle();
  assert.equal(btn('确认导入').props.disabled, false, '到期前确认导入可用');
  advanceClock(5000);
  assert.equal(btn('确认导入').props.disabled, false, '定时器未触发前尚未重绘');
  btn('确认导入').props.onClick();
  assert.equal(importSubmits.length, 0, '重绘前跨过期限点击确认导入被 checkExpired() 实时拦截，发出 0 次提交');
  render();
  assert.equal(btn('确认导入').props.disabled, true, '实时拦截后刷新为过期禁用态');
  assert.equal(btn('确认导入').props.reason, '当前预检已过期，请重新预检后再确认。');

  // 8) useWriteExpiry（已收口至 shared/session/write-basis.js）返回 { expired, checkExpired }：
  //    在渲染与 useEffect 之间跨过期限时触发单次补刷且绝不死循环；跨期 checkExpired() 实时返回 true 并刷新过期态。
  const { useWriteExpiry } = env.getMod('shared/session/write-basis.js');
  const expHooks = hooks();
  env.context.React = expHooks.React;
  const crossExpiry = isoAfter(5000);
  let stateUpdates = 0;
  const origUseState = expHooks.React.useState;
  expHooks.React.useState = init => {
    const [val, setVal] = origUseState(init);
    return [val, update => { stateUpdates += 1; setVal(update); }];
  };
  let result = expHooks.render(() => useWriteExpiry(crossExpiry));
  assert.equal(result.expired, false, '首次渲染时写票尚未过期');
  assert.equal(typeof result.checkExpired, 'function', 'useWriteExpiry 导出 checkExpired 实时检查函数');
  assert.equal(result.checkExpired(), false, '到期前 checkExpired() 返回 false');
  assert.equal(stateUpdates, 0, '到期前调用 checkExpired() 不触发额外重绘');
  advanceClock(5000);
  expHooks.flush();
  assert.equal(stateUpdates, 1, '渲染与 useEffect 之间跨期时触发一次补刷');
  result = expHooks.render(() => useWriteExpiry(crossExpiry));
  assert.equal(result.expired, true, '补刷后立即变为过期态');
  expHooks.flush();
  assert.equal(stateUpdates, 1, '已处于过期态后不再重复触发 setTick');
  const liveExpiry = isoAfter(3000);
  result = expHooks.render(() => useWriteExpiry(liveExpiry));
  expHooks.flush();
  assert.equal(result.expired, false, '新写票到期前未过期');
  const updatesBeforeCheck = stateUpdates;
  advanceClock(3000);
  assert.equal(result.checkExpired(), true, '跨过 expires_at 后重绘前调用 checkExpired() 实时返回 true');
  assert.equal(stateUpdates, updatesBeforeCheck + 1, '跨期 checkExpired() 立即触发一次状态刷新');
  result = expHooks.render(() => useWriteExpiry(liveExpiry));
  assert.equal(result.expired, true, 'checkExpired() 触发重绘后 expired 立即切换为 true');
  expHooks.unmount();
  env.h.unmount();

  // 9) BatchWorkspace 通知主体绑定：批次 A 钉死成功横幅挂在 A 详情，切到批次 B 详情立即隐藏并清除；回列表重开 A 也不会死灰复燃。
  {
    const batchARef = '1'.repeat(48), batchBRef = '2'.repeat(48);
    const batchA = { ...clone(full), ref: batchARef, business_code: 'B-A', pinned: false, pin_action: { allowed: true, reason_code: null, reason: '' } };
    const batchB = { ...clone(full), ref: batchBRef, business_code: 'B-B', pinned: false, pin_action: { allowed: true, reason_code: null, reason: '' } };
    const nsEnv = environment();
    nsEnv.h.React.useReducer = (reducer, init) => { const [value, set] = nsEnv.h.React.useState(init); return [value, action => set(prev => reducer(prev, action))]; };
    let detailProps = null, shownNotice = null;
    nsEnv.context.__wbRuntime.setStubs({
      'shared/session/query.js': {
        useQuery: (_fn, _deps, opts = {}) => ({
          loading: false, error: null,
          result: opts.enabled === false ? null : envelope({ entities: [batchA, batchB], create_context: clone(createContext), page: { number: 1, size: 20, total: 2, pages: 1, sort: [{ field: 'business_code', direction: 'asc' }] } }),
          reload() {}, reloadAndWait: async () => envelope(batchA),
        }),
        useSnapshotTicket: snap => ({ current: snap, markStale() {}, withFresh: fn => fn(snap) }),
      },
      'BatchAPI.js': {
        listPage: async () => envelope({ entities: [batchA, batchB], create_context: clone(createContext), page: { number: 1, size: 20, total: 2, pages: 1, sort: [{ field: 'business_code', direction: 'asc' }] } }),
        detail: async refVal => envelope(refVal === batchARef ? batchA : batchB),
        pin: async (refVal, pinned) => ({ ok: true, result: 'committed', receipt_ref: 'p'.repeat(32), data: { ref: refVal, pinned }, warnings: [] }),
      },
      'BatchDetail.jsx': props => { detailProps = props; return nsEnv.h.React.createElement('div', { 'data-batch-detail': true }); },
      'ResourceForms.jsx': {
        SavedNotice: props => { shownNotice = props.notice; return nsEnv.h.React.createElement('div', { 'data-saved-notice': true }, props.notice.message); },
        savedNotice: () => ({ message: '已保存', issues: [] }),
      },
      'WorkbenchGuards.js': { useDirtyGuard() {}, confirmLeave: async () => true },
      'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ consumeEntry() {}, unlockSidebar() {} }) },
    });
    const { BatchWorkspace: BW } = nsEnv.getMod('BatchWorkspace.jsx');
    const renderBW = () => { shownNotice = null; return expand(nsEnv.h.render(() => BW({ initialContext: { entity_ref: batchARef }, onNav() {} }))); };
    renderBW(); nsEnv.h.flush();
    await detailProps.onPin(batchA);
    renderBW(); nsEnv.h.flush();
    assert(shownNotice && shownNotice.batchRef === batchARef && shownNotice.message.includes('B-A 已钉死'), '在批次 A 钉死后横幅绑定 batchRef=A 并展示');
    assert.equal('scope' in shownNotice, false, 'notice 不再带只写不读的死字段 scope');
    detailProps.onOpenBatch(batchBRef);
    renderBW(); nsEnv.h.flush();
    assert.equal(shownNotice, null, '切到批次 B 详情后批次 A 的横幅立即隐藏并清除');
    detailProps.onOpenBatch(batchARef);
    renderBW(); nsEnv.h.flush();
    assert.equal(shownNotice, null, '切回批次 A 后旧横幅不会死灰复燃');
    nsEnv.h.unmount();

    // 列表态新增批次 A：刷新后继续停在列表态展示新增成功横幅，横幅绑定新批次 A；点开批次 B 详情后横幅立即隐藏并清除，不串台到 B。
    const createEnv = environment();
    let createTableProps = null, createDetailProps = null, createEditorProps = null, createShownNotice = null;
    const createCmd = { phase: 'idle', busy: false, refreshing: false, unconfirmed: false, stale: false,
      ledger: { rejected: () => false, reject() {} }, intent: { kind: 'batch', action: 'create' },
      reset() { Object.assign(this, { phase: 'idle', result: null }); return true; } };
    createEnv.context.__wbRuntime.setStubs({
      'shared/session/command-session.js': {
        useCommand: () => createCmd,
        useIntentKey: () => ({ unconfirmed: false, isUnconfirmed: () => false, acquire: () => ({}), settle() {}, abandon() {}, frozen: () => null }),
      },
      'shared/session/query.js': {
        useQuery: (_fn, _deps, opts = {}) => ({
          loading: false, error: null,
          result: opts.enabled === false ? null : envelope({ entities: [batchA, batchB], create_context: clone(createContext), page: { number: 1, size: 20, total: 2, pages: 1, sort: [{ field: 'business_code', direction: 'asc' }] } }),
          reload() {}, reloadAndWait: async () => envelope({ entities: [batchA, batchB] }),
        }),
        useSnapshotTicket: snap => ({ current: snap, markStale() {}, withFresh: fn => fn(snap) }),
      },
      'BatchAPI.js': {
        listPage: async () => envelope({ entities: [batchA, batchB], create_context: clone(createContext), page: { number: 1, size: 20, total: 2, pages: 1, sort: [{ field: 'business_code', direction: 'asc' }] } }),
        detail: async refVal => envelope(refVal === batchARef ? batchA : batchB),
      },
      'BatchTable.jsx': Object.assign(props => { createTableProps = props; return createEnv.h.React.createElement('div', { 'data-batch-table': true }); }, { ColumnFilter: () => null }),
      'BatchDetail.jsx': props => { createDetailProps = props; return createEnv.h.React.createElement('div', { 'data-batch-detail': true }); },
      'BatchForms.jsx': {
        BaseEditor: props => { createEditorProps = props; return createEnv.h.React.createElement('div', { 'data-base-editor': true }); },
        Preview: () => null,
      },
      'ResourceForms.jsx': {
        SavedNotice: props => { createShownNotice = props.notice; return createEnv.h.React.createElement('div', { 'data-saved-notice': true }, props.notice.message); },
        savedNotice: () => ({ message: '已新增批次 B-A', issues: [] }),
      },
      'WorkbenchGuards.js': { useDirtyGuard() {}, confirmLeave: async () => true },
      'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ consumeEntry() {}, unlockSidebar() {} }) },
    });
    const { BatchWorkspace: CreateBW } = createEnv.getMod('BatchWorkspace.jsx');
    const renderCreateBW = () => { createShownNotice = null; return expand(createEnv.h.render(() => CreateBW({ initialContext: {}, onNav() {} }))); };
    let createTree = renderCreateBW(); createEnv.h.flush();
    nodes(createTree).find(n => n.type === 'button' && text(n) === '新增批次').props.onClick();
    renderCreateBW(); createEnv.h.flush();
    assert(createEditorProps && createEditorProps.creating === true, '列表态打开新增批次窗');
    // 新增确收：宿主按这次回执自己做写后读结算（重读列表第 1 页），读到后关窗并显示新增提示。
    Object.assign(createCmd, { phase: 'done', result: { result: 'committed', receipt_ref: 'c'.repeat(32), data: { entity_ref: batchARef, business_code: 'B-A' }, warnings: [] } });
    renderCreateBW(); createEnv.h.flush(); await turns();
    renderCreateBW(); createEnv.h.flush();
    assert.equal(createCmd.phase, 'idle', '读回列表后宿主关窗并复位命令');
    assert(createShownNotice && createShownNotice.batchRef === batchARef && createShownNotice.message === '已新增批次 B-A', '列表新增批次 A 后停在列表态展示且横幅绑定 batchRef=A');
    assert.equal('scope' in createShownNotice, false, '列表新增通知不带死字段 scope');
    // 点开批次 B 详情：批次 A 的新增横幅立即隐藏并清除，不挂在批次 B 头上。
    createTableProps.onOpen(batchBRef);
    renderCreateBW(); createEnv.h.flush();
    assert.equal(createShownNotice, null, '打开批次 B 详情后新增批次 A 的横幅立即隐藏并清除');
    // 回到列表态再点开批次 A：已清除的旧横幅不复活。
    createDetailProps.onBack();
    renderCreateBW(); createEnv.h.flush();
    assert.equal(createShownNotice, null, '切回列表态后已清除的新增横幅不复活');
    createEnv.h.unmount();
  }
}
// 资源页列表（M4）：同一类资料翻页、原地刷新期间，表格、统计与页码继续画上一次结果，表格行内操作与翻页锁住；
// 读取失败不再画旧行；换资料类别不画上一类资料。翻页、勾选、换类别是用户改侧栏记忆的操作，解除侧栏锁；原地刷新不解锁。
// 列表与产能链计数走真实 resource-api、APSWorkbenchTransport 与信封校验，只替换网络应答；表格、统计、侧栏与表单换成占位，只看宿主交给它们的值。
async function resourceListHoldContracts() {
  const hookHost = createHookHost(), mounted = hookHost.scope();
  const React = { createElement: (type, props, ...children) => ({ type, props: { ...props, children } }), Fragment: 'fragment',
    createContext: value => ({ Provider: 'context-provider', _currentValue: value }), useContext: context => context._currentValue, ...hookHost.hooks };
  let held = null, failNext = false, unlocks = 0;
  const hold = () => { held = deferred(); return held; };
  const release = answer => { held = null; answer.resolve(); };
  const entity = (kind, page) => ({ ref: (kind === 'machine' ? String(page) : '9').repeat(48), business_code: kind + '-' + page, label: kind + ' ' + page, status: 'active' });
  const routes = {
    'GET /api/workbench/v1/resources/summary': () => envelope({ counts: {} }),
    'GET /api/workbench/v1/entities/*': async call => {
      const kind = call.path.split('/').at(-1), page = Number(call.query.page), size = Number(call.query.size);
      if (held) await held.promise;
      if (failNext) { failNext = false; return json(routeFailure('storage_failure', '资料暂时读不到。'), 503); }
      return envelope({ entities: [entity(kind, page)], page: { number: page, size, total: 21, pages: 2, sort: [{ field: 'business_code', direction: 'asc' }] } });
    }
  };
  const tables = () => null; tables.Pager = 'pager';
  const forms = () => null; Object.assign(forms, { Detail: 'detail', Feedback: 'feedback', SavedNotice: 'saved-notice', savedNotice: () => ({}) });
  const window = { addEventListener() {}, removeEventListener() {}, __wbStubs: {
    'ResourceControls.jsx': { Button: 'button', Icon: 'icon', ErrorBox: 'error-box', Issues: 'issues', Modal: 'modal' },
    'ResourceForms.jsx': forms, 'ResourceTables.jsx': tables, 'ResourceRail.jsx': 'rail', 'ResourceMetrics.jsx': 'metrics',
    'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ unlockSidebar() { unlocks++; } }) },
  } };
  const context = vm.createContext({ window, React, AbortController, DOMException, TypeError });
  browser(context, routeFetch(routes));
  compile({ sources: [{ path: 'ResourceWorkspace.jsx', code: fs.readFileSync(path.join(app, 'ResourceWorkspace.jsx'), 'utf8') }] })
    .outputs.forEach(file => vm.runInContext(file.code, context, { filename: file.path }));
  const { ResourceWorkspace } = context.__wbRuntime.getModule('ResourceWorkspace.jsx');
  const target = ResourceWorkspace.navigation({ source: 'production', kind: 'machine',
    read_view: { scope: { query: '', status: '', page: 1, size: 20, sort: 'business_code', direction: 'asc' }, selected_refs: [], sort_active: false, detail: null } });
  let tree;
  const render = () => { tree = mounted.render('root', () => ResourceWorkspace({ host: {}, admittedTarget: target, onNavigationReady() {} })); return tree; };
  const settle = async () => { for (let index = 0; index < 4; index++) { render(); mounted.flush(); await turns(); } return render(); };
  const table = () => find(tree, tables).props, pager = () => find(tree, 'pager').props, metrics = () => find(tree, 'metrics').props;
  const rows = () => table().entities.map(row => row.business_code).join(',');
  const toolbar = () => nodes(tree).find(node => node.props && typeof node.props.onRefresh === 'function').props;
  await settle();
  assert.equal(rows(), 'machine-1'); assert.equal(table().loading, false); assert.equal(table().disabled, false); assert.equal(pager().disabled, false);
  assert.equal(unlocks, 0, '首读不解锁侧栏');
  // 翻页：新页读到之前，表格、统计与页码继续画第 1 页，表格与翻页锁住。
  let answer = hold(); pager().onPage(2); await settle();
  assert.equal(unlocks, 1, '翻页解锁侧栏');
  assert.equal(rows(), 'machine-1', '翻页读取期间继续画上一页的行');
  assert.equal(metrics().data.page.number, 1, '翻页读取期间统计继续画上一次结果');
  assert.equal(pager().page.number, 1, '翻页读取期间页码停在上一次读到的页');
  assert.equal(table().loading, true); assert.equal(table().disabled, true, '读取期间表格行内操作锁住');
  assert.equal(pager().disabled, true, '读取期间翻页锁住');
  release(answer); await settle();
  assert.equal(rows(), 'machine-2'); assert.equal(pager().page.number, 2); assert.equal(table().disabled, false); assert.equal(pager().disabled, false);
  // 原地刷新：留在当前页，读取期间同样保留画面并锁住，不解锁侧栏。
  answer = hold(); toolbar().onRefresh(); await settle();
  assert.equal(unlocks, 1, '原地刷新不解锁侧栏');
  assert.equal(rows(), 'machine-2', '原地刷新期间继续画当前页的行'); assert.equal(metrics().data.page.number, 2); assert.equal(pager().page.number, 2);
  assert.equal(table().disabled, true); assert.equal(pager().disabled, true);
  release(answer); await settle();
  assert.equal(rows(), 'machine-2');
  table().onSelect([entity('machine', 2).ref]); await settle();
  assert.equal(unlocks, 2, '勾选解锁侧栏');
  // 读取失败：不再画旧行，表格拿到错误，没有当前结果时不许翻页。
  failNext = true; toolbar().onRefresh(); await settle();
  assert.equal(rows(), '', '读取失败后不再画上一次的行'); assert.equal(table().error.code, 'storage_failure');
  assert.equal(metrics().data, null, '读取失败后统计不再画上一次结果'); assert.equal(pager().disabled, true);
  toolbar().onRefresh(); await settle();
  assert.equal(rows(), 'machine-2');
  // 换资料类别：新类别读到之前不画上一类资料。
  answer = hold(); find(tree, 'rail').props.onNode('operator'); await settle();
  assert.equal(unlocks, 3, '换资料类别解锁侧栏');
  assert.equal(rows(), '', '换资料类别读取期间不画上一类的行'); assert.equal(metrics().data, null, '换资料类别读取期间不画上一类的统计');
  release(answer); await settle();
  assert.equal(rows(), 'operator-1');
  mounted.unmount();
}
// 资源页的侧栏锁只跟侧栏记忆键走：浏览位置里记的详情只来自查看详情打开的窗口（含查看后转入编辑）。新增窗与列表直接删除的窗
// 开关都不改它、不解锁；查看详情的开与关、查看后转入编辑再关窗都改它、解锁。进入时带来的工艺 / 日历子页定位只交给首次挂载的子页：
// 切到别的资料类别再切回按普通进入（不复活零件详情或指定日期），返回目标一直保留。列表与详情走真实 resource-api，只替换网络应答。
async function resourceSidebarKeyContracts() {
  const hookHost = createHookHost();
  const React = { createElement: (type, props, ...children) => ({ type, props: { ...props, children } }), Fragment: 'fragment',
    createContext: value => ({ Provider: 'context-provider', _currentValue: value }), useContext: context => context._currentValue, ...hookHost.hooks };
  let unlocks = 0;
  const machine = { ref: '1'.repeat(48), business_code: 'machine-1', label: 'machine 1', status: 'active' };
  const routes = {
    'GET /api/workbench/v1/resources/summary': () => envelope({ counts: {} }),
    'GET /api/workbench/v1/entities/*': () => envelope({ entities: [machine], page: { number: 1, size: 20, total: 1, pages: 1, sort: [{ field: 'business_code', direction: 'asc' }] } }),
    'GET /api/workbench/v1/entities/*/*': () => envelope({ ...machine, fields: {}, relationships: {}, issues: [] }),
    'POST /api/workbench/v1/entities/machine/*/update': () => ({ ok: true, result: 'committed', receipt_ref: 'd'.repeat(32), replayed: false, warnings: [], data: { entity_ref: machine.ref } }),
    'POST /api/workbench/v1/entities/machine/create': () => ({ ok: true, result: 'committed', receipt_ref: 'c'.repeat(32), replayed: false, warnings: [], data: { entity_ref: machine.ref } }),
  };
  const tables = () => null; tables.Pager = 'pager';
  const forms = () => null; Object.assign(forms, { Detail: 'detail', Feedback: 'feedback', SavedNotice: 'saved-notice', savedNotice: () => ({}) });
  const window = { addEventListener() {}, removeEventListener() {}, __wbStubs: {
    'ResourceControls.jsx': { Button: 'button', Icon: 'icon', ErrorBox: 'error-box', Issues: 'issues', Modal: 'modal' },
    'ResourceForms.jsx': forms, 'ResourceTables.jsx': tables, 'ResourceRail.jsx': 'rail', 'ResourceMetrics.jsx': 'metrics',
    'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ unlockSidebar() { unlocks++; } }) },
  } };
  const context = vm.createContext({ window, React, AbortController, DOMException, TypeError });
  browser(context, routeFetch(routes));
  compile({ sources: [{ path: 'ResourceWorkspace.jsx', code: fs.readFileSync(path.join(app, 'ResourceWorkspace.jsx'), 'utf8') }] })
    .outputs.forEach(file => vm.runInContext(file.code, context, { filename: file.path }));
  const { ResourceWorkspace } = context.__wbRuntime.getModule('ResourceWorkspace.jsx');
  function mount(entry) {
    const mounted = hookHost.scope(), target = ResourceWorkspace.navigation(entry), shown = {};
    let tree;
    const render = () => {
      tree = mounted.render('root', () => ResourceWorkspace({ host: {}, admittedTarget: target,
        renderPart: props => { shown.part = props; return 'part'; }, renderCalendar: props => { shown.calendar = props; return 'calendar'; } }));
      return tree;
    };
    const settle = async () => { for (let index = 0; index < 4; index++) { render(); mounted.flush(); await turns(); } return render(); };
    return { target, shown, settle, tree: () => tree, unmount: () => mounted.unmount() };
  }
  // 弹窗的开与关：只有浏览位置里记的详情变了才解锁。
  {
    const page = mount({ source: 'production', kind: 'machine' });
    await page.settle();
    const table = () => find(page.tree(), tables).props, toolbar = () => nodes(page.tree()).find(node => node.props && typeof node.props.onCreate === 'function').props;
    const editor = () => find(page.tree(), forms), detail = () => find(page.tree(), 'detail');
    assert.equal(unlocks, 0, '首读不解锁侧栏');
    toolbar().onCreate(); await page.settle();
    assert(editor() && editor().props.action === 'create', '新增窗已打开');
    editor().props.onClose(); await page.settle();
    assert(!editor(), '新增窗已关闭');
    assert.equal(unlocks, 0, '新增窗打开与关闭都不改浏览位置里的详情，不解锁侧栏');
    table().onDelete(machine.ref); await page.settle();
    assert(editor() && editor().props.action === 'delete', '列表直接删除的窗已打开');
    editor().props.onClose(); await page.settle();
    assert(!editor(), '列表直接删除的窗已关闭');
    assert.equal(unlocks, 0, '列表直接删除的窗打开与关闭都不解锁侧栏');
    table().onOpen(machine.ref); await page.settle();
    assert.equal(unlocks, 1, '打开查看详情解锁侧栏');
    detail().props.onClose(); await page.settle();
    assert(!detail(), '查看的详情已关闭');
    assert.equal(unlocks, 2, '关掉浏览位置里记着的详情解锁侧栏');
    table().onOpen(machine.ref); await page.settle();
    detail().props.onEdit(); await page.settle();
    assert(editor() && editor().props.action === 'update', '查看后转入编辑');
    editor().props.onClose(); await page.settle();
    assert(!editor() && !detail(), '编辑窗已关闭');
    assert.equal(unlocks, 4, '查看后转入编辑再关窗，浏览位置里记着的详情被清掉，解锁侧栏');
    // 保存确收后由写后读结算关窗：关的是浏览位置里记着的详情才解锁，新增窗保存后关窗不解锁。
    table().onOpen(machine.ref); await page.settle();
    detail().props.onEdit(); await page.settle();
    await editor().props.command.submit('machine', 'update', machine.ref, { write_token: 'edit-token' }, {}); await page.settle();
    assert(!editor() && !detail(), '查看后转入编辑的保存窗由写后读结算关窗');
    assert.equal(unlocks, 6, '查看后转入编辑并保存，结算关窗时解锁一次');
    toolbar().onCreate(); await page.settle();
    await editor().props.command.submit('machine', 'create', null, { write_token: 'create-token' }, {}); await page.settle();
    assert(!editor(), '新增窗由写后读结算关窗');
    assert.equal(unlocks, 6, '新增窗保存后结算关窗不解锁');
    page.unmount();
  }
  // 进入时带来的子页定位：首次挂载的工艺 / 日历子页拿到它，切到别的资料类别再切回就按普通进入，返回目标一直保留。
  const back = { view: 'basedata', context: {} };
  for (const [kind, entry, other] of [
    ['part', { source: 'production', kind: 'part', entity_ref: '2'.repeat(48), stage: 'route', return_to: back }, 'machine'],
    ['calendar', { source: 'production', kind: 'calendar', month: '2026-10', date: '2026-10-05', return_to: back }, 'material'],
  ]) {
    const page = mount(entry), home = kind === 'part' ? 'process' : 'calendar';
    await page.settle();
    assert.deepEqual([page.shown[kind].admittedContext, page.shown[kind].returnTo], [page.target.context, back], kind + '：首次挂载的子页消费进入时的定位');
    find(page.tree(), 'rail').props.onNode(other); await page.settle();
    find(page.tree(), 'rail').props.onNode(home); await page.settle();
    assert.equal(page.shown[kind].admittedContext, null, kind + '：切到别的资料类别再切回，不再复活进入时的定位');
    assert.deepEqual(page.shown[kind].returnTo, back, kind + '：返回目标保留');
    page.unmount();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
