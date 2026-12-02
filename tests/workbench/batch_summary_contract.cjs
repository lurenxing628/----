'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
// 只替换网络应答：请求照样走真实的 BatchAPI / resource-api、APSWorkbenchTransport 与校验。
const { routeFetch, browser, deferred, failure: routeFailure, json } = require('./route_fetch.cjs');
const root = path.resolve(__dirname, '../..'), app = path.join(root, 'frontend/workbench/app');
const files = ['resource-contract.js', 'shared/session/query.js', 'shared/session/command-session.js', 'BatchContract.js', 'BatchTable.jsx', 'BatchWorkspace.jsx'];
const built = compile({
  sources: files.map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })) });
const clone = value => JSON.parse(JSON.stringify(value));
const { commandStub } = require('../_support/command_stub.cjs');
const batchRef = 'a'.repeat(48), operationRef = 'b'.repeat(48), partRef = 'c'.repeat(48);
const scope = { page: 1, size: 20, sort: 'business_code', direction: 'asc', column_filters: {} };
// 写入上下文与后端同形（web/routes/workbench/batches.py、write_context.py）：详情带写令牌和五项批次能力；列表行只带能力与
// 阻断原因、不带写令牌，也不发布要看工艺模板才判得出的「更新工序」（batch.sync_confirm）；新增与批量预检各自只签自己那一项。
const expiresAt = '2026-10-18T02:15:00';
const rowCapabilities = { 'batch.update': true, 'batch.materials_update': true, 'batch.delete': true, 'batch.operation_update': true };
const detailContext = { write_token: 'latest-batch', expires_at: expiresAt, capabilities: { ...rowCapabilities, 'batch.sync_confirm': true }, blocked_reasons: [] };
const createContext = { write_token: 'create-batch', expires_at: expiresAt, capabilities: { 'batch.create': true }, blocked_reasons: [] };
const previewContext = { write_token: 'p'.repeat(32), expires_at: expiresAt, capabilities: { 'batch.bulk_confirm': true }, blocked_reasons: [] };
const full = { ref: batchRef, business_code: 'B001', label: '试件', status: 'pending', display_ready_status: 'yes',
  fields: { quantity: 10, due_date: null, priority: 'normal', ready_status: 'yes', ready_date: null, remark: null },
  relationships: { part_ref: partRef, part_no: 'P001', part_name: '试件', operation_count: 1, completed_count: 0, gap_count: 0,
    plan_reference_count: 0, outsourcing_reference_count: 0, quantity_split_reference_count: 0, execution_reference_count: 0,
    material_requirement_count: 0, material_stage_bound: false },
  operations: [{ ref: operationRef, operation_ref: operationRef, business_code: '10', label: '车削', sequence: 10, source: 'internal', execution_state: 'unreported', completed: false,
    setup_hours: 1, unit_hours: 0.2, external_days: null, machine_ref: null, operator_ref: null, supplier_ref: null, op_type_ref: null,
    resources: {}, external_group: null, issues: [], editable: true }],
  all_operations_complete: false, protected: false, issues: [], write_context: detailContext,
  materials: { requirements: [] }, template: { complete: true, operation_count: 1, diagnostics: [] } };
