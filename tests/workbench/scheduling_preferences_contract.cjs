'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { spawnNodeSync } = require('../_support/spawn_node.cjs');
const { compile } = require('../../scripts/workbench/compile.cjs');
const { memoryStorage } = require('../_support/memory_storage.cjs');

// Run the current source through the isolated vm.Context sandbox with the real transport and browser storage.
async function contract(h, assert) {
  const w = h.runtime, getMod = rel => w.__wbRuntime.getModule(rel);
  const C = getMod('PreflightContract.js');
  const RunPresentation = getMod('RunPresentation.js');
  const PreflightAPI = getMod('PreflightAPI.js');
  const WorkbenchPageContext = getMod('WorkbenchPageContext.jsx');
  const { PreflightWorkspace } = getMod('PreflightWorkspace.jsx');
  const PreflightControls = getMod('PreflightControls.jsx');
  const PreflightBatchPicker = getMod('PreflightBatchPicker.jsx').default;
  const APSBatchContract = getMod('BatchContract.js');
  const RunJobAPI = getMod('RunJobAPI.js');
  const { RunJobPanel } = getMod('RunJobPanel.jsx');
  const RunJobControls = getMod('RunJobControls.jsx');
  const WorkbenchTerms = getMod('WorkbenchTerms.js');
  const APSWorkbenchTransport = getMod('shared/network/transport.js');
  const { RunWorkspace } = getMod('SchedulingWorkspace.jsx');
  const batch = h.reference(1), other = h.reference(2), inputRef = 'i'.repeat(32), writeToken = 'w'.repeat(32);
  const input = C.initialState({ batch_refs: [batch, other], start_date: '2026-10-11', end_date: '2026-10-17',
    ready_check: true, material_strategy: 'stage', missing_resource_policy: 'exclude', completed_policy: 'preserve_actuals', hold_window: null }).value;
  const envelope = (data, snapshot_ref = 's'.repeat(32)) => ({ ok: true, schema_version: 1, data, warnings: [], meta: { source: 'production',
    time_basis: 'factory_local', request_ref: 'a'.repeat(32), snapshot_ref, as_of: '2026-10-11T08:00:00' } });
  const jobScope = { start_date: input.start_date, end_date: input.end_date, ready_check: input.ready_check,
    material_strategy: input.material_strategy, missing_resource_policy: input.missing_resource_policy,
    completed_policy: input.completed_policy, hold_window: input.hold_window, batch_count: input.batch_refs.length,
    // 受理范围覆盖所选批次的全部工序（facts/decision_read_model.py _admission_scope）：两批各一道。
    operation_count: 2, batches: input.batch_refs.map((batch_ref, index) => ({batch_ref,batch_id:'B'+(index+1),part_no:'P'+(index+1),part_label:'零件'+(index+1),quantity:10})),
    objective_label:'减少超期批次',selection:'explicit_batches',basis:'captured_at_run_admission',
    // Every admitted run records its unified run options (core/services/workbench/run/jobs.py).
    run_options:{primary_objective:'min_overdue',target_objectives:['min_overdue','min_tardiness','min_changeover'],
      time_budget_seconds:17,algo_mode:'improve',graph_analysis_mode:'off'} };
  const timed = { accepted_at:'2026-10-11T08:00:00.000000',started_at:'2026-10-11T08:00:00.100000',finished_at:'2026-10-11T08:00:00.189123' };
  assert.equal(RunPresentation.elapsed(timed),'0.089123 秒','Real saved microseconds survive the elapsed display');
  assert.equal(RunPresentation.elapsed({...timed,started_at:'2026-10-11T08:00:00',finished_at:'2026-10-11T08:00:01'}),'1 秒','Second-precision history does not invent fractions');
  assert.equal(RunPresentation.elapsed({...timed,started_at:'2026-10-11T08:00:00',finished_at:'2026-10-11T08:00:00'}),'起止记录在同一秒（记录精确到秒）','A same-second old record states its saved precision');
  assert.equal(RunPresentation.elapsed({...timed,started_at:'2026-10-11T08:00:00.100',finished_at:'2026-10-11T08:00:00.189123'}),'0.089 秒','Elapsed precision uses the coarser saved endpoint');
  assert.equal(RunPresentation.elapsed({...timed,started_at:'2026-03-08T01:30:00',finished_at:'2026-03-08T02:30:00'}),'1 小时 0 分钟 0 秒','Factory duration uses the saved fields even across browser DST');
  // 排产偏好只读一次、不续读，后端按 unbound_snapshot 答 snapshot_ref: null（web/routes/workbench/preflight.py scheduling_preferences_read）。
  const preferences = (value, token = writeToken) => envelope({ input: value, write_context: { write_token: token,
    expires_at: '2026-10-11T09:00:00', capabilities: { 'scheduling.preferences.save': true }, blocked_reasons: [] } }, null);
  const receipt = value => ({ ok: true, result: 'committed', receipt_ref: 'c'.repeat(32), replayed: false, data: { input: value }, warnings: [] });
  const response = (value, status = 200) => ({ ok: status < 400, status, headers: { get: () => 'application/json' }, json: async () => value });
  // 路由要给出非 200 应答时返回 Answer；其余返回值按 200（排产受理 202）JSON 应答。
  class Answer { constructor(value, status) { this.response = response(value, status); } }
  const failed = message => new Answer({ ok: false, committed: false, error: { code: 'read_failed', message, fields: [], retryable: true, request_ref: '1'.repeat(32) } }, 500);
  const batchPath = '/api/workbench/v1/entities/batch/';
  const requests = [];
  let route;
  w.location.origin = 'http://localhost';
  w.crypto = { getRandomValues: bytes => { bytes.fill(7); return bytes; } };
  w.fetch = async (url, options) => {
    const request = { path: new URL(url, w.location.href).pathname, method: options.method || 'GET',
      body: options.body ? JSON.parse(options.body) : null, signal: options.signal };
    requests.push(request);
    const answer = await route(request);
    return answer instanceof Answer ? answer.response : response(answer, request.path.endsWith('/runs') && request.method === 'POST' ? 202 : 200);
  };

  // An earlier read must not become the write credential; each save reads the current context.
  const freshPrefKey = () => ({ isUnconfirmed: () => false, peek: () => null, acquire: (wt, payload) => ({ requestKey: w.__wbRuntime.getModule('shared/network/transport.js').requestKey('preferences'), writeToken: wt, payload }) });
  let reads = 0;
  route = request => request.method === 'GET' ? preferences(null, (++reads === 1 ? 'o' : 'n').repeat(32)) : receipt(request.body.input);
  await PreflightAPI.preferences(); await PreflightAPI.savePreferences(input, undefined, freshPrefKey());
  assert.deepStrictEqual(requests.map(row => row.method), ['GET', 'GET', 'POST']);
  assert.strictEqual(requests[2].body.write_token, 'n'.repeat(32));
  assert(/^preferences-[0-9a-f]{48}$/.test(requests[2].body.request_key));
  h.equal(requests[2].body.input, input);
  const sortedKeys = obj => Object.fromEntries(Object.keys(obj).sort().map(key => [key, obj[key]]));
  requests.length = 0;
  route = () => preferences(sortedKeys(input));
  h.equal(await PreflightAPI.savePreferences(C.admitDraft({ ...input, batch_refs: [other, batch] }).input, undefined, freshPrefKey()), input);
  assert.deepStrictEqual(requests.map(row => row.method), ['GET'], 'The same normalized selection must not create a write even with sorted backend keys');
  requests.length = 0;
  route = request => request.method === 'GET' ? preferences(null) : receipt(sortedKeys(request.body.input));
  h.equal(await PreflightAPI.savePreferences(input, undefined, freshPrefKey()), input);

  // Uncertain/inconsistent writes stop the caller; none substitutes defaults.
  route = request => request.method === 'GET' ? preferences(null) : { ok: true, data: { input } };
  await assert.rejects(PreflightAPI.savePreferences(input, undefined, freshPrefKey()), error => /保存结果不完整/.test(error.message));

  const options = seconds => ({ primary_objective: 'min_overdue',
    target_objectives: ['min_overdue', 'min_tardiness', 'min_changeover'], time_budget_seconds: seconds, algo_mode: 'improve', graph_analysis_mode: 'off' });
  function checked(value, seconds = value.time_budget_seconds === undefined ? 17 : value.time_budget_seconds) {
    const normalized = C.initialState({ ...value, time_budget_seconds: seconds }).value;
    const counts = Object.fromEntries(['ready_tasks', 'auto_assign_required', 'skipped_tasks', 'blocked_tasks', 'protected_tasks',
      'eligible_tasks', 'selected_batches', 'selected_tasks', 'no_route_batches', 'unready_batches', 'missing_resource_tasks',
      'actual_fact_tasks', 'held_tasks', 'hold_window_tasks'].map(key => [key, 0]));
    counts.selected_batches = value.batch_refs.length;
    return envelope({ input_ref: inputRef, input_expires_at: '2026-10-11T09:00:00', normalized_input: normalized, run_options: options(seconds), counts, tasks: [],
      blockers: [], warnings: [], run_blocked_reasons: [{ code: 'preview_required', message: '请核对本次排产条件。' }],
      calendar_check: 'not_evaluated', config_scope: 'single_run', run_blocked: true,
      write_context: { write_token: null, capabilities: { 'scheduling.run': false } }, no_route_batches: [], unready_batches: [],
      included_batches: [], excluded_batches: value.batch_refs.map(batch_ref => ({ batch_ref, batch_id: 'B1' })),
      scope: { source: 'production', batch_refs: value.batch_refs }, effective_config: { ready_check: normalized.ready_check,
        material_strategy: normalized.material_strategy, missing_resource_policy: normalized.missing_resource_policy,
        completed_policy: normalized.completed_policy, hold_window: value.hold_window === undefined ? null : value.hold_window,
        hold_window_source: value.hold_window === undefined ? 'default' : 'explicit' },
      effective_start: value.start_date + 'T00:00:00', eligible_tasks: 0, auto_assign_required: 0, skipped_tasks: 0 });
  }
  // A persistent root-only hook fixture executes the real component's effects and event callbacks.
  function hooks() {
    let cursor = 0; const slots = [], effects = [];
    const same = (a, b) => a && b && a.length === b.length && a.every((value, i) => value === b[i]);
    const memo = (fn, deps) => { const i = cursor++; if (!slots[i] || !same(slots[i].deps, deps)) slots[i] = { deps, value: fn() }; return slots[i].value; };
    const useState = initial => { const i = cursor++; if (!slots[i]) slots[i] = { value: typeof initial === 'function' ? initial() : initial };
      return [slots[i].value, value => { slots[i].value = typeof value === 'function' ? value(slots[i].value) : value; }]; };
    const useRef = value => { const i = cursor++; if (!slots[i]) slots[i] = { current: value }; return slots[i]; };
    const useEffect = (fn, deps) => { const i = cursor++, old = slots[i]; if (!old || !same(old.deps, deps)) {
      slots[i] = { deps, cleanup: old && old.cleanup }; effects.push(() => { if (slots[i].cleanup) slots[i].cleanup(); slots[i].cleanup = fn(); }); } };
    const fixture = { useState, useRef, useMemo: memo, useCallback: (fn, deps) => memo(() => fn, deps), useEffect, useLayoutEffect: useEffect, useId: () => ':sp:',
      useReducer: (fn, initial) => { const [value, set] = useState(initial); return [value, action => set(old => fn(old, action))]; } };
    return { render(component, props) { cursor = 0; Object.assign(w.React, fixture); return component(props); },
      flush() { while (effects.length) effects.shift()(); },
      unmount() { slots.forEach(slot => { if (slot.cleanup) slot.cleanup(); }); } };
  }
  const turns = async () => { for (let i = 0; i < 30; i++) await Promise.resolve(); };
  // 错误框由显示层 WorkbenchError 判定上屏文案，展开成它真实渲染出的节点再查。
  const { WorkbenchError, WorkbenchReference } = getMod('WorkbenchReferences.jsx');
  const nodes = tree => tree == null || typeof tree !== 'object' ? [] : Array.isArray(tree) ? tree.flatMap(nodes)
    : tree.type === WorkbenchError ? nodes(WorkbenchError(tree.props)) : [tree, ...nodes(tree.props.children)];
  const text = tree => tree == null || typeof tree === 'boolean' ? '' : typeof tree !== 'object' ? String(tree) : Array.isArray(tree) ? tree.map(text).join('') : text(tree.props.children);
  let remembered = null;
  WorkbenchPageContext.useSnapshot = (value, enabled) => { if (enabled) remembered = value; };
  const workspace = hooks(), noRunPanel = () => null, preflightProps = { initialContext: {}, renderRunPanel: noRunPanel };
  route = request => request.path.endsWith('/preferences') ? request.method === 'GET' ? preferences(input) : receipt(request.body.input) : checked(request.body);
  requests.length = 0;
  workspace.render(PreflightWorkspace, preflightProps); workspace.flush(); await turns();
  let tree = workspace.render(PreflightWorkspace, preflightProps);
  assert.deepStrictEqual(requests.map(row => [row.method, row.path]), [['GET', '/api/workbench/v1/scheduling/preferences'], ['POST', '/api/workbench/v1/scheduling/preflight']],
    'Opening restores saved input and only runs the read-only preflight');
  h.equal(requests[1].body, input);
  assert.strictEqual(nodes(tree).find(node => node.type === 'input' && node.props['aria-label'] === '计划开始日期').props.value, input.start_date);
  // 批次选择器按本次排产开始日期判断已完工批次是否已结案。
  nodes(tree).find(node => node.type === PreflightControls.Button && text(node) === '选择批次').props.onClick();
  tree = workspace.render(PreflightWorkspace, preflightProps);
  assert.strictEqual(nodes(tree).find(node => node.type === PreflightBatchPicker).props.startDate, input.start_date);
  nodes(tree).find(node => node.type === 'input' && node.props['aria-label'] === '计划结束日期').props.onChange({ target: { value: '2026-10-18' } });
  tree = workspace.render(PreflightWorkspace, preflightProps);
  const recheck = nodes(tree).find(node => node.type === PreflightControls.Button && ['重新检查', '开始排产检查'].includes(text(node)));
  requests.length = 0; await recheck.props.onClick();
  assert.deepStrictEqual(requests.map(row => [row.method, row.path]), [['GET', '/api/workbench/v1/scheduling/preferences'], ['POST', '/api/workbench/v1/scheduling/preferences'], ['POST', '/api/workbench/v1/scheduling/preflight']],
    'A changed selection is saved before the next check');
  h.equal(requests[1].body.input, requests[2].body);
  assert.strictEqual(requests[2].body.end_date, '2026-10-18');
  tree = workspace.render(PreflightWorkspace, preflightProps);
  route = request => request.method === 'GET' ? preferences(input) : { ok: true, data: { input } };
  requests.length = 0;
  await nodes(tree).find(node => node.type === PreflightControls.Button && text(node) === '重新检查').props.onClick();
  assert.deepStrictEqual(requests.map(row => row.path), ['/api/workbench/v1/scheduling/preferences', '/api/workbench/v1/scheduling/preferences'],
    'A failed save must stop the next preflight');
  assert(nodes(workspace.render(PreflightWorkspace, preflightProps)).some(node => node.type === PreflightControls.ErrorBox && node.props.error),
    'The workspace must expose the save failure');
  workspace.unmount();

  // A fresh form restores saved rules, while a batch-only navigation replaces only the saved selection.
  for (const hold of [undefined, null, { start: '2026-10-11T08:00:00', end: '2026-10-11T12:00:00.123456' }]) {
    const saved = C.initialState({ ...input, time_budget_seconds: 17, hold_window: hold }).value;
    const savedBefore = h.clone(saved);
    for (const [context, refs] of [[{}, saved.batch_refs], [{ scope: { source: 'production', batch_refs: [other] } }, [other]],
      [{ entity_ref: other }, [other]], [{ scope: { source: 'production', batch_refs: [] } }, []]]) {
      const state = hooks(), props = { initialContext: context, renderRunPanel: noRunPanel }, expected = C.initialState({ ...saved, batch_refs: refs }).value;
      route = request => request.path.endsWith('/preferences') ? preferences(saved) : checked(request.body);
      requests.length = 0;
      state.render(PreflightWorkspace, props); state.flush(); await turns();
      const restored = state.render(PreflightWorkspace, props), rules = nodes(restored).find(node => node.type === PreflightControls.Rules);
      h.equal(rules.props.value, expected);
      h.equal(saved, savedBefore);
      assert.deepStrictEqual(requests.map(row => row.path), ['/api/workbench/v1/scheduling/preferences',
        ...(refs.length ? ['/api/workbench/v1/scheduling/preflight'] : [])], 'Opening only reads preferences and checks the exact new scope');
      if (refs.length) h.equal(requests[1].body, expected);
      assert(!requests.some(row => row.path.endsWith('/preferences') && row.method === 'POST'), 'Opening never saves preferences');
      state.unmount();
    }
  }
  // 页面记忆与地址定位同在顶层带返回信封：去批次补资料再回来，返回链仍在。
  {
    const back = { view: 'analysis', context: { source: 'run_history', history_topic: 'decision_history', decision_history_context: { query: {} } } };
    const state = hooks(), props = { initialContext: { entity_ref: other, return_to: back }, renderRunPanel: noRunPanel };
    route = request => request.path.endsWith('/preferences') ? preferences(input) : checked(request.body); remembered = null;
    state.render(PreflightWorkspace, props); state.flush(); await turns(); state.render(PreflightWorkspace, props);
    assert.strictEqual(remembered.return_to, back, 'Preflight page memory keeps the return envelope at the top level');
    h.equal(Object.fromEntries(Object.entries(remembered).filter(([key]) => key !== 'return_to')), C.initialState({ ...input, batch_refs: [other] }).value);
    state.unmount();
  }
  // 键集由受控导航声明在 WorkbenchNavigation.admit 准入（runtime_reuse_contract 覆盖）；页面只核取值。
  for (const context of [{ scope: { source: 'sample', batch_refs: [other] } }]) {
    const state = hooks(), props = { initialContext: context, renderRunPanel: noRunPanel };
    route = () => preferences(input); requests.length = 0;
    state.render(PreflightWorkspace, props); state.flush(); await turns();
    assert(nodes(state.render(PreflightWorkspace, props)).some(node => node.type === PreflightControls.ErrorBox && node.props.error),
      'An invalid explicit navigation remains invalid instead of restoring a wider saved scope');
    assert.equal(requests.length, 1); state.unmount();
  }
  // 默认时段转显式编辑按 T00:00:00 边界裁剪；手填空格/短微秒草稿在校验、页面记忆、保存偏好、预检与 matchesCurrentScope 全链同源规范化，保留工序时间展示到微秒。
  {
    const defaultHold = { start: '2026-10-10T00:00:00', end: '2026-10-20T00:00:00' };
    const heldTask = {
      operation_ref: h.reference(61), operation_code: 'B1-OP10', batch_ref: batch, batch_id: 'B1',
      sequence: 10, label: '车削', piece_id: null, status: 'eligible', issues: [], material_ready_date: null,
      held: { basis: 'hold_window', start: '2026-10-11T08:00:00.100000', end: '2026-10-11T08:00:00.900000' },
      execution: { first_actual_start: null, confirmed_finish: null, remaining_quantity: null },
    };
    const state = hooks(), base = C.initialState({ ...input, batch_refs: [batch] }).value; delete base.hold_window;
    let currentSaved = base;
    route = request => {
      if (request.path.endsWith('/preferences')) {
        if (request.method === 'GET') return preferences(currentSaved);
        currentSaved = request.body.input;
        return receipt(currentSaved);
      }
      const res = checked(request.body);
      if (request.body.hold_window === undefined) {
        res.data.effective_config = { ...res.data.effective_config, hold_window: defaultHold, hold_window_source: 'default' };
      } else {
        res.data.tasks = [heldTask];
        res.data.counts.hold_window_tasks = 1;
        res.data.counts.held_tasks = 1;
      }
      return res;
    };
    const expandAll = el => hooks().render(() => {
      const walk = node => node == null || typeof node !== 'object' ? node
        : Array.isArray(node) ? node.map(walk)
        : typeof node.type === 'function' && node.type !== PreflightControls.Button ? walk(node.type(node.props))
        : { ...node, props: { ...node.props, children: walk(node.props.children) } };
      return walk(el);
    });
    remembered = null; requests.length = 0;
    state.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel }); state.flush(); await turns();
    let tree = state.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
    let rulesEl = nodes(tree).find(node => node.type === PreflightControls.Rules);
    let rulesTree = expandAll(rulesEl);
    const holdEndInput = nodes(rulesTree).find(node => node.type === 'input' && node.props['aria-label'] === '不重排时段结束');
    assert.strictEqual(holdEndInput.props['data-picker-type'], 'factory-local');
    assert.strictEqual(holdEndInput.props.value, '2026-10-20T00:00:00');
    // 修改结束端为手填短微秒 '2026-10-11 08:30:00.5'，未改动的开始端按 T00:00:00 下界裁剪为 '2026-10-11T00:00:00'。
    await holdEndInput.props.onChange({ target: { value: '2026-10-11 08:30:00.5' } });
    tree = state.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
    rulesEl = nodes(tree).find(node => node.type === PreflightControls.Rules);
    rulesTree = expandAll(rulesEl);
    h.equal(rulesEl.props.value.hold_window, { start: '2026-10-11T00:00:00', end: '2026-10-11 08:30:00.5' });
    assert(!nodes(rulesTree).some(node => node.props && node.props.role === 'alert'), 'Valid shorthand microsecond draft produces no false alert');
    h.equal(remembered.hold_window, { start: '2026-10-11T00:00:00', end: '2026-10-11T08:30:00.500000' });
    requests.length = 0;
    await nodes(tree).find(node => node.type === PreflightControls.Button && ['重新检查', '开始排产检查'].includes(text(node))).props.onClick();
    await turns();
    tree = state.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
    const expectedHold = { start: '2026-10-11T00:00:00', end: '2026-10-11T08:30:00.500000' };
    h.equal(requests[1].body.input.hold_window, expectedHold);
    h.equal(requests[2].body.hold_window, expectedHold);
    const holdSummaryEl = nodes(tree).find(node => node.type === PreflightControls.HoldSummary);
    assert(holdSummaryEl, 'Preflight result is retained via normalized matchesCurrentScope instead of being dropped');
    const summaryTree = expandAll(holdSummaryEl);
    assert(text(summaryTree).includes('2026-10-11 08:00:00.100000 至 2026-10-11 08:00:00.900000'), 'HoldSummary retains microsecond precision');
    const detailSection = nodes(tree).find(node => typeof node.type === 'function' && node.type.name === 'Details');
    const detailTree = expandAll(detailSection);
    assert(text(detailTree).includes('2026-10-11 08:00:00.100000 至 2026-10-11 08:00:00.900000'), 'Preflight Details retains microsecond precision');
    state.unmount();
  }
  // R3-OD-1 & R4-OD-1 & R5-OD-1a：恢复偏好首读直接复用 C.initialState 规范产物与 bounds（含内部 holdBounds 调用计数锁死恢复窗口仅算 1 次）；编辑草稿由 C.admitDraft 一次性完成 factoryTime 解析、holdBounds 计算与结构化 holdProblem 产出，子组件直接消费 bounds 零重算。
  {
    const DatePickerModel = getMod('WorkbenchDatePickerModel.js');
    const Kit = getMod('shared/contract/kit.js');
    const origInitialState = C.initialState, origAdmitDraft = C.admitDraft, origFactoryTime = DatePickerModel.factoryTime, origLocalTime = Kit.localTime, origIsDate = Kit.isDate, origMoveDay = Kit.moveDay;
    const counts = { initialSaved: 0, admitDraft: 0, savedRangeIsDate: 0, savedRangeMoveDay: 0, factoryTime: 0, localTime: 0 };
    const resetCounts = () => {
      counts.initialSaved = 0; counts.admitDraft = 0;
      counts.savedRangeIsDate = 0; counts.savedRangeMoveDay = 0; counts.factoryTime = 0; counts.localTime = 0;
    };
    const savedMicro = C.initialState({
      ...input,
      batch_refs: [batch],
      hold_window: { start: '2026-10-11T08:00:00.123456', end: '2026-10-11T12:00:00.654321' },
    }).value;
    const prebuiltPreflight = checked(savedMicro);
    const expandAll = el => hooks().render(() => {
      const walk = node => node == null || typeof node !== 'object' ? node
        : Array.isArray(node) ? node.map(walk)
        : typeof node.type === 'function' && node.type !== PreflightControls.Button ? walk(node.type(node.props))
        : { ...node, props: { ...node.props, children: walk(node.props.children) } };
      return walk(el);
    });
    C.initialState = (arg, ...rest) => { if (arg !== undefined) counts.initialSaved++; return origInitialState(arg, ...rest); };
    C.admitDraft = (...args) => { counts.admitDraft++; return origAdmitDraft(...args); };
    DatePickerModel.factoryTime = (...args) => { counts.factoryTime++; return origFactoryTime(...args); };
    Kit.localTime = (...args) => { counts.localTime++; return origLocalTime(...args); };
    Kit.isDate = (value, ...rest) => {
      if (value === savedMicro.start_date || value === savedMicro.end_date) counts.savedRangeIsDate++;
      return origIsDate(value, ...rest);
    };
    Kit.moveDay = (day, offset, ...rest) => {
      if (day === savedMicro.end_date && offset === 1) counts.savedRangeMoveDay++;
      return origMoveDay(day, offset, ...rest);
    };
    const state = hooks();
    try {
      let savedState = savedMicro;
      route = request => {
        if (request.path.endsWith('/preferences')) {
          if (request.method === 'GET') return preferences(savedState);
          savedState = request.body.input;
          return receipt(savedState);
        }
        return { ...prebuiltPreflight, data: { ...prebuiltPreflight.data, normalized_input: request.body } };
      };
      resetCounts();
      state.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
      state.flush();
      await turns();
      let tree = state.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
      let rulesTree = expandAll(nodes(tree).find(node => node.type === PreflightControls.Rules));
      assert.deepStrictEqual(
        counts,
        { initialSaved: 1, admitDraft: 0, savedRangeIsDate: 2, savedRangeMoveDay: 1, factoryTime: 0, localTime: 2 },
        'Restoring saved preferences computes holdBounds internally once via C.initialState and zero times in PreflightWorkspace'
      );

      // 编辑微秒冻结端点（手填短微秒）：C.admitDraft 单次 factoryTime 规范化并产出 bounds，零二次 localTime / holdBounds。
      resetCounts();
      const holdEndInput = nodes(rulesTree).find(node => node.type === 'input' && node.props['aria-label'] === '不重排时段结束');
      assert.equal(holdEndInput.props.min, '2026-10-11T00:00:00');
      assert.equal(holdEndInput.props.max, '2026-10-18T00:00:00');
      await holdEndInput.props.onChange({ target: { value: '2026-10-11 12:30:00.25' } });
      tree = state.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
      rulesTree = expandAll(nodes(tree).find(node => node.type === PreflightControls.Rules));
      assert(!nodes(rulesTree).some(node => node.props && node.props.role === 'alert'));
      await nodes(tree).find(node => node.type === PreflightControls.Button && ['重新检查', '开始排产检查'].includes(text(node))).props.onClick();
      await turns();
      tree = state.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
      expandAll(nodes(tree).find(node => node.type === PreflightControls.Rules));
      assert.deepStrictEqual(
        counts,
        { initialSaved: 0, admitDraft: 1, savedRangeIsDate: 2, savedRangeMoveDay: 1, factoryTime: 2, localTime: 0 },
        'Editing a microsecond hold endpoint runs factoryTime once per endpoint, internal holdBounds once inside admitDraft, and validates once across preview, save and preflight'
      );

      // 编辑越界微秒端点：同样单次准入并将结构化 holdProblem 与 bounds 下传 HoldWindow 展示。
      resetCounts();
      rulesTree = expandAll(nodes(tree).find(node => node.type === PreflightControls.Rules));
      await nodes(rulesTree).find(node => node.type === 'input' && node.props['aria-label'] === '不重排时段开始').props.onChange({ target: { value: '2026-10-11 13:00:00.5' } });
      tree = state.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
      rulesTree = expandAll(nodes(tree).find(node => node.type === PreflightControls.Rules));
      const holdAlert = nodes(rulesTree).find(node => node.props && node.props.role === 'alert');
      assert(holdAlert && /不重排时段/.test(text(holdAlert)), 'HoldWindow displays holdProblem passed from PreflightWorkspace');
      assert.deepStrictEqual(
        counts,
        { initialSaved: 0, admitDraft: 1, savedRangeIsDate: 2, savedRangeMoveDay: 1, factoryTime: 2, localTime: 0 },
        'Invalid hold endpoint still runs factoryTime once per endpoint and internal holdBounds once inside admitDraft'
      );

      // 范围错误与不重排时段错误并存时，单次 admitDraft 同时产出范围 error、bounds=null 与 holdProblem，不靠中文前缀二次调校验。
      resetCounts();
      const combined = C.admitDraft({ ...savedMicro, start_date: '2026-10-20', end_date: '2026-10-10', hold_window: { start: '2026-10-11 13:00:00', end: '2026-10-11 12:00:00' } });
      assert.equal(combined.input, null);
      assert.equal(combined.bounds, null);
      assert(/排产日期范围/.test(combined.error.message));
      assert(/不重排时段/.test(combined.holdProblem));
      assert.deepStrictEqual(counts, { initialSaved: 0, admitDraft: 1, savedRangeIsDate: 0, savedRangeMoveDay: 0, factoryTime: 2, localTime: 0 });
    } finally {
      state.unmount();
      C.initialState = origInitialState;
      C.admitDraft = origAdmitDraft;
      DatePickerModel.factoryTime = origFactoryTime;
      Kit.localTime = origLocalTime;
      Kit.isDate = origIsDate;
      Kit.moveDay = origMoveDay;
    }
  }
  const explicitState = hooks(), explicitProps = { initialContext: C.initialState({ ...input, batch_refs: [other], start_date: '2026-10-12', hold_window: null }).value, renderRunPanel: noRunPanel };
  route = request => request.path.endsWith('/preferences') ? preferences(input) : checked(request.body); requests.length = 0;
  explicitState.render(PreflightWorkspace, explicitProps); explicitState.flush(); await turns();
  h.equal(requests[1].body, explicitProps.initialContext); explicitState.unmount();
  const emptyState = hooks(), emptyProps = { initialContext: {}, renderRunPanel: noRunPanel };
  route = () => preferences(null); requests.length = 0;
  emptyState.render(PreflightWorkspace, emptyProps); emptyState.flush(); await turns();
  assert.equal(requests.length, 1, 'Without saved preferences, an empty fresh form does not check all batches'); emptyState.unmount();

  // 预检「工时 / 工艺 / 外协」卡片与缺资料跳转按唯一 operation_code 过滤 operation_blocked，
  // 不混入 execution_resource_interval_unknown 或设备/人员缺口。
  {
    const opUnproven = h.reference(51), opGap = h.reference(52);
    const makeTask = (operation_ref, batch_ref, batch_id, code, message, operation_code = batch_id + '-OP10', sequence = 10, label = '车削') => ({
      operation_ref, operation_code, batch_ref, batch_id, sequence, label, piece_id: null, status: 'blocked',
      issues: [{ code, message }], material_ready_date: null, held: null,
      execution: { first_actual_start: null, confirmed_finish: null, remaining_quantity: null },
    });
    const navCalls = [];
    const checkPreflightGaps = async (tasks, blockers, runBlocked = blockers) => {
      const state = hooks();
      const props = { initialContext: {}, renderRunPanel: noRunPanel, onNavigate: (view, ctx) => navCalls.push({ view, ctx }) };
      route = request => {
        if (request.path.endsWith('/preferences')) return preferences(input);
        const res = checked(request.body);
        res.data.counts.blocked_tasks = tasks.length;
        res.data.counts.selected_tasks = tasks.length;
        res.data.tasks = tasks;
        res.data.blockers = blockers;
        res.data.run_blocked_reasons = runBlocked;
        return res;
      };
      state.render(PreflightWorkspace, props); state.flush(); await turns();
      const rendered = state.render(PreflightWorkspace, props);
      const gapCard = nodes(rendered).find(node => node.props && node.props.className === 'pf-check' && text(node).includes('工时 / 工艺 / 外协'));
      const gapButton = nodes(gapCard).find(node => node.type === PreflightControls.Button);
      const metricsTree = PreflightControls.Metrics({ counts: checked(input).data.counts });
      assert(text(metricsTree).includes('已阻断工序') && !text(metricsTree).includes('缺资料工序'));
      return { rendered, gapCard, gapButton, unmount: () => state.unmount() };
    };
    const unprovenOnly = await checkPreflightGaps(
      [makeTask(opUnproven, batch, 'B-UNPROVEN', 'execution_resource_interval_unknown', '已开工工序资源占用时间未知', 'B-UNPROVEN-10')],
      [{ code: 'execution_resource_interval_unknown', operation_ref: opUnproven, operation_code: 'B-UNPROVEN-10', batch_ref: batch, message: '已开工工序资源占用时间未知' }]
    );
    assert(text(unprovenOnly.gapCard).includes('0 道缺资料，0 批未生成工艺。'), text(unprovenOnly.gapCard));
    assert.strictEqual(unprovenOnly.gapButton.props.disabled, true, 'Non-data-gap blocker must not enable 处理缺项');
    unprovenOnly.unmount();

    const mixed = await checkPreflightGaps(
      [
        makeTask(opUnproven, batch, 'B-UNPROVEN', 'execution_resource_interval_unknown', '已开工工序资源占用时间未知', 'B-UNPROVEN-10'),
        makeTask(opGap, other, 'B-GAP', 'standard_hours_missing', '缺少标准工时', 'B-GAP-10'),
      ],
      [
        { code: 'execution_resource_interval_unknown', operation_ref: opUnproven, operation_code: 'B-UNPROVEN-10', batch_ref: batch, message: '已开工工序资源占用时间未知' },
        { code: 'operation_blocked', operation_ref: opGap, operation_code: 'B-GAP-10', batch_ref: other, message: '这道工序有必填资料没填。' },
      ]
    );
    assert(text(mixed.gapCard).includes('1 道缺资料，0 批未生成工艺。'), text(mixed.gapCard));
    assert.strictEqual(mixed.gapButton.props.disabled, false);
    mixed.gapButton.props.onClick();
    assert.strictEqual(navCalls.length, 1);
    assert.strictEqual(navCalls[0].view, 'batches');
    assert.strictEqual(navCalls[0].ctx.focus, undefined, '处理缺项按精确 batchIds 定位，不叠加 focus: gaps 二次过滤');
    assert.strictEqual(navCalls[0].ctx.entity_ref, other, '单批缺项直达该批次详情定位');
    h.equal(navCalls[0].ctx.batchIds, ['B-GAP']);
    mixed.unmount();

    const outOfScopeExecReason = {
      code: 'execution_resource_unknown', operation_ref: h.reference(88), operation_code: 'B-OUT-OP90',
      batch_ref: h.reference(89), batch_id: 'B-OUT', message: '实际记录的设备或人员编号不可用。',
    };
    const reasonsTree = PreflightControls.Reasons({ data: {
      tasks: [makeTask(opGap, other, 'B-GAP', 'standard_hours_missing', '缺少标准工时', 'B-GAP-20', 20, '精车')],
      included_batches: [], excluded_batches: [{ batch_ref: other, batch_id: 'B-GAP' }],
      run_blocked_reasons: [
        { code: 'operation_blocked', operation_ref: opGap, operation_code: 'B-GAP-20', batch_ref: other, message: '精车缺少工时。' },
        outOfScopeExecReason,
      ], warnings: [],
    } });
    const reasonItems = nodes(reasonsTree).filter(node => node.props && node.props['data-reason-code']);
    assert(text(reasonItems.find(n => n.props['data-reason-code'] === 'operation_blocked')).startsWith('B-GAP · 20 精车：'),
      'Operation-level reason resolves task label');
    assert(text(reasonItems.find(n => n.props['data-reason-code'] === 'execution_resource_unknown')).startsWith('B-OUT · B-OUT-OP90：'),
      'Out-of-scope execution_resource_unknown falls back to batch_id · operation_code');

    // 多批缺资料跳转（不带单批 entity_ref）。
    const opGap2 = h.reference(54);
    const multiGap = await checkPreflightGaps(
      [
        makeTask(opGap2, h.reference(55), 'B-MISS-1', 'standard_hours_missing', '缺少标准工时', 'B-MISS-1-10', 10, '车削'),
        makeTask(opGap, other, 'B-MISS-2', 'standard_hours_missing', '缺少标准工时', 'B-MISS-2-10'),
      ],
      [
        { code: 'operation_blocked', operation_ref: opGap2, operation_code: 'B-MISS-1-10', batch_ref: h.reference(55), message: '缺少工时' },
        { code: 'operation_blocked', operation_ref: opGap, operation_code: 'B-MISS-2-10', batch_ref: other, message: '缺少工时' },
      ]
    );
    assert(text(multiGap.gapCard).includes('2 道缺资料，0 批未生成工艺。'), text(multiGap.gapCard));
    multiGap.gapButton.props.onClick();
    assert.strictEqual(navCalls.length, 2);
    assert.strictEqual(navCalls[1].ctx.entity_ref, undefined, 'Multi-batch gaps do not set single entity_ref');
    h.equal(navCalls[1].ctx.batchIds, ['B-MISS-1', 'B-MISS-2']);
    multiGap.unmount();

    // MINOR-2：齐套状态「查看批次」按精确 batchIds 与单批 entity_ref 定位，不再附带 focus: 'unready'。
    {
      const unreadyState = hooks();
      const unreadyProps = { initialContext: {}, renderRunPanel: noRunPanel, onNavigate: (view, ctx) => navCalls.push({ view, ctx }) };
      route = request => {
        if (request.path.endsWith('/preferences')) return preferences(input);
        const res = checked(request.body);
        res.data.counts.unready_batches = 1;
        res.data.unready_batches = [{ batch_ref: batch, batch_id: 'B-UNREADY' }];
        return res;
      };
      unreadyState.render(PreflightWorkspace, unreadyProps); unreadyState.flush(); await turns();
      const rendered = unreadyState.render(PreflightWorkspace, unreadyProps);
      const unreadyCard = nodes(rendered).find(node => node.props && node.props.className === 'pf-check' && text(node).includes('齐套状态'));
      const unreadyButton = nodes(unreadyCard).find(node => node.type === PreflightControls.Button);
      assert.strictEqual(unreadyButton.props.disabled, false);
      unreadyButton.props.onClick();
      assert.strictEqual(navCalls.at(-1).view, 'batches');
      assert.strictEqual(navCalls.at(-1).ctx.focus, undefined, '查看未齐套批次不叠加 focus: unready');
      assert.strictEqual(navCalls.at(-1).ctx.entity_ref, batch, '单批未齐套直达该批次详情定位');
      h.equal(navCalls.at(-1).ctx.batchIds, ['B-UNREADY']);
      h.equal(navCalls.at(-1).ctx.return_to, { view: 'run' });
      unreadyState.unmount();
    }
  }

  const pickerState = hooks(), pickerCalls = [], selections = [], completedRef = h.reference(40);
  // 后端按物料记录算不出有效齐套时 display_ready_status 是 null（字段原值仍是 yes）。
  // 这一行是后端按 active_for_start_date 列入的未结案已完工批次（开始日期当天才完工、仍在当前正式计划里）。
  const completedRow = { ref: completedRef, business_code: 'DONE-001', label: '当天完工批次', status: 'completed',
    fields: { due_date: '2026-10-10', priority: 'normal', ready_status: 'yes' }, display_ready_status: null, relationships: { part_no: 'P1', operation_count: 1 } };
  const pickerProps = { selected: [], onChange: refs => selections.push(refs), disabled: false, startDate: input.start_date, knownCodes: new Map(), onRememberCodes() {} };
  // 后端 _filter_by_readiness 按有效齐套过滤：display_ready_status 为 null 的行不算齐套，“仅齐套”范围里没有它。
  route = request => {
    const readyOnly = request.body.ready_status === 'yes';
    if (request.path === batchPath + 'query') { pickerCalls.push({ kind: 'list', scope: request.body }); return envelope({ entities: readyOnly ? [] : [completedRow], page: { number: 1, size: request.body.size, total: readyOnly ? 0 : 1, pages: 1 } }); }
    assert.equal(request.path, batchPath + 'selection'); pickerCalls.push({ kind: 'selection', scope: request.body });
    return envelope(readyOnly ? { refs: [], count: 0 } : { refs: [completedRef], count: 1 });
  };
  pickerState.render(PreflightBatchPicker, pickerProps); pickerState.flush(); await turns();
  let pickerTree = pickerState.render(PreflightBatchPicker, pickerProps);
  assert(text(pickerTree).includes(APSBatchContract.label('status', 'completed')), 'Completed rows expose their actual status');
  assert(text(pickerTree).includes('已完成 · 待核对'), 'An effective readiness that cannot be computed reads 待核对, not 未填写');
  nodes(pickerTree).find(node => node.type === 'input' && node.props.type === 'checkbox').props.onChange();
  h.equal(selections.at(-1), [completedRef]);
  const shortcut = label => nodes(pickerTree).find(node => node.type === PreflightControls.Button && text(node) === label).props.onClick();
  for (const [label, expected] of [['全部可选', [completedRef]], ['仅齐套', []], ['全选当前筛选', [completedRef]]]) {
    await shortcut(label);
    pickerTree = pickerState.render(PreflightBatchPicker, pickerProps);
    h.equal(selections.at(-1), expected);
  }
  assert(pickerCalls.every(call => JSON.stringify(call.scope.column_filters.status) === JSON.stringify(['pending', 'processing'])
    && call.scope.active_for_start_date === input.start_date),
    'Visible and shortcut selections leave closed-out completed batches to the start-date rule instead of listing every completed batch');
  // 快捷范围与当前筛选相同（无搜索词、同一齐套筛选、同一开始日期）时直接用已读到的数据版本全选，不再多读一次列表；不同才先按快捷范围读列表。
  h.equal(pickerCalls.map(call => [call.kind, call.scope.ready_status]), [['list', undefined], ['selection', undefined], ['list', 'yes'], ['selection', 'yes'], ['selection', undefined]]);
  // 数据版本钉在读出它的列表范围上（含每页条数）：改过每页条数后复用，按当前筛选原样全选，不拿默认条数去配这次的数据版本。
  pickerCalls.length = 0;
  nodes(pickerTree).find(node => node.type === getMod('ResourceControls.jsx').Pager).props.onSize(50);
  pickerState.render(PreflightBatchPicker, pickerProps); pickerState.flush(); await turns();
  pickerTree = pickerState.render(PreflightBatchPicker, pickerProps);
  await shortcut('全部可选');
  h.equal(pickerCalls.map(call => [call.kind, call.scope.size]), [['list', 50], ['selection', 50]]);
  // 换排产开始日期就换了可选范围：回到第一页、不带旧数据版本重新读取；日期不完整时不带开始日期。
  for (const [startDate, expected] of [['2026-10-12', '2026-10-12'], ['', undefined]]) {
    pickerCalls.length = 0;
    const props = { ...pickerProps, startDate };
    pickerState.render(PreflightBatchPicker, props); pickerState.flush();
    pickerState.render(PreflightBatchPicker, props); pickerState.flush(); await turns();
    assert.equal(pickerCalls.length, 1);
    assert.strictEqual(pickerCalls[0].scope.active_for_start_date, expected);
    assert.equal(pickerCalls[0].scope.page, 1); assert(!('snapshot_ref' in pickerCalls[0].scope));
  }
  pickerState.unmount();

  // 批次列表读取走真实 useQuery，只替换列表应答：换范围时中止旧读取、丢弃晚到的应答；读取出错后重试期间不闪回旧列表；
  // 换范围同时撤下上一次选择动作的错误，列表读取错误一直留到下一次读取。
  const heldPicker = hooks(), heldLists = [];
  const heldPickerProps = { selected: [], onChange() {}, disabled: false, knownCodes: new Map(), onRememberCodes() {} };
  // 被中止的请求像浏览器 fetch 一样以 AbortError 结束。
  route = request => new Promise((resolve, reject) => {
    assert.equal(request.path, batchPath + 'query', 'selection is not reached');
    request.signal.addEventListener('abort', () => reject(new DOMException('The operation was aborted.', 'AbortError')), { once: true });
    heldLists.push({ scope: request.body, signal: request.signal, resolve, reject });
  });
  const heldPage = row => envelope({ entities: [row], page: { number: 1, size: 20, total: 1, pages: 1 } });
  const renderPicker = () => { const tree = heldPicker.render(PreflightBatchPicker, heldPickerProps); heldPicker.flush(); return tree; };
  const settlePicker = async () => { renderPicker(); await turns(); return renderPicker(); };
  const pickerButton = (tree, label) => nodes(tree).find(node => node.type === PreflightControls.Button && text(node) === label);
  const pickerErrors = tree => nodes(tree).filter(node => node.type === PreflightControls.ErrorBox && node.props.error).map(node => node.props.error.message);
  const otherRow = { ...completedRow, ref: h.reference(41), business_code: 'NEW-001' };
  let heldTree = await settlePicker(); assert.equal(heldLists.length, 1);
  pickerButton(heldTree, '刷新范围').props.onClick(); heldTree = renderPicker();
  assert.equal(heldLists[0].signal.aborted, true, '换范围中止上一轮批次读取');
  heldTree = await settlePicker(); heldLists[0].resolve(heldPage(completedRow)); heldTree = await settlePicker();
  assert(!text(heldTree).includes('DONE-001'), '晚到的上一轮列表不上屏');
  assert(nodes(heldTree).some(node => node.props.title === '正在读取批次'));
  heldLists[1].resolve(heldPage(otherRow)); heldTree = await settlePicker(); assert(text(heldTree).includes('NEW-001'));
  pickerButton(heldTree, '刷新范围').props.onClick(); heldTree = await settlePicker();
  heldLists[2].resolve(failed('批次读取失败，请刷新后重试。')); heldTree = await settlePicker();
  h.equal(pickerErrors(heldTree), ['批次读取失败，请刷新后重试。']); assert(!text(heldTree).includes('NEW-001'));
  pickerButton(heldTree, '刷新批次').props.onClick(); heldTree = await settlePicker();
  assert.equal(heldLists.length, 4); assert(!text(heldTree).includes('NEW-001'), '重试期间不闪回出错前的列表'); h.equal(pickerErrors(heldTree), []);
  heldLists[3].resolve(heldPage(otherRow)); heldTree = await settlePicker();
  const failedShortcut = pickerButton(heldTree, '仅齐套').props.onClick(); await turns();
  heldLists[4].resolve(failed('齐套批次读取失败。')); await failedShortcut; heldTree = renderPicker();
  h.equal(pickerErrors(heldTree), ['齐套批次读取失败。']); assert(text(heldTree).includes('NEW-001'), '选择动作失败不影响已读到的列表');
  pickerButton(heldTree, '刷新范围').props.onClick(); heldTree = await settlePicker();
  h.equal(pickerErrors(heldTree), [], '换范围撤下上一次选择动作的错误');
  heldPicker.unmount(); assert.equal(heldLists[5].signal.aborted, true);

  // 快捷全选在途时换排产开始日期：中止旧日期的全选请求、撤下“正在核对”，晚到的旧日期全选应答不改选择；新日期下照常全选。
  const racePicker = hooks(), raceRequests = [], raceSelections = [];
  const raceProps = { selected: [], onChange: refs => raceSelections.push(refs), disabled: false, startDate: '2026-10-11', knownCodes: new Map(), onRememberCodes() {} }, nextDayProps = { ...raceProps, startDate: '2026-10-12' };
  route = request => new Promise(resolve => raceRequests.push({ path: request.path, scope: request.body, signal: request.signal, resolve }));
  const renderRace = props => { const tree = racePicker.render(PreflightBatchPicker, props); racePicker.flush(); return tree; };
  const settleRace = async props => { renderRace(props); await turns(); return renderRace(props); };
  await settleRace(raceProps); raceRequests[0].resolve(heldPage(completedRow));
  const lateShortcut = pickerButton(await settleRace(raceProps), '全部可选').props.onClick(); await turns();
  assert.equal(raceRequests[1].path, batchPath + 'selection');
  assert(nodes(renderRace(raceProps)).some(node => node.props.title === '正在核对全部选择范围'));
  renderRace(nextDayProps); const raceTree = await settleRace(nextDayProps);
  assert.equal(raceRequests[1].signal.aborted, true, '换开始日期中止旧日期的快捷全选');
  assert(!nodes(raceTree).some(node => node.props.title === '正在核对全部选择范围') && nodes(raceTree).some(node => node.props.title === '正在读取批次'));
  assert.equal(raceRequests[2].path, batchPath + 'query'); assert.equal(raceRequests[2].scope.active_for_start_date, '2026-10-12');
  raceRequests[1].resolve(envelope({ refs: [completedRef], count: 1 })); await lateShortcut;
  assert.equal(raceSelections.length, 0, '晚到的旧日期全选应答不改选择');
  raceRequests[2].resolve(heldPage(otherRow));
  const nextShortcut = pickerButton(await settleRace(nextDayProps), '全部可选').props.onClick(); await turns();
  assert.equal(raceRequests[3].path, batchPath + 'selection'); assert.equal(raceRequests[3].scope.active_for_start_date, '2026-10-12');
  raceRequests[3].resolve(envelope({ refs: [otherRow.ref], count: 1 })); await nextShortcut;
  h.equal(raceSelections, [[otherRow.ref]]);
  // 快捷全选在途期间父组件进入保存偏好/禁用态（disabled=true）：立即中止在途全选并忽略晚到应答，不覆盖范围或清掉 prefKey。
  const disabledShortcut = pickerButton(await settleRace(nextDayProps), '全部可选').props.onClick(); await turns();
  assert.equal(raceRequests[4].path, batchPath + 'selection');
  renderRace({ ...nextDayProps, disabled: true });
  assert.equal(raceRequests[4].signal.aborted, true, '父级禁用时中止在途快捷全选');
  raceRequests[4].resolve(envelope({ refs: [completedRef], count: 1 })); await disabledShortcut;
  h.equal(raceSelections, [[otherRow.ref]], '晚到的已禁用全选应答不触发 onChange');
  racePicker.unmount();

  // MINOR-6：重查加载期间保留上一轮可见集合分类不闪烁；跨起日切换与折叠持久保存批次编号映射，支持隐藏已选逐条取消与 20,000 批分页窗口化。
  {
    const persistedCodes = new Map();
    const rememberPersisted = entries => { for (const [ref, code] of entries) persistedCodes.set(ref, code); };
    const keptRow = { ...otherRow, ref: h.reference(42), business_code: 'KEEP-002' };
    let selectedRefs = [completedRef, keptRow.ref];
    const hiddenRequests = [];
    route = request => new Promise(resolve => {
      assert.equal(request.path, batchPath + 'query');
      hiddenRequests.push({ scope: request.body, resolve });
    });
    const hiddenHost = hooks();
    const renderHidden = startDate => {
      const tree = hiddenHost.render(PreflightBatchPicker, {
        selected: selectedRefs, onChange: next => { selectedRefs = next; }, disabled: false,
        startDate, knownCodes: persistedCodes, onRememberCodes: rememberPersisted,
      });
      hiddenHost.flush();
      return tree;
    };
    const settleHidden = async startDate => { renderHidden(startDate); await turns(); return renderHidden(startDate); };
    // 1) 首次读取完成前不闪烁“含非当前页”；读取完成后记录 DONE-001 与 KEEP-002 的编号映射。
    let hTree = await settleHidden('2026-10-11');
    assert(!text(hTree).includes('含非当前页'), '首次列表加载完成前不误报非当前页已选');
    hiddenRequests[0].resolve(envelope({ entities: [completedRow, keptRow], page: { number: 1, size: 20, total: 2, pages: 1 } }));
    hTree = await settleHidden('2026-10-11');
    assert(!text(hTree).includes('含非当前页'));
    assert.equal(persistedCodes.get(completedRef), 'DONE-001');
    assert.equal(persistedCodes.get(keptRow.ref), 'KEEP-002');
    // 2) 推后起日重查在途期间保留上一轮可见集合分类，绝不瞬间把全部已选闪烁成非当前页。
    renderHidden('2026-10-12');
    hTree = await settleHidden('2026-10-12');
    assert(hiddenRequests.length === 2 && hiddenRequests[1].scope.active_for_start_date === '2026-10-12');
    assert(!text(hTree).includes('含非当前页'), '切起日重查在途保留上一轮可见分类不闪烁');
    // 3) 模拟折叠卸载再重新展开：persistedCodes 由工作区持久化存活，新起日列表不再包含 DONE-001 时仍展示其业务编号并允许逐条取消。
    hiddenHost.unmount();
    const reopenedHost = hooks();
    const renderReopened = () => {
      const tree = reopenedHost.render(PreflightBatchPicker, {
        selected: selectedRefs, onChange: next => { selectedRefs = next; }, disabled: false,
        startDate: '2026-10-12', knownCodes: persistedCodes, onRememberCodes: rememberPersisted,
      });
      reopenedHost.flush();
      return tree;
    };
    const settleReopened = async () => { renderReopened(); await turns(); return renderReopened(); };
    await settleReopened();
    hiddenRequests[2].resolve(envelope({ entities: [keptRow], page: { number: 1, size: 20, total: 1, pages: 1 } }));
    hTree = await settleReopened();
    assert(text(hTree).includes('含非当前页 1 批'), '推后起日后跨结案线消失的已选批次被标为非当前页');
    assert(!nodes(hTree).some(node => node.props['data-pf-hidden-list']), '默认折叠非当前页已选列表');
    pickerButton(hTree, '查看非当前页已选（1 批）').props.onClick();
    hTree = renderReopened();
    const cancelDoneBtn = nodes(hTree).find(node => node.type === PreflightControls.Button && node.props['aria-label'] === '取消选择 DONE-001');
    assert(cancelDoneBtn, '折叠重开后仍用工作区持久化映射展示隐藏已选业务编号并支持逐条取消');
    cancelDoneBtn.props.onClick();
    h.equal(selectedRefs, [keptRow.ref], '逐条取消隐藏已选仅移除该批次并保留当前页已选');
    hTree = renderReopened();
    assert(!text(hTree).includes('含非当前页'), '取消全部隐藏已选后隐藏管理区自动收起');
    // 4) 20,000 批分页窗口化：清空后已真实复位为折叠态（默认折叠 0 条），展开后单页只渲染 20 条，翻页逐条取消、删空末页同步回第 1 页与“清除非当前页已选”均正常工作。
    const hugeHidden = Array.from({ length: 20000 }, (_, i) => String(i + 1).padStart(48, '0'));
    selectedRefs = [keptRow.ref, ...hugeHidden];
    hTree = renderReopened();
    assert(text(hTree).includes('含非当前页 20000 批'));
    assert(!nodes(hTree).some(node => node.props['data-pf-hidden-list']), '清空隐藏已选复位后再次出现非当前页已选仍默认折叠');
    pickerButton(hTree, '查看非当前页已选（20000 批）').props.onClick();
    hTree = renderReopened();
    assert.equal(nodes(hTree).filter(node => node.props['aria-label'] && String(node.props['aria-label']).startsWith('取消选择 ')).length, 20,
      '20,000 个非当前页已选在展开态每页只渲染 20 条窗口化取消按钮');
    const hiddenPager = nodes(hTree).find(node => node.type === getMod('ResourceControls.jsx').Pager && node.props.label === '非当前页已选批次');
    assert(hiddenPager && hiddenPager.props.pages === 1000 && hiddenPager.props.total === 20000);
    hiddenPager.props.onPage(2);
    hTree = renderReopened();
    const page2Btns = nodes(hTree).filter(node => node.props['aria-label'] && String(node.props['aria-label']).startsWith('取消选择 '));
    assert.equal(page2Btns.length, 20);
    assert.equal(page2Btns[0].props.title, hugeHidden[20], '翻至第 2 页精确展示第 21 条隐藏已选批次');
    page2Btns[0].props.onClick();
    assert.equal(selectedRefs.length, 20000, '第 2 页逐条取消成功移除单条');
    assert(!selectedRefs.includes(hugeHidden[20]));
    // 删空第 2 页末条后 hiddenPage 真实同步回第 1 页；再次扩充到 21 条时留在第 1 页而非跳回第 2 页。
    selectedRefs = [keptRow.ref, ...hugeHidden.slice(0, 21)];
    hTree = renderReopened();
    const lastPage2Btn = nodes(hTree).find(node => node.props['aria-label'] && String(node.props['aria-label']).startsWith('取消选择 '));
    assert.equal(lastPage2Btn.props.title, hugeHidden[20], '缩至 21 条时停在第 2 页末条');
    lastPage2Btn.props.onClick();
    hTree = renderReopened();
    selectedRefs = [keptRow.ref, ...hugeHidden.slice(0, 22)];
    hTree = renderReopened();
    const syncedPager = nodes(hTree).find(node => node.type === getMod('ResourceControls.jsx').Pager && node.props.label === '非当前页已选批次');
    assert.equal(syncedPager.props.page, 1, '取消第 2 页末条同步复位页码后，新批次隐藏不再跳回第 2 页');
    pickerButton(hTree, '清除非当前页已选').props.onClick();
    h.equal(selectedRefs, [keptRow.ref], '清除非当前页已选一次性移除全部隐藏已选并保留当前页已选');
    reopenedHost.unmount();

    // 5) 首次列表读取失败且无可见列表时：不误标「含非当前页」且不提供「清除非当前页已选」批量误清入口，同时仍保留「查看已选批次」供逐条取消。
    const errorHost = hooks();
    let errorSelected = [completedRef, keptRow.ref];
    const renderErrorPicker = () => {
      const tree = errorHost.render(PreflightBatchPicker, {
        selected: errorSelected, onChange: next => { errorSelected = next; }, disabled: false,
        startDate: '2026-10-12', knownCodes: persistedCodes, onRememberCodes: rememberPersisted,
      });
      errorHost.flush();
      return tree;
    };
    renderErrorPicker(); await turns();
    hiddenRequests.at(-1).resolve(failed('批次列表暂时不可用。'));
    await turns();
    let errTree = renderErrorPicker();
    assert(!text(errTree).includes('含非当前页'), 'BM-6: 列表读取失败且无可见列表时不得误标含非当前页');
    assert.equal(pickerButton(errTree, '清除非当前页已选'), undefined, 'BM-6: 无可见列表时不提供清除非当前页已选批量误清入口');
    pickerButton(errTree, '查看已选批次（2 批）').props.onClick();
    errTree = renderErrorPicker();
    const cancelFailedDone = nodes(errTree).find(node => node.type === PreflightControls.Button && node.props['aria-label'] === '取消选择 DONE-001');
    assert(cancelFailedDone && !cancelFailedDone.props.disabled, '读取失败后逐条取消按钮可用');
    cancelFailedDone.props.onClick();
    h.equal(errorSelected, [keptRow.ref], '读取失败状态下可逐条取消指定已选批次');
    errorHost.unmount();
  }

  // The automatic run preview may open confirmation, and accept navigates directly to the run view.
  w.document.hidden = false;
  const runRef = h.reference(3), admitted = { run_ref: runRef, job_ref: runRef, state: 'queued',
    candidates: [], result_persisted: false, accepted_at: '2026-10-11T08:00:00',
    started_at: null, finished_at: null, receipt_ref: null, error: null, scope_summary: jobScope };
  // Every preflight and run preview carries run_options with the effective time budget (core/services/workbench/run/preflight.py).
  let checkNumber = 0;
  function budgetChecked(value, seconds) {
    const result = checked(value, seconds);
    result.data.input_ref = String(++checkNumber).padStart(32, '0');
    return result;
  }
  const previewFor = result => envelope({ input_ref: result.data.input_ref, normalized_input: result.data.normalized_input,
    run_options: result.data.run_options, calendar_check: 'not_evaluated', warnings: [],
    write_context: { write_token: result.data.input_ref.replace(/^0/, 'p'), expires_at: '2026-10-11T09:00:00', capabilities: { 'scheduling.run': true }, blocked_reasons: [] } });
  const runnable = budgetChecked(input), runnablePreview = previewFor(runnable);
  route = request => request.path.endsWith('/runs/preview') ? runnablePreview :
    { ok: true, result: 'accepted', run_ref: runRef, receipt_ref: 'a'.repeat(32), replayed: false };
  const panelNavigations = [];
  const panel = hooks(), props = { preflight: runnable.data, onNavigate: (...args) => panelNavigations.push(args) };
  requests.length = 0;
  panel.render(RunJobPanel, props); panel.flush(); await turns();
  tree = panel.render(RunJobPanel, props);
  const confirmation = nodes(tree).find(node => node.type === RunJobControls.Confirmation);
  assert(confirmation, 'A valid preflight automatically opens the existing confirmation');
  assert.deepStrictEqual(requests.map(row => row.path), ['/api/workbench/v1/scheduling/runs/preview']);
  assert.equal(confirmation.props.batches.length, input.batch_refs.length);
  assert(confirmation.props.batches.every(row=>row.batch_id==='B1'),'Confirmation receives this preflight business batch names');
  await confirmation.props.onConfirm();
  assert.deepStrictEqual(requests.map(row => row.path), ['/api/workbench/v1/scheduling/runs/preview', '/api/workbench/v1/scheduling/runs']);
  assert.strictEqual(requests[1].body.input_ref, runnable.data.input_ref); assert.strictEqual(requests[1].body.write_token, runnablePreview.data.write_context.write_token);
  assert(/^run-[0-9a-f]{48}$/.test(requests[1].body.request_key));
  h.equal(panelNavigations, [['run', { run_ref: runRef }]]);
  panel.unmount();

  // 计算程序没接上时，按钮理由和原因列表都照后端阻断原因的原话显示（core/services/workbench/run/jobs.py 的 _reasons）；同 inputRef 重新核对失败保留原原因与重核按钮。
  const runRoute = route, workerReason = { code: 'run_worker_not_connected', message: '排产功能尚未开通，这次排产不能开始。请联系维护人员。' };
  const workerPreview = h.clone(runnablePreview);
  workerPreview.data.write_context = { write_token: null, expires_at: null, capabilities: { 'scheduling.run': false }, blocked_reasons: [workerReason] };
  route = request => { assert(request.path.endsWith('/runs/preview')); return workerPreview; };
  const workerless = hooks();
  workerless.render(RunJobPanel, props); workerless.flush(); await turns();
  let workerlessTree = workerless.render(RunJobPanel, props);
  assert.equal(nodes(workerlessTree).find(node => node.props.className === 'rj-muted rj-action-reason').props.children, workerReason.message);
  const workerReasons = nodes(workerlessTree).find(node => node.type === RunJobControls.Reasons);
  assert.equal(text(workerReasons.type(workerReasons.props)), workerReason.message);
  const recheckBtn = nodes(workerlessTree).find(node => node.type === RunJobControls.Button && text(node) === '重新核对排产条件');
  assert(recheckBtn, 'An unavailable worker keeps the recheck action');
  route = request => { assert(request.path.endsWith('/runs/preview')); return failed('重核暂时失败。'); };
  await recheckBtn.props.onClick(); await turns();
  workerlessTree = workerless.render(RunJobPanel, props);
  assert(nodes(workerlessTree).filter(node => node.props && node.props.role === 'alert').map(text).some(line => line.includes('重核暂时失败。')), 'Failed recheck shows the new error');
  assert.equal(nodes(workerlessTree).find(node => node.props.className === 'rj-muted rj-action-reason').props.children, workerReason.message, 'Same-inputRef failed recheck preserves the unavailable reason');
  assert(nodes(workerlessTree).some(node => node.type === RunJobControls.Button && text(node) === '重新核对排产条件'), 'Same-inputRef failed recheck keeps the recheck button');
  workerless.unmount(); route = runRoute;

  // 核对失败的错误对象原样交给显示层：后端拒绝显示这次失败自己的说明，后端的结果编号留在折叠区。
  {
    const panelFetch = w.fetch;
    const rejection = (status, code, message) => async () => ({ ok: false, status, headers: { get: () => 'application/json' },
      json: async () => ({ ok: false, committed: false, error: { code, message, fields: [], retryable: false, request_ref: 'e'.repeat(32) } }) });
    const stale = '排产检查之后批次范围或现场记录有变化，这次排产没有开始。请重新点「开始排产检查」。';
    const unread = '排产记录没有读出来。请刷新重试；仍不行请联系维护人员，并告知下方编号。';
    for (const [fetch, expected, requestRef] of [[rejection(409, 'snapshot_stale', stale), stale, 'e'.repeat(32)],
      [rejection(500, 'storage_failure', unread), unread, 'e'.repeat(32)]]) {
      w.fetch = fetch;
      const failed = hooks();
      failed.render(RunJobPanel, props); failed.flush(); await turns();
      const failedTree = failed.render(RunJobPanel, props);
      h.equal(nodes(failedTree).filter(node => node.props && node.props.role === 'alert').map(text), [expected]);
      assert(!nodes(failedTree).some(node => node.type === RunJobControls.Confirmation), 'A failed check keeps the confirmation closed');
      if (requestRef) assert(nodes(failedTree).some(node => node.type === WorkbenchReference && node.props.entries['结果编号'] === requestRef), 'The backend reference stays with its error');
      failed.unmount();
    }
    w.fetch = panelFetch;
  }

  const abortError = () => Object.assign(new Error('The operation was aborted.'), { name: 'AbortError' });
  const deferred = () => {
    const pending = new Set();
    return {
      wait(signal) {
        if (signal && signal.aborted) return Promise.reject(abortError());
        return new Promise((resolve, reject) => {
          const onAbort = () => { pending.delete(entry); reject(abortError()); };
          const entry = { resolve(value) { if (signal) signal.removeEventListener('abort', onAbort); resolve(value); } };
          pending.add(entry);
          if (signal) signal.addEventListener('abort', onAbort, { once: true });
        });
      },
      resolve(value) {
        for (const entry of Array.from(pending)) { pending.delete(entry); entry.resolve(value); }
      },
    };
  };
  const modern = budgetChecked(input);
  modern.data.normalized_input = sortedKeys(modern.data.normalized_input);
  h.equal(C.initialState({ ...input, time_budget_seconds: 1000000 }).value.time_budget_seconds, 1000000);
  h.equal(C.admitDraft({ ...input, time_budget_seconds: 1000000 }).input.time_budget_seconds, 1000000);
  for (const invalid of [true, 0, -1, 1.5, '10']) {
    assert.throws(() => C.initialState({ ...input, time_budget_seconds: invalid }), /请核对/);
    assert.match(C.admitDraft({ ...input, time_budget_seconds: invalid }).error.message, /请核对/);
  }
  const configBlocked = h.clone(modern); configBlocked.data.run_options = null;
  configBlocked.data.blockers = [{ code: 'config_error', message: '配置读取失败。' }];
  const blockedPreview = previewFor(configBlocked);
  blockedPreview.data.write_context = { write_token: null, expires_at: null, capabilities: { 'scheduling.run': false }, blocked_reasons: configBlocked.data.blockers };
  // The run preview is read through the real RunJobAPI and transport; only the network answer differs.
  const routedFetch = w.fetch, answer = (value, status) => { w.fetch = async () => ({ ok: status < 400, status, headers: { get: () => 'application/json' }, json: async () => value }); };
  answer(blockedPreview, 200); await RunJobAPI.preview(configBlocked.data.input_ref);
  for (const [code, status] of [['input_already_used', 409], ['batch_locked', 409], ['invalid_input', 400], ['entity_not_found', 404],
    ['constraint_conflict', 422], ['request_lifecycle_stopping', 503], ['permission_denied', 403], ['storage_failure', 500]]) {
    answer({ ok: false, committed: false, error: { code, message: '这份排产检查没有受理。', fields: [], retryable: false, request_ref: 'a'.repeat(32) } }, status);
    await assert.rejects(() => RunJobAPI.accept(modern.data.input_ref, writeToken, 'run-' + 'a'.repeat(48)), error => error.code === code && error.status === status,
      code + ' with HTTP ' + status + ' maps to unified failure');
  }
  w.fetch = async url => new URL(url, w.location.href).pathname.endsWith('/runs/preview') ? response(runnablePreview, 200) :
    ({ ok: false, status: 500, headers: { get: () => 'application/json' }, json: async () => ({ ok: false, committed: false,
      error: { code: 'storage_failure', message: '批次编号和原记录对不上，检查没有继续。', fields: [], retryable: false, request_ref: 'a'.repeat(32) } }) });
  const rejectedPanel = hooks();
  rejectedPanel.render(RunJobPanel, props); rejectedPanel.flush(); await turns();
  await nodes(rejectedPanel.render(RunJobPanel, props)).find(node => node.type === RunJobControls.Confirmation).props.onConfirm();
  const rejectedTree = rejectedPanel.render(RunJobPanel, props);
  const rejectedAlerts = nodes(rejectedTree).filter(node => node.props && node.props.role === 'alert').map(text);
  assert(rejectedAlerts.some(line => line.includes('这次提交结果尚未确认，请勿刷新页面')), 'A 500 storage_failure on a request_key command shows idempotent replay guidance instead of generic refresh copy');
  rejectedPanel.unmount();
  w.fetch = routedFetch;
  assert.equal(RunPresentation.stage({ ...admitted, state: 'running', scope_summary: { ...jobScope, run_options: options(17) } }), '正在共同优化方案');

  // The actual SchedulingWorkspace callback connects the persistent parent and panel hook frames.
  async function confirmationFlow({ preflightWait, previewWait } = {}) {
    requests.length = 0;
    const checks = new Map(), rootFrame = hooks(), parentFrame = hooks(), childFrame = hooks(), flowNavigations = [];
    let parentTree, childTree;
    route = request => {
      if (request.path.endsWith('/preferences')) return preferences(input);
      if (request.path.endsWith('/preflight')) {
        const result = budgetChecked(request.body); checks.set(result.data.input_ref, result);
        if (preflightWait && request.body.time_budget_seconds === preflightWait.seconds) { preflightWait.result = result; return preflightWait.wait(request.signal); }
        return result;
      }
      if (request.path.endsWith('/runs/preview')) {
        const result = checks.get(request.body.input_ref), value = previewFor(result);
        if (previewWait && result.data.run_options.time_budget_seconds === previewWait.seconds) { previewWait.result = value; return previewWait.wait(request.signal); }
        return value;
      }
      assert.equal(request.path, '/api/workbench/v1/scheduling/runs');
      return { ok: true, result: 'accepted', run_ref: runRef, receipt_ref: 'a'.repeat(32), replayed: false };
    };
    const pageContext = {};
    function render() {
      const rootTree = rootFrame.render(RunWorkspace, { onNavigate: (...args) => flowNavigations.push(args), initialContext: pageContext }); rootFrame.flush();
      const parent = nodes(rootTree).find(node => node.type === PreflightWorkspace);
      parentTree = parentFrame.render(PreflightWorkspace, parent.props); parentFrame.flush();
      const child = nodes(parentTree).find(node => node.type === RunJobPanel);
      childTree = childFrame.render(RunJobPanel, child.props); childFrame.flush();
    }
    async function settle() { for (let i = 0; i < 3; i++) { render(); await turns(); } render(); }
    await settle();
    return { settle, render, navigations: flowNavigations, confirmation: () => nodes(childTree).find(node => node.type === RunJobControls.Confirmation),
      parent: () => parentTree, child: () => childTree, stop() { childFrame.unmount(); parentFrame.unmount(); rootFrame.unmount(); } };
  }
  const firstBudget = { seconds: 30, ...deferred() }, flow = await confirmationFlow({ preflightWait: firstBudget });
  let dialog = flow.confirmation();
  assert(dialog); assert.equal(dialog.props.timeBudget, 17, 'The saved effective budget supplies the custom initial value');
  assert.deepEqual(requests.map(row => row.path), ['/api/workbench/v1/scheduling/preferences', '/api/workbench/v1/scheduling/preflight', '/api/workbench/v1/scheduling/runs/preview']);
  const staleConfirm = dialog.props.onConfirm;
  const obsoleteBudget = dialog.props.onBudgetChange(30); await flow.settle();
  dialog = flow.confirmation();
  assert(dialog && dialog.props.preview && dialog.props.preview.run_options.time_budget_seconds === 17 && dialog.props.busy, 'In-flight budget recheck preserves the published 17s preview while busy blocks submission');
  await staleConfirm(); assert(!requests.some(row => row.path.endsWith('/runs')), 'A saved old confirm callback cannot submit its retired credential');
  const budgetRead = requests.at(-1); assert.equal(budgetRead.body.time_budget_seconds, 30);
  await dialog.props.onBudgetChange(10); await flow.settle();
  dialog = flow.confirmation();
  assert(dialog && dialog.props.preview); assert.equal(dialog.props.preview.run_options.time_budget_seconds, 10);
  assert(budgetRead.signal.aborted, 'The newer budget cancels the parent request belonging to the old choice');
  const newest = dialog.props.preview;
  firstBudget.resolve(firstBudget.result); await obsoleteBudget; await flow.settle();
  assert.equal(flow.confirmation().props.preview.input_ref, newest.input_ref, 'A late preflight cannot replace the current confirmation');
  assert.equal(requests.filter(row => row.path.endsWith('/runs/preview')).length, 2, 'Only the initial and latest valid check obtain a preview');
  assert.equal(requests.filter(row => row.path.endsWith('/preferences')).length, 1, 'Budget changes neither save nor reread preferences');
  h.equal(requests.filter(row => row.path.endsWith('/preflight')).at(-1).body, { ...input, time_budget_seconds: 10 });
  await flow.confirmation().props.onConfirm();
  const latestAccept = requests.at(-1);
  assert.equal(latestAccept.path, '/api/workbench/v1/scheduling/runs');
  assert.equal(latestAccept.body.input_ref, newest.input_ref); assert.equal(latestAccept.body.write_token, newest.write_context.write_token);
  assert(/^run-[0-9a-f]{48}$/.test(latestAccept.body.request_key));
  h.equal(flow.navigations, [['run', { run_ref: runRef }]]);
  flow.stop();

  const closingBudget = { seconds: 30, ...deferred() }, closing = await confirmationFlow({ preflightWait: closingBudget });
  const closedRead = closing.confirmation().props.onBudgetChange(30); await closing.settle();
  closing.confirmation().props.onClose(); await closing.settle();
  assert(!closing.confirmation()); assert(requests.at(-1).signal.aborted);
  assert(!text(closing.parent()).includes('正在读取批次'), 'Closing immediately releases the parent reading state');
  closingBudget.resolve(closingBudget.result); await closedRead; await closing.settle();
  assert(!closing.confirmation()); assert.equal(requests.filter(row => row.path.endsWith('/runs/preview')).length, 1);
  closing.stop();

  const latePreview = { seconds: 30, ...deferred() }, closedPreview = await confirmationFlow({ previewWait: latePreview });
  const previewRead = closedPreview.confirmation().props.onBudgetChange(30); await closedPreview.settle();
  assert(closedPreview.confirmation().props.preview.run_options.time_budget_seconds === 17 && closedPreview.confirmation().props.busy);
  closedPreview.confirmation().props.onClose(); await closedPreview.settle();
  latePreview.resolve(latePreview.result); await previewRead; await closedPreview.settle();
  assert(!closedPreview.confirmation(), 'A finished parent check and late preview cannot reopen the closed session');
  closedPreview.stop();

  const unmountBudget = { seconds: 30, ...deferred() }, unmounted = await confirmationFlow({ preflightWait: unmountBudget });
  const unmountedRead = unmounted.confirmation().props.onBudgetChange(30); await unmounted.settle(); unmounted.stop();
  unmountBudget.resolve(unmountBudget.result); await unmountedRead; await turns();
  assert.equal(requests.filter(row => row.path.endsWith('/runs/preview')).length, 1, 'Unmount prevents continuation from starting a preview');

  // Custom input commits only on blur/Enter, and the real modal permits closing during reads.
  // 确认窗的批次名与生产调用方（RunJobPanel）同一来源：这份检查结果的纳入与排除批次。
  const controlFrame = hooks(), controlProps = { preflight: modern.data, preview: previewFor(modern).data, batches: modern.data.included_batches.concat(modern.data.excluded_batches), timeBudget: 17,
    effective: modern.data.effective_config, busy: true, submitting: false, unconfirmed: false, onBudgetChange() {}, onEditingBudget() {}, onConfirm() {}, onReplay() {}, onClose() {}, onRetry() {} };
  let controlTree = controlFrame.render(RunJobControls.Confirmation, controlProps); controlFrame.flush();
  assert.equal(controlTree.props.locked, false);
  const footer = nodes(controlTree.props.footer);
  assert.equal(footer.find(node => text(node) === '取消').props.disabled, false);
  const budgetNode = nodes(controlTree).find(node => typeof node.type === 'function' && node.type.name === 'Budget');
  const budgetFrame = hooks(), customCalls = [], budgetProps = { ...budgetNode.props, onChange: value => customCalls.push(value) };
  let budgetTree = budgetFrame.render(budgetNode.type, budgetProps); budgetFrame.flush();
  assert.equal(nodes(budgetTree).find(node => node.type === 'select').props.value, 'custom');
  for (const value of ['2', '27']) {
    nodes(budgetTree).find(node => node.type === 'input').props.onChange({ target: { value } });
    budgetTree = budgetFrame.render(budgetNode.type, budgetProps); budgetFrame.flush();
  }
  assert.deepEqual(customCalls, []);
  nodes(budgetTree).find(node => node.type === 'input').props.onBlur(); assert.deepEqual(customCalls, [27]);
  nodes(budgetTree).find(node => node.type === 'input').props.onChange({ target: { value: '0' } });
  budgetTree = budgetFrame.render(budgetNode.type, budgetProps);
  nodes(budgetTree).find(node => node.type === 'input').props.onBlur(); assert.deepEqual(customCalls, [27]);
  budgetTree = budgetFrame.render(budgetNode.type, budgetProps); assert(text(budgetTree).includes('至少 1 秒的整数'));
  nodes(budgetTree).find(node => node.type === 'input').props.onChange({ target: { value: '1000000' } });
  budgetTree = budgetFrame.render(budgetNode.type, budgetProps);
  nodes(budgetTree).find(node => node.type === 'input').props.onKeyDown({ key: 'Enter', preventDefault() {} });
  assert.deepEqual(customCalls, [27, 1000000]); budgetFrame.unmount(); controlFrame.unmount();

  // 排产预算串行核对竞态：30s 核对在途时切到自定义并输入 27s，立即中止旧 30s 回调，绝不改回 30s 或清掉编辑态；回车后按 27s 正常完成核对。
  {
    const slow30 = { seconds: 30, ...deferred() }, raceFlow = await confirmationFlow({ preflightWait: slow30 });
    const modalFrame = hooks(), budgetFrame = hooks();
    const renderConfirmation = () => {
      const conf = raceFlow.confirmation();
      const confTree = modalFrame.render(RunJobControls.Confirmation, conf.props); modalFrame.flush();
      const budgetEl = nodes(confTree).find(node => typeof node.type === 'function' && node.type.name === 'Budget');
      const budgetTree = budgetFrame.render(budgetEl.type, budgetEl.props); budgetFrame.flush();
      return { conf, confTree, budgetTree };
    };
    let view = renderConfirmation();
    assert.equal(nodes(view.budgetTree).find(node => node.type === 'select').props.value, 'custom');
    const pending30 = nodes(view.budgetTree).find(node => node.type === 'select').props.onChange({ target: { value: '30' } });
    await raceFlow.settle(); view = renderConfirmation();
    const req30 = requests.filter(row => row.path.endsWith('/preflight')).at(-1);
    assert.equal(req30.body.time_budget_seconds, 30);
    // 30s 在途时切换到自定义并输入 27
    nodes(view.budgetTree).find(node => node.type === 'select').props.onChange({ target: { value: 'custom' } });
    await raceFlow.settle(); view = renderConfirmation();
    assert.equal(req30.signal.aborted, true, 'Switching to custom aborts in-flight 30s recheck');
    nodes(view.budgetTree).find(node => node.type === 'input').props.onChange({ target: { value: '27' } });
    await raceFlow.settle(); view = renderConfirmation();
    // 迟到的 30s 响应此刻 settle，绝不覆写 custom 模式、27 输入框或编辑锁定态
    slow30.resolve(slow30.result); await pending30; await raceFlow.settle(); view = renderConfirmation();
    assert.equal(nodes(view.budgetTree).find(node => node.type === 'select').props.value, 'custom', 'Late 30s response must not revert mode to 30');
    assert.equal(nodes(view.budgetTree).find(node => node.type === 'input').props.value, '27', 'Late 30s response must keep custom draft 27');
    assert.equal(nodes(view.confTree.props.footer).find(node => text(node) === '确认开始排产').props.disabled, true, 'editingBudget stays true until user commits 27');
    // 回车提交 27s，正常核对并拿到 27s 预览
    await nodes(view.budgetTree).find(node => node.type === 'input').props.onKeyDown({ key: 'Enter', preventDefault() {} });
    await raceFlow.settle(); view = renderConfirmation();
    assert.equal(view.conf.props.preview.run_options.time_budget_seconds, 27);
    assert.equal(nodes(view.confTree.props.footer).find(node => text(node) === '确认开始排产').props.disabled, false);
    budgetFrame.unmount(); modalFrame.unmount(); raceFlow.stop();
  }

  // 预算第 2 步 /runs/preview 500 保留原 17s 有效预览可直提；10s -> 30s（在途）-> 选回 10s 立即取消在途重检并保留 10s 预览可直提。
  {
    const failPreviewFlow = await confirmationFlow({});
    const orig17 = failPreviewFlow.confirmation().props.preview;
    assert.equal(orig17.run_options.time_budget_seconds, 17);
    const prevRoute = route;
    route = request => {
      if (request.path.endsWith('/runs/preview')) return failed('预览生成失败');
      return prevRoute(request);
    };
    const res30Fail = await failPreviewFlow.confirmation().props.onBudgetChange(30);
    await failPreviewFlow.settle();
    assert.equal(res30Fail, false, 'Failed step-2 /runs/preview returns false');
    assert.equal(failPreviewFlow.confirmation().props.busy, false, 'Failed recheck releases busy');
    assert.equal(failPreviewFlow.confirmation().props.preview.input_ref, orig17.input_ref, 'Failed 30s preview preserves published 17s preview');
    route = prevRoute;
    await failPreviewFlow.confirmation().props.onConfirm();
    assert.equal(requests.at(-1).path, '/api/workbench/v1/scheduling/runs');
    assert.equal(requests.at(-1).body.input_ref, orig17.input_ref, 'Preserved 17s preview remains immediately submittable');
    failPreviewFlow.stop();

    const slow30Revert = { seconds: 30, ...deferred() }, revertFlow = await confirmationFlow({ preflightWait: slow30Revert });
    await revertFlow.confirmation().props.onBudgetChange(10);
    await revertFlow.settle();
    const preview10 = revertFlow.confirmation().props.preview;
    assert.equal(preview10.run_options.time_budget_seconds, 10);
    const modalFrame = hooks(), budgetFrame = hooks();
    const renderView = () => {
      const conf = revertFlow.confirmation();
      const confTree = modalFrame.render(RunJobControls.Confirmation, conf.props); modalFrame.flush();
      const budgetEl = nodes(confTree).find(node => typeof node.type === 'function' && node.type.name === 'Budget');
      const budgetTree = budgetFrame.render(budgetEl.type, budgetEl.props); budgetFrame.flush();
      return { conf, confTree, budgetTree };
    };
    let v = renderView();
    const pending30 = nodes(v.budgetTree).find(node => node.type === 'select').props.onChange({ target: { value: '30' } });
    await revertFlow.settle(); v = renderView();
    const req30 = requests.filter(row => row.path.endsWith('/preflight')).at(-1);
    assert.equal(req30.body.time_budget_seconds, 30);
    assert.equal(v.conf.props.busy, true);
    const preflightCountBeforeRevert = requests.filter(row => row.path.endsWith('/preflight')).length;
    nodes(v.budgetTree).find(node => node.type === 'select').props.onChange({ target: { value: '10' } });
    await revertFlow.settle(); v = renderView();
    assert.equal(req30.signal.aborted, true, 'Reverting dropdown to published 10s aborts in-flight 30s request');
    assert.equal(v.conf.props.busy, false, 'Reverting to published 10s immediately releases busy');
    assert.equal(requests.filter(row => row.path.endsWith('/preflight')).length, preflightCountBeforeRevert, 'Reverting to already-published 10s fires zero extra preflight');
    slow30Revert.resolve(slow30Revert.result); await pending30; await revertFlow.settle(); v = renderView();
    assert.equal(v.conf.props.preview.input_ref, preview10.input_ref, 'Late 30s cannot overwrite 10s');
    await v.conf.props.onConfirm();
    assert.equal(requests.at(-1).path, '/api/workbench/v1/scheduling/runs');
    assert.equal(requests.at(-1).body.input_ref, preview10.input_ref, '10s preview stays immediately submittable after 10->30->10 revert');
    budgetFrame.unmount(); modalFrame.unmount(); revertFlow.stop();
  }

  // PreflightWorkspace 未决偏好保存时提供「放弃上次未确认保存并修改参数」按钮，经 confirmLeave 后解锁输入控件。
  {
    const WorkbenchGuards = getMod('WorkbenchGuards.js');
    const origConfirmLeave = WorkbenchGuards.confirmLeave;
    let confirmCalls = 0;
    WorkbenchGuards.confirmLeave = async () => { confirmCalls++; return true; };
    const pfState = hooks(), pfProps = { initialContext: {}, renderRunPanel: noRunPanel };
    route = request => request.path.endsWith('/preferences')
      ? (request.method === 'GET' ? preferences(input) : failed('保存超时'))
      : checked(request.body);
    pfState.render(PreflightWorkspace, pfProps); pfState.flush(); await turns();
    let pfTree = pfState.render(PreflightWorkspace, pfProps);
    nodes(pfTree).find(node => node.type === 'input' && node.props['aria-label'] === '计划结束日期').props.onChange({ target: { value: '2026-10-19' } });
    pfTree = pfState.render(PreflightWorkspace, pfProps);
    await nodes(pfTree).find(node => node.type === PreflightControls.Button && ['重新检查', '开始排产检查'].includes(text(node))).props.onClick();
    await turns();
    pfTree = pfState.render(PreflightWorkspace, pfProps);
    assert.equal(nodes(pfTree).find(node => node.type === 'input' && node.props['aria-label'] === '计划结束日期').props.disabled, true, 'Unconfirmed preference save locks inputs');
    const abandonBtn = nodes(pfTree).find(node => node.type === PreflightControls.Button && text(node) === '放弃上次未确认保存并修改参数');
    assert(abandonBtn, 'PreflightWorkspace renders explicit abandon button when prefKey.unconfirmed');
    await abandonBtn.props.onClick();
    await turns();
    pfTree = pfState.render(PreflightWorkspace, pfProps);
    assert.equal(confirmCalls, 1, 'Abandoning unconfirmed preference save requires confirmLeave');
    assert.equal(nodes(pfTree).find(node => node.type === 'input' && node.props['aria-label'] === '计划结束日期').props.disabled, false, 'Abandon unlocks parameter editing');
    assert(!nodes(pfTree).find(node => node.type === PreflightControls.Button && text(node) === '放弃上次未确认保存并修改参数'), 'Abandon button hides once cleared');
    WorkbenchGuards.confirmLeave = origConfirmLeave;
    pfState.unmount();
  }

  // 排产记录页轮询读取是只读查询：失败原样交给显示层，显示后端或传输层的说明。
  {
    w.setTimeout = () => 0; w.clearTimeout = () => {}; w.document.hidden = false;
    w.document.addEventListener = () => {}; w.document.removeEventListener = () => {};
    const readFailure = (status, code, message) => async () => ({ ok: false, status, headers: { get: () => 'application/json' },
      json: async () => ({ ok: false, committed: false, error: { code, message, fields: [], retryable: false, request_ref: 'f'.repeat(32) } }) });
    const unread = '排产记录没有读出来。请刷新重试；仍不行请联系维护人员，并告知下方编号。', missing = '找不到这次排产，页面没有打开。请到「排产记录」重新选择。';
    assert.equal('modes' in APSWorkbenchTransport, false, 'R3-OD14a: transport does not expose test-only modes');
    w.fetch = async () => { throw new TypeError('Failed to fetch'); };
    const networkExpected = await APSWorkbenchTransport.read('/api/workbench/v1/scheduling/runs/' + h.reference(7), {}).catch(e => e.message);
    for (const [fetch, expected] of [[readFailure(500, 'storage_failure', unread), unread], [readFailure(404, 'entity_not_found', missing), missing],
      [async () => { throw new TypeError('Failed to fetch'); }, networkExpected]]) {
      w.fetch = fetch;
      const reader = hooks(), element = RunWorkspace({ variant: 'candidate', initialContext: { run_ref: h.reference(7) }, onNavigate() {} });
      reader.render(element.type, element.props); reader.flush(); await turns();
      h.equal(nodes(reader.render(element.type, element.props)).filter(node => node.props && node.props.role === 'alert').map(text), [expected]);
      reader.unmount();
    }
    w.fetch = routedFetch;
  }
  return { preferences: 'read/write contracts', workspace: 'restore and save-before-check', run: 'preview-before-confirmed-accept-and-navigate',
    budget: 'effective initial value, preflight→preview, latest owner, close/unmount isolation and completed custom input', runtime: h.mode };
}
const root = path.join(__dirname, '../..');
// 排产日期是工厂日历日：判日、不重排时段上界和默认范围在任何浏览器时区下都一样，每个时区在子进程里各跑一遍。
// Pacific/Apia 整天跳过了 2011-12-30，America/Sao_Paulo 当年在零点切换夏令时。值是固定“现在”下的本机今天与默认结束日。
const TIMEZONE_DEFAULTS = { 'Pacific/Apia': ['2011-12-24', '2011-12-30'], 'Asia/Shanghai': ['2011-12-25', '2011-12-31'], 'America/Sao_Paulo': ['2011-12-24', '2011-12-30'] };
function timezoneContract() {
  // 本机“现在”固定为 2011-12-24T22:00Z：Apia、圣保罗还是 24 日，上海已是 25 日。
  class FixedDate extends Date { constructor(...args) { super(...(args.length ? args : [Date.UTC(2011, 11, 24, 22)])); } }
  const context = vm.createContext({ window: {}, Date: FixedDate });
  const tzFiles = ['WorkbenchFormat.js', 'WorkbenchDatePickerModel.js', 'PreflightContract.js'];
  for (const output of compile({ sources: tzFiles.map(name => ({ path: name, code: fs.readFileSync(path.join(root, 'frontend/workbench/app', name), 'utf8') })) }).outputs) vm.runInContext(output.code, context, { filename: output.path });
  const C = context.__wbRuntime.getModule('PreflightContract.js');
  const defaults = C.initialState(undefined).value;
  for (const [start, end, max] of [['2011-12-29', '2011-12-29', '2011-12-30'], ['2011-12-30', '2011-12-30', '2011-12-31'],
    ['2018-11-03', '2018-11-03', '2018-11-04'], ['2018-11-04', '2018-11-04', '2018-11-05'], ['2024-02-28', '2024-02-29', '2024-03-01'],
    ['2023-02-28', '2023-02-28', '2023-03-01'], ['2026-04-30', '2026-04-30', '2026-05-01'], ['2026-12-31', '2026-12-31', '2027-01-01']])
    assert.equal(JSON.stringify(C.admitDraft({ ...defaults, batch_refs: ['a'.repeat(48)], start_date: start, end_date: end }).bounds), JSON.stringify({ min: start + 'T00:00:00', max: max + 'T00:00:00' }), start + ' .. ' + end);
  // 只拦日历上不存在的日期；排产日期能取的年份范围由后端校验（D6-6），前端不再镜像 1900～9999。
  for (const value of ['2023-02-29', '2026-04-31', '0000-01-01']) assert.equal(C.admitDraft({ ...defaults, batch_refs: ['a'.repeat(48)], start_date: value, end_date: value }).bounds, null, value);
  assert.deepEqual([defaults.start_date, defaults.end_date], TIMEZONE_DEFAULTS[process.env.TZ], 'The default range starts on the browser date and ends 6 calendar days later');
  const hold = { start: '2011-12-30T08:00:00.123456', end: '2011-12-31T00:00:00' }, range = { ...defaults, start_date: '2011-12-29', end_date: '2011-12-30' };
  assert.deepEqual({ ...C.initialState({ ...range, hold_window: hold }).value.hold_window }, hold, 'A hold window accepts 6-digit microseconds and may end at midnight after the last planning day');
  for (const badHold of [
    { start: '2011-12-30T08:00', end: '2011-12-31T00:00' },
    { start: '2011-12-30 08:00:00', end: '2011-12-31T00:00:00' },
    { start: '2011-12-30T08:00:00.000000', end: '2011-12-31T00:00:00' },
    { start: '2011-12-30T08:00:00.5', end: '2011-12-31T00:00:00' },
    { ...hold, end: '2011-12-31T00:00:00.000001' },
  ]) {
    assert.throws(() => C.initialState({ ...range, hold_window: badHold }), err => /不重排时段/.test(err.message) && !err.message.includes('精确到分'));
  }
  process.stdout.write('Preflight calendar dates passed: ' + process.env.TZ + '\n');
}
function currentSource() {
  const document = { body: { style: {} }, documentElement: { setAttribute() {} }, addEventListener() {}, removeEventListener() {},
    getElementById: id => id === 'workbench-boot' ? { textContent: '{}' } : { setAttribute() {}, replaceChildren() {} }, createElement: () => ({ setAttribute() {} }) };
  const runtime = vm.createContext({ console, document, URL, URLSearchParams, Map, Set, Date, setTimeout, clearTimeout, setInterval, clearInterval, AbortController, FormData, innerWidth: 1280, innerHeight: 800 });
  Object.assign(runtime, { window: runtime, self: runtime, addEventListener() {}, removeEventListener() {}, dispatchEvent() {}, location: { href: 'http://localhost/workbench' },
    CustomEvent: class { constructor(type, value) { this.type = type; this.detail = value.detail; } } });
  vm.runInContext(fs.readFileSync(path.join(root, 'static/workbench/vendor/react-18.3.1.production.min.js'), 'utf8'), runtime, { filename: 'static/workbench/vendor/react-18.3.1.production.min.js' });
  const files = ['WorkbenchTerms.js', 'WorkbenchFormat.js', 'WorkbenchDatePickerModel.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'shared/network/transport.js',
    'WorkbenchReferences.jsx', 'ResourceControls.jsx', 'WorkbenchPageContext.jsx', 'WorkbenchCaption.jsx', 'BatchContract.js', 'BatchAPI.js',
    'RunGenerationContract.js', 'RunPresentation.js', 'PreflightContract.js', 'PreflightAPI.js', 'PreflightControls.jsx',
    'PreflightBatchPicker.jsx', 'PreflightWorkspace.jsx', 'RunJobAPI.js', 'RunJobControls.jsx', 'RunJobPanel.jsx', 'SchedulingWorkspace.jsx'];
  for (const output of compile({
    sources: files.map(name => ({ path: name, code: fs.readFileSync(path.join(root, 'frontend/workbench/app', name), 'utf8') })) }).outputs) vm.runInContext(output.code, runtime, { filename: output.path });
  return { runtime, mode: 'current-source', reference: number => number.toString(16).padStart(48, '0'), clone: value => JSON.parse(JSON.stringify(value)),
    equal: (left, right) => assert.equal(JSON.stringify(left), JSON.stringify(right)) };
}
if (process.argv[2] === '--timezone') timezoneContract();
else contract(currentSource(), assert).then(result => {
  for (const timezone of Object.keys(TIMEZONE_DEFAULTS)) {
    const child = spawnNodeSync([__filename, '--timezone'], { env: { ...process.env, TZ: timezone } }, `Scheduling preferences (${timezone})`);
    process.stdout.write(child.stdout);
  }
  console.log(JSON.stringify({ mode: 'current-source', result }));
}).catch(error => { console.error(error.stack); process.exitCode = 1; });