const summary = clone(full); delete summary.operations; delete summary.materials; delete summary.template;
summary.write_context = { capabilities: { ...rowCapabilities }, blocked_reasons: [] };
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
      'WorkbenchPageContext.jsx': { useSnapshot() {} },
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
      'ResourceForms.jsx': { Feedback: 'feedback' },
      'ResourceTables.jsx': {},
      'ResourceRail.jsx': 'resource-rail',
      'CalendarFields.jsx': { RefreshResult: 'calendar-refresh', Policy: 'calendar-policy' },
      'WorkPeriodFields.jsx': 'period-fields',
      'CalendarDayDialog.jsx': 'calendar-day-dialog',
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
    const day = { explicit: false, calendar_ref: null, entity: null, stored: null, default_periods: periods,
      write_context: { write_token: 'day', expires_at: '2026-10-20T10:00:00', capabilities: { 'calendar.upsert': true, 'calendar.delete': true }, blocked_reasons: [] },
      fields: { type: 'work', hours: 9, eff: 100, allowNormal: 'yes', allowUrgent: 'yes', note, periods }, effective: { is_working: true, periods } };
    return envelope({ ...month, as_of: '2026-10-20T09:00:00', time_basis: 'factory_local', previous_month: null, next_month: null, default_periods: periods,
      stats: { work_days: 0, configured: 0, overrides: 0, weekend_rest: 0 }, days: monthDays(month, day, { ...day, fields: { ...day.fields, note: null } }) });
  }
  const askedMonth = call => ({ year: Number(call.query.year), month: Number(call.query.month) });
  for (const action of ['calendar_upsert', 'calendar_delete', 'calendar_range_clear']) {
    const requests = [], submissions = [];
    const env = calendarEnvironment({
      'GET /api/workbench/v1/entities/operator/*/calendar/month': call => {
        const month = askedMonth(call);
        if (!requests.length) { requests.push({ path: call.path, month, signal: call.signal }); return operatorMonth(month); }
        const answer = deferred(); requests.push({ path: call.path, month, signal: call.signal, ...answer }); return answer.promise;
      },
      // 范围清除的能力和令牌只由范围预检签发（operator_calendar_range_preview）。
      'POST /api/workbench/v1/entities/operator/*/calendar/range-preview': call =>
        envelope({ operator_ref: batchRef, range: call.body.input, count: 1,
          days: [{ date: call.body.input.start_date, explicit: true, calendar_ref: 'c'.repeat(48), periods: [], day_type: 'holiday', efficiency: 1, allow_normal: 'no', allow_urgent: 'no', remark: 'old' }],
          write_context: { write_token: 'range', expires_at: '2026-10-20T10:00:00', capabilities: { 'operator.calendar_range_clear': true }, blocked_reasons: [] } })
    }), { OperatorCalendarPanel } = env.getMod('OperatorCalendarPanel.jsx');
    let parentRetries = 0;
    const command = commandStub({ phase: 'idle', locked: false, isUnconfirmed: () => false, frozen: () => null, runRefresh: fn => fn(), reset: () => true, clearRejection: () => false, submit: (...args) => submissions.push(args) });
    const props = { entity: { ref: batchRef, business_code: 'OP-1' }, command,
      onClose() {}, onRefresh: () => { parentRetries++; }, refreshState: {}, Feedback: 'feedback' };
    let tree;
    const render = () => { tree = env.h.render(() => OperatorCalendarPanel(props)); env.h.flush(); return tree; };
    const settle = async () => { for (let index = 0; index < 3; index++) { render(); await turns(); } return render(); };
    const editor = () => nodes(tree).find(node => typeof node.type === 'function' && ['DayEditor', 'RangeClear'].includes(node.type.name));
    const refresh = () => nodes(tree).find(node => typeof node.type === 'function' && node.type.name === 'RefreshResult');
    await settle();
    if (action === 'calendar_range_clear') {
      await find(tree, 'button', props => text(props.children) === '按日期范围清除').props.onClick(); render();
      await editor().props.onPreview(); render();
      assert.equal(editor().props.reason, '', '范围清除凭范围预检签的写入上下文放行，月读不签这项能力');
      editor().props.onConfirm();
    } else {
      await nodes(tree).find(node => node.props['data-operator-calendar-date']).props.onClick(); render();
      if (action === 'calendar_delete') { editor().props.onClearing(true); render(); editor().props.onClear(); }
      else { editor().props.setDraft({ ...editor().props.draft, note: 'saved' }); render(); editor().props.onSave(); }
    }
    assert.equal(submissions.length, 1); assert.equal(submissions[0][1], action);
    command.phase = 'done'; command.result = { receipt_ref: action }; props.refreshState = { done: true };
    await settle();
    assert.equal(requests.length, 2, 'A terminal receipt invalidates the personal month exactly once: ' + action);
    assert.equal(refresh().props.state.done, false, 'Parent success cannot announce a still-loading month');
    assert.equal(editor().props.disabled, true); assert(find(tree, 'feedback'));
    if (action === 'calendar_delete') assert.equal(editor().props.clearing, true);
    props.refreshState = { error: new Error('parent failed') }; render();
    refresh().props.onRefresh(); await settle();
    assert.equal(parentRetries, 1); assert.equal(requests.length, 2); assert.equal(requests[1].signal.aborted, false,
      'Retrying the failed parent never aborts a month still in flight');
    props.refreshState = { done: true }; requests[1].reject(new Error('month failed')); await settle();
    assert(editor(), 'A failed automatic read preserves the completed editor and receipt');
    assert.equal(editor().props.disabled, true); assert.equal(refresh().props.state.done, false);
    if (action === 'calendar_range_clear') { assert.equal(editor().props.preview.data.count, 1); assert.equal(editor().props.reason, ''); }
    else { assert.equal(editor().props.saveReason, ''); assert.equal(editor().props.clearReason, ''); }
    refresh().props.onRefresh(); await settle();
    assert.equal(parentRetries, 1); assert.equal(requests.length, 3, 'Only the failed local month is retried');
    requests[2].resolve(operatorMonth(requests[2].month, 'fresh', action !== 'calendar_delete')); await settle();
    assert.equal(refresh().props.state.done, true);
    if (action === 'calendar_delete') assert.equal(editor().props.clearing, true, 'Successful deletion keeps the frozen clearing confirmation');
    assert(!text(tree).includes('这一天已被修改'), 'Completed drafts never show the unsaved-stale warning');
    render(); await turns(); assert.equal(requests.length, 3); env.h.unmount();
  }
  {
    let months = 0, summaries = 0, note = 'old', rootTree, calendarTree, calendarProps;
    const env = calendarEnvironment({
      'GET /api/workbench/v1/resources/summary': () => { summaries++; return envelope({ counts: {} }); },
      'GET /api/workbench/v1/calendar/month': call => { months++; return calendarMonth(askedMonth(call), note); }
    }), host = env.h, workspace = hooks(), calendar = hooks();
    const { ResourceLive } = env.getMod('ResourceLive.jsx'), { ResourceWorkspace } = env.getMod('ResourceWorkspace.jsx'), { ResourceCalendar } = env.getMod('ResourceCalendar.jsx');
    const idle = commandStub({ phase: 'idle', busy: false, reset: () => true }), calendarCommand = commandStub({ phase: 'idle', busy: false, reset: () => true });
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
      const parentTree = workspace.render(() => ResourceWorkspace(parent.props)); workspace.flush();
      calendarProps = find(parentTree, ResourceCalendar).props;
      env.context.React = calendar.React;
      calendarTree = calendar.render(() => ResourceCalendar(calendarProps)); calendar.flush();
    }
    const settle = async () => { for (let index = 0; index < 4; index++) { render(); await turns(); } render(); };
    await settle(); assert.equal(months, 1); assert.equal(summaries, 1);
    for (const mode of ['export', 'import']) {
      calendarProps.onOpenFile(mode, { source: 'production', month }); await settle();
      const file = find(rootTree, 'calendar-file-actions'); assert.equal(file.props.request.onCommitted, undefined,
        'Calendar files use the host revision, never a second local callback');
      file.props.onClose(); await settle(); assert.equal(months, 1); assert.equal(summaries, 1, 'Cancelling or exporting never invalidates saved facts');
    }
    calendarProps.onOpenFile('import', { source: 'production', month }); await settle();
    const file = find(rootTree, 'calendar-file-actions'); assert(file, 'A calendar import is owned by the shared host');
    note = 'imported';
    file.props.onCommitted({ result: 'committed', receipt_ref: 'import-receipt' }); await settle();
    assert.equal(months, 2); assert.equal(summaries, 2, 'Each import refreshes the month and shared summary once');
    assert.equal(calendarProps.externalRevision, 1);
    nodes(calendarTree).find(node => node.props['data-calendar-date']).props.onClick(); await settle();
    const dayDialog = find(calendarTree, 'calendar-day-dialog'); assert.equal(dayDialog.props.day.fields.note, 'imported',
      'A newly opened day editor starts from the imported month');
    dayDialog.props.onClose(); await settle();
    calendarCommand.phase = 'done'; calendarCommand.result = { receipt_ref: 'own-calendar-command' };
    await settle(); assert.equal(months, 3); assert.equal(summaries, 3,
      'A calendar-owned command reloads once; parent internal revision is not a second month invalidation');
    calendar.unmount(); workspace.unmount(); host.unmount();
  }
}
async function main() {
  const env = environment();
  const zero = { ...summary, relationships: { ...summary.relationships, operation_count: 0 } };
  // “齐套显示”列显示有效齐套：后端按物料记录算不出时 display_ready_status 是 null（字段原值仍是 yes），单元格与列筛选值都读作“待核对”。
  const { BatchTable: ReadyTable } = env.getMod('BatchTable.jsx');
  const readyPill = row => text(nodes(env.h.render(() => ReadyTable({ rows: [row], scope, selected: [], setSelected() {} })))
    .filter(node => node.type === 'span' && /^pill /.test(node.props.className))[1]);
  assert.equal(readyPill({ ...summary, display_ready_status: null }), '待核对');
  assert.equal(readyPill({ ...summary, display_ready_status: 'partial' }), '部分齐套');
  const dueCell = row => text(nodes(env.h.render(() => ReadyTable({ rows: [row], scope, selected: [], setSelected() {} })))
    .filter(node => node.type === 'td')[4]);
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
  const links = [], bulkPatches = [], hiddenRef = 'd'.repeat(48);
  const nextWorkspace = environment({ 'POST /api/workbench/v1/entities/batch/bulk-preview': call => {
    const input = call.body.input;
    bulkPatches.push(input.patch);
    return envelope({ operation: 'batch.bulk_confirm', preview_ref: 'p'.repeat(32), write_context: clone(previewContext),
      action: input.action, count: input.refs.length,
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
  find(nextTree, 'batch-preview').props.onClose();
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
      'WorkbenchPageContext.jsx': { useSnapshot(value, enabled) { if (enabled) snapshots.push(value); } },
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
    assert(!('source_context' in remembered.read_view)); returning.h.unmount();
    const restoring = environment();
    restoring.context.__wbRuntime.setStubs({ 'shared/session/command-session.js': wsCommandStub, 'shared/session/query.js': wsQueryStub });
    const restored = restoring.h.render(() => restoring.getMod('BatchWorkspace.jsx').BatchWorkspace({ ...returnProps, initialContext: remembered }));
    find(restored, 'button', props => ['返回排产', '返回值班台'].includes(text(props.children))).props.onClick();
    assert.deepEqual(clone(links.at(-1)), clone([returnTarget.view, returnTarget.context]), 'Page memory keeps the return chain');
    restoring.h.unmount();
  }

  const requests = [], reader = { 'GET /api/workbench/v1/entities/batch/*': call => {
    const answer = deferred(); requests.push({ path: call.path, signal: call.signal, ...answer }); return answer.promise; } };
  const ui = overview(reader);
  ui.render(); ui.flush(); await turns(); assert.equal(requests.length, 0, 'Collapsed rows do not request details');
  ui.toggle(true); ui.flush(); await turns(); assert.match(text(ui.render()), /正在读取工序/);
  assert.equal(requests.length, 1); assert.equal(requests[0].path, '/api/workbench/v1/entities/batch/' + batchRef);
  assert.equal(requests[0].signal.aborted, false);
  requests[0].resolve(envelope(clone(full))); await turns(); assert.match(text(ui.render()), /10 · 车削/);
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
  // 有报工的批次受保护：工序不能再编辑，删除、编辑与替换工序都按受保护原因关闭（batch_action_policy 的发布顺序）。
  const protectedReason = '已有排产或报工记录，暂不能删除、替换或编辑工序。';
  const blockSync = (entity, actions, message) => {
    actions.forEach(action => { entity.write_context.capabilities['batch.' + action] = false; });
    entity.write_context.blocked_reasons = actions.map(action => ({ action: 'batch.' + action, message }));
    return entity;
  };
  started.protected = true; started.relationships.execution_reference_count = 1; started.operations[0].editable = false;
  blockSync(started, ['delete', 'operation_update', 'sync_confirm'], protectedReason);
  // 详情由宿主经真实 BatchAPI / transport 读取，BatchDetail 只渲染宿主写入依据的现值。
  const detailProps = { read: { loading: false, error: null, reload() {} }, onBack() {}, onEdit() {}, onDelete() {}, onOperation() {}, onSync() {}, onMaterials() {}, disabled: false };
  async function renderDetail(entity) {
    const detailEnv = environment({ 'GET /api/workbench/v1/entities/batch/*': () => envelope(entity) });
    const { BatchDetail } = detailEnv.getMod('BatchDetail.jsx');
    const result = await detailEnv.getMod('BatchAPI.js').default.detail(batchRef);
    const tree = detailEnv.h.render(() => BatchDetail({ ...detailProps, result })); detailEnv.h.unmount();
    return tree;
  }
  const detailTree = await renderDetail(started);
  assert.match(text(detailTree), /批次状态加工中/);
  // 受保护提示直接显示后端关闭工序编辑的那条原因：外协登记与排产或报工两种结论由 batch_action_policy 按先后给出，页面不按计数自选文案。
  const restriction = tree => text(find(find(tree, 'div', props => props.className === 'batch-restriction'), 'p'));
  assert.equal(restriction(detailTree), protectedReason);
  const outsourcingReason = '已有外协发出或回厂登记，不能删除、重建或编辑工序，以免原登记无法继续核对回厂。';
  const outsourced = clone(started); outsourced.relationships.outsourcing_reference_count = 1;
  blockSync(outsourced, ['delete', 'operation_update', 'sync_confirm'], outsourcingReason);
  assert.equal(restriction(await renderDetail(outsourced)), outsourcingReason);
  const operationCells = nodes(find(detailTree, 'table', props => props['aria-label'] === '批次工序')).filter(node => ['th', 'td'].includes(node.type)).map(text);
  assert(operationCells.includes('执行状态') && operationCells.includes('已开工') && operationCells.includes('自制'), operationCells.join(' | '));
  // 「更新条件」与「预检工序更新」的禁用原因都直接显示后端发布的 sync_confirm 阻断原因：受保护、物料使用工序绑定、
  // 模板缺项按后端的先后只给一条，页面不自己重判；没有阻断才说可以预检。
  const syncCondition = tree => text(find(find(tree, 'div', props => props.className === 'batch-fact-full'
    && text(props.children).startsWith('更新条件')), 'dd'));
  const syncButton = tree => find(tree, 'button', props => props['aria-label'] === '预检工序更新');
  assert.equal(syncCondition(detailTree), protectedReason);
  assert.equal(syncButton(detailTree).props.reason, protectedReason);
  const incomplete = entity => { entity.template = { complete: false, operation_count: 1, diagnostics: [{ code: 'data_gap', message: '工序 10 未填单件工时。' }] }; return entity; };
  const protectedGap = incomplete(clone(started));
  assert.equal(syncCondition(await renderDetail(protectedGap)), protectedReason, 'Protection outranks a template gap');
  const boundReason = '物料需求已绑定本批使用工序，请先在物料需求中改为开工前用料，再更新工艺并重新选择使用工序。';
  const bound = incomplete(clone(full)); bound.relationships.material_stage_bound = true;
  blockSync(bound, ['sync_confirm'], boundReason);
  const boundTree = await renderDetail(bound);
  assert.equal(syncCondition(boundTree), boundReason, 'A bound material stage outranks a template gap');
  assert.equal(syncButton(boundTree).props.reason, boundReason);
  const gapReason = '工艺资料还有缺项，请先补齐下列内容。';
  const gapOnly = blockSync(incomplete(clone(full)), ['sync_confirm'], gapReason);
  const gapTree = await renderDetail(gapOnly);
  assert.equal(syncCondition(gapTree), gapReason);
  assert.equal(syncButton(gapTree).props.reason, gapReason);
  const readyTree = await renderDetail(clone(full));
  assert.equal(syncCondition(readyTree), '工艺资料齐全，可以预检本次更新。');
  assert.equal(syncButton(readyTree).props.reason, '');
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

  // BatchForms SyncPreview cleared_resources 以唯一 business_code 为 React key（即使 operation_ref 为 null 不撞 key）；
  // BatchMaterialEditor 展示物料行自身 issues（如跨批归属异常 material_stage_invalid）且默认保持 keep_unbound_stage 语义。
  {
    const extraBuilt = compile({
      sources: ['BatchForms.jsx', 'BatchMaterialEditor.jsx'].map(name => ({ path: name, code: fs.readFileSync(path.join(app, name), 'utf8') })),
    });
    const extraEnv = environment();
    extraEnv.context.__wbRuntime.setStubs({
      'BatchControls.jsx': { BaseFields: () => null, display: (_k, v) => String(v || ''), rawDateEntry: () => null, rawDateEntries: () => null },
      'ResourceForms.jsx': { Feedback: () => null },
      'ResourceControls.jsx': {
        Button: props => extraEnv.h.React.createElement('button', props, props.children),
        Modal: props => extraEnv.h.React.createElement('div', props, props.children, props.footer),
        ErrorBox: () => null,
        Field: props => extraEnv.h.React.createElement('label', props, props.children),
        FieldCell: props => props.children,
        Pager: () => null,
        Issues: ({ issues }) => issues && issues.length ? extraEnv.h.React.createElement('div', { 'data-issues': true }, issues.map(i => i.message).join('；')) : null,
      },
      'WorkbenchGuards.js': { useDirtyGuard: () => 'owner', confirmLeave: async () => true },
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
    const syncTree = expand(extraEnv.h.render(() => Preview({
      preview: {
        operation: 'batch.sync_confirm', entity_ref: batchRef, preview_ref: 'p'.repeat(32), write_context: detailContext,
        change_counts: { added: 0, removed: 0, updated: 2, unchanged: 0 }, changes: [], external_groups: { before: [], after: [] },
        cleared_resources: [
          { operation_ref: null, sequence: 10, business_code: 'B001-10', machine: { label: 'M1' }, operator: null },
          { operation_ref: null, sequence: 20, business_code: 'B001-20', machine: { label: 'M2' }, operator: null },
        ],
        warnings: [],
      },
      confirmable: true, command: commandStub({ phase: 'idle', locked: false }), onClose() {}, onCommitted() {},
    })));
    const clearedLis = nodes(syncTree).filter(n => n.type === 'li' && text(n).startsWith('B001-'));
    assert.deepEqual(clearedLis.map(n => n.props.key), ['B001-10', 'B001-20'], 'SyncPreview cleared_resources uses unique business_code keys even when operation_ref is null');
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
      operation: 'batch.bulk_confirm', preview_ref: 'p'.repeat(32), action: 'delete', count: 1,
      write_context: { ...previewContext, expires_at: '2000-01-01T00:00:00' },
      rows: [{ entity_ref: batchRef, before: full, after: null }], warnings: [],
    };
    const expiredTree = expand(delEnv.h.render(() => DelPreview({
      preview: expiredDeletePreview, confirmable: true,
      command: commandStub({ phase: 'idle', busy: false, unconfirmed: false, revoked: false }),
      onClose() {}, onCommitted() {},
    })));
    assert.equal(find(expiredTree, 'input', props => props.type === 'checkbox').props.disabled, true, 'Expired preview disables acknowledgement checkbox');
    assert.equal(find(expiredTree, 'button', props => text(props.children) === '确认删除').props.disabled, true, 'Expired preview disables non-unconfirmed confirm button');
    let replayed = 0;
    const unconfirmedTree = expand(delEnv.h.render(() => DelPreview({
      preview: expiredDeletePreview, confirmable: true,
      command: commandStub({ phase: 'rejected', busy: false, unconfirmed: true, revoked: false, replay() { replayed++; } }),
      onClose() {}, onCommitted() {},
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
    matEntity.materials.requirements = [{
      row_key: 'rk-cross', material_ref: 'e'.repeat(48), business_code: 'MAT-9', label: '特钢', unit: 'kg',
      required_quantity: 5, available_quantity: 2, operation_ref: null, stage_operation_label: '使用工序归属异常',
      issues: [{ code: 'material_stage_invalid', message: '使用工序不属于当前批次，请重新选择本批工序或改为开工前用料。' }],
      arrivals: [],
    }];
    const matCommand = commandStub({ phase: 'idle', locked: false, clearRejection() {}, reset() {}, submit: async (_k, _a, _r, _c, payload) => { submittedPayloads.push(payload); } });
    // 编辑器从宿主的批次详情写入依据取开窗现值（真实 useWriteBasis，与宿主同一张拒绝登记表）。
    const { useWriteBasis: matBasisOf } = matEnv.getMod('shared/session/write-basis.js'), matSource = envelope(matEntity);
    const renderMatEditor = () => expand(matEnv.h.render(() => MatEditor({ basis: matBasisOf(matCommand.ledger, matSource), command: matCommand, onCommitted() {}, onClose() {} })));
    const matTree = renderMatEditor();
    assert(text(matTree).includes('使用工序不属于当前批次，请重新选择本批工序或改为开工前用料。'), 'BatchMaterialEditor renders material row issues');
    const stageSelect = find(matTree, 'select', props => props['aria-label'] === 'MAT-9使用工序');
    assert.equal(stageSelect.props.value, '__keep_stage__', 'Untouched invalid stage preserves keep_unbound_stage sentinel');
    await find(matTree, 'form').props.onSubmit({ preventDefault() {} });
    assert.equal('operation_ref' in submittedPayloads[0].rows[0], false, 'Saving without changing the stage select keeps keep_unbound_stage (omits operation_ref)');
    stageSelect.props.onChange({ target: { value: '' } });
    const updatedMatTree = renderMatEditor();
    await find(updatedMatTree, 'form').props.onSubmit({ preventDefault() {} });
    assert.strictEqual(submittedPayloads[1].rows[0].operation_ref, null, 'Explicitly selecting 开工前用料 clears keep_unbound_stage and submits operation_ref: null');
    matEnv.h.unmount();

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
    const baseProps = { creating: false, command: editorCmd, onClose() {}, onCommitted() {} };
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

    const bulkPreviewTree = expand(dateEnv.h.render(() => RealPreview({
      preview: {
        operation: 'batch.bulk_confirm', preview_ref: 'p'.repeat(32), action: 'update', count: 1,
        write_context: previewContext,
        rows: [{ entity_ref: batchRef, before: badBatch, after: { ...badBatch, fields: { ...badBatch.fields, due_date: '2026-10-22', ready_date: '2026-10-20' } } }],
        warnings: [],
      },
      confirmable: true, command: commandStub({ phase: 'idle', busy: false, unconfirmed: false, revoked: false }),
      onClose() {}, onCommitted() {},
    })));
    assert.match(text(bulkPreviewTree), /交期无效/);
    assert.match(text(bulkPreviewTree), /齐套日期无效/);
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
            preview_ref: 'p'.repeat(32), count: 1, can_confirm: true, warnings: [], deleted: [],
            write_context: previewContext,
            rows: [{ row: 2, business_code: 'B001', action: 'update', errors: [], before: badBatch, input: { fields: { due_date: '2026-10-22', ready_date: '2026-10-20' } } }],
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

    const { PreflightBatchPicker } = dateEnv.getMod('PreflightBatchPicker.jsx');
    const pickerHost = hooks(); dateEnv.context.React = pickerHost.React;
    const pickerTree = expand(pickerHost.render(() => PreflightBatchPicker({
      selected: [], onChange() {}, disabled: false, startDate: '2026-10-18', knownCodes: new Map(), onRememberCodes() {},
    })));
    assert.match(text(pickerTree), /交期：交期无效/);
    const pickerRefText = text(find(pickerTree, 'details', props => props.className === 'wb-ref'));
    assert.match(pickerRefText, /原交期.*2026-10-21 12:30:00/);
    assert.doesNotMatch(pickerRefText, /37|normal|yes|quantity|priority|ready_status/, '排产选批原值说明不把普通字段误标为原日期');
    pickerHost.unmount();
    dateEnv.h.unmount();
  }

  await calendarRefreshContracts();
  console.log('batch summary/detail and lazy operation request contracts passed');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
