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
  const WorkbenchNavigation = getMod('WorkbenchNavigation.js');
  const Kit = getMod('shared/contract/kit.js');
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
      search_depth_tier:'standard',algo_mode:'improve',graph_analysis_mode:'off'} };
  const timed = { accepted_at:'2026-10-11T08:00:00.000000',started_at:'2026-10-11T08:00:00.100000',finished_at:'2026-10-11T08:00:00.189123' };
  assert.equal(RunPresentation.elapsed(timed),'0.09 秒','Elapsed display caps fractional precision at 2 decimal places');
  assert.equal(RunPresentation.elapsed({...timed,started_at:'2026-10-11T08:00:00.100000',finished_at:'2026-10-11T08:00:00.104000'}),'< 0.01 秒','Positive elapsed rounding below 0.01s displays < 0.01 秒');
  assert.equal(RunPresentation.elapsed({...timed,started_at:'2026-10-11T08:00:00',finished_at:'2026-10-11T08:00:01'}),'1 秒','Second-precision history does not invent fractions');
  assert.equal(RunPresentation.elapsed({...timed,started_at:'2026-10-11T08:00:00',finished_at:'2026-10-11T08:00:00'}),'起止记录在同一秒（记录精确到秒）','A same-second old record states its saved precision');
  assert.equal(RunPresentation.elapsed({...timed,started_at:'2026-10-11T08:00:00.100',finished_at:'2026-10-11T08:00:00.189123'}),'0.09 秒','Elapsed precision uses the coarser saved endpoint capped at 2 decimals');
  assert.equal(RunPresentation.elapsed({...timed,started_at:'2026-10-11T08:00:00.1',finished_at:'2026-10-11T08:00:00.26'}),'0.2 秒','Coarser 1-decimal endpoint is preserved');
  assert.equal(RunPresentation.elapsed({...timed,started_at:'2026-03-08T01:30:00',finished_at:'2026-03-08T02:30:00'}),'1 小时 0 分钟 0 秒','Factory duration uses the saved fields even across browser DST');
  assert.equal(RunPresentation.step({ batch_refs: [] }, null, 0), 1);
  assert.equal(RunPresentation.step({ batch_refs: [] }, null, 2), 2, 'Active chassis advances step to check even with empty manual selection');
  assert.equal(RunPresentation.step({ batch_refs: [] }, { input_ref: inputRef }, 2), 3);
  // 排产偏好只读一次、不续读，后端按 unbound_snapshot 答 snapshot_ref: null（web/routes/workbench/preflight.py scheduling_preferences_read）。
  const serverDefaultWindow = { start_date: '2026-10-11', end_date: '2026-10-17' };
  const preferences = (value, token = writeToken, chassis = [], defaultWindow = serverDefaultWindow) => envelope({ input: value, chassis_batch_refs: chassis, default_date_window: defaultWindow, write_context: { write_token: token,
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
  // 每次取随机数给出确定的不同字节：独立意图各得新请求键，同键重放才看得出是复用。
  let randomDraws = 0;
  w.crypto = { getRandomValues: bytes => { randomDraws++; bytes.forEach((_, index) => { bytes[index] = index < 4 ? (randomDraws >>> (24 - 8 * index)) & 255 : 7; }); return bytes; } };
  w.fetch = async (url, options) => {
    const request = { path: new URL(url, w.location.href).pathname, method: options.method || 'GET',
      body: options.body ? JSON.parse(options.body) : null, signal: options.signal };
    requests.push(request);
    const answer = await route(request);
    return answer instanceof Answer ? answer.response : response(answer, request.path.endsWith('/runs') && request.method === 'POST' ? 202 : 200);
  };

  // An earlier read must not become the write credential; each save reads the current context.
  const freshPrefKey = () => ({ acquire: (wt, payload, meta) => ({ requestKey: w.__wbRuntime.getModule('shared/network/transport.js').requestKey('preferences'), writeToken: wt, payload, meta }) });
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
  assert.deepStrictEqual(await PreflightAPI.savePreferences(C.admitDraft({ ...input, batch_refs: [other, batch] }).input, undefined, freshPrefKey()), sortedKeys(input));
  assert.deepStrictEqual(requests.map(row => row.method), ['GET'], 'The same normalized selection must not create a write even with sorted backend keys');
  requests.length = 0;
  route = request => request.method === 'GET' ? preferences(null) : receipt(sortedKeys(request.body.input));
  assert.deepStrictEqual(await PreflightAPI.savePreferences(input, undefined, freshPrefKey()), sortedKeys(input));
  // savePreferences strips active chassis before POST and consumes the server's normalized receipt.data.input.
  requests.length = 0;
  const serverNormalized = sortedKeys({ ...input, batch_refs: [other] });
  route = request => request.method === 'GET' ? preferences(null, writeToken, [batch]) : receipt(serverNormalized);
  assert.deepStrictEqual(await PreflightAPI.savePreferences(input, undefined, freshPrefKey()), serverNormalized);
  h.equal(requests[1].body.input.batch_refs, [other]);

  // Uncertain/inconsistent writes stop the caller; none substitutes defaults.
  route = request => request.method === 'GET' ? preferences(null) : { ok: true, data: { input } };
  await assert.rejects(PreflightAPI.savePreferences(input, undefined, freshPrefKey()), error => /保存结果不完整/.test(error.message));

  const options = tier => ({ primary_objective: 'min_overdue',
    target_objectives: ['min_overdue', 'min_tardiness', 'min_changeover'], search_depth_tier: tier, algo_mode: 'improve', graph_analysis_mode: 'off' });
  // 批次主数据：永久编号 -> 业务批次号；排产检查应答的 batch_id 与批次列表的 business_code 同源。用例新建的批次在用到它的地方登记。
  const batchIds = new Map([[batch, 'B1'], [other, 'B2']]);
  const batchIdOf = ref => { assert(batchIds.has(ref), '夹具批次没有登记业务批次号：' + ref); return batchIds.get(ref); };
  const globalReason = (code, message) => ({ code, message, summary_title: message, subject_kind: 'global' });
  // 排产检查应答与后端同形（core/services/workbench/run/preflight_result.py summarize；检查票与写入上下文由 web/routes/workbench/preflight.py 补上）。
  // 应答里随任务行与阻断原因变的部分，按 summarize 同一口径派生：行状态 blocked 或被原因点名的工序算已阻断、不算资料有效；批次里有可排工序才纳入，
  // 否则整批排除；没有可排工序又没有别的阻断时报 no_eligible_tasks；运行阻断是「尚未生成排产结果」加全部阻断，检查票的写入上下文原样带上。
  function summary(normalized, tasks, reasons) {
    const batches = normalized.batch_refs.map(batch_ref => ({ batch_ref, batch_id: batchIdOf(batch_ref) }));
    const blockedRefs = new Set(tasks.filter(row => row.status === 'blocked').concat(reasons.filter(item => item.operation_ref)).map(item => item.operation_ref));
    const ready = tasks.filter(row => row.status === 'eligible' && !blockedRefs.has(row.operation_ref)).length;
    const skippedRows = tasks.filter(row => row.status === 'skipped');
    const includedRefs = new Set(tasks.filter(row => row.status === 'eligible').map(row => row.batch_ref));
    const skippedRefs = new Set(skippedRows.map(row => row.batch_ref));
    const resourceGaps = ['machine_missing', 'operator_missing', 'operator_skill_missing', 'machine_authorization_missing'];
    const blockers = ready || reasons.length ? reasons : [globalReason('no_eligible_tasks', '当前选择范围里没有能排产的工序。请重新勾选批次，或先补齐缺的资料。')];
    const runBlockedReasons = [globalReason('schedule_not_computed', '尚未生成排产结果。')].concat(blockers);
    return {
      included_batches: batches.filter(row => includedRefs.has(row.batch_ref)),
      excluded_batches: batches.filter(row => !includedRefs.has(row.batch_ref)).map(row => ({ ...row, reason: '这批没有可排的工序。具体原因见工序明细，或者这批还没生成工艺。' })),
      tasks,
      counts: { ready_tasks: ready, auto_assign_required: 0, skipped_tasks: skippedRows.length, blocked_tasks: blockedRefs.size, protected_tasks: 0,
        selected_batches: batches.length, selected_tasks: tasks.length, no_route_batches: 0, unready_batches: 0,
        missing_resource_tasks: tasks.filter(row => row.issues.some(item => resourceGaps.includes(item.code))).length,
        eligible_tasks: ready, actual_fact_tasks: 0, held_tasks: 0, hold_window_tasks: 0 },
      eligible_tasks: ready, auto_assign_required: 0, skipped_tasks: skippedRows.length, blockers,
      warnings: [globalReason('calendar_not_evaluated', '基础资料检查通过后，排产计算将继续核对资源和班表。'),
        ...(normalized.ready_check ? [] : [globalReason('ready_check_disabled', '这次没有检查齐套状态；原来的齐套记录不变。')]),
        ...batches.filter(row => skippedRefs.has(row.batch_ref)).map(row => ({ code: 'skipped_not_adoptable',
          message: '这批有工序本次跳过，且不符合按工序齐套暂缓条件，排出的结果只能查看、不能采用。请先处理跳过原因后再正式排产。', ...row,
          summary_title: '存在不符合暂缓条件的跳过工序，结果仅可查看、不能采用', subject_kind: 'batch' }))],
      ready_to_schedule: !blockers.length, run_blocked_reasons: runBlockedReasons,
      write_context: { write_token: null, expires_at: null, capabilities: { 'scheduling.preflight': true, 'scheduling.run': false }, blocked_reasons: runBlockedReasons } };
  }
  // 每批一道未报工的车削工序，默认资料有效而纳入；skipped 里的批次那道工序缺设备，按本次规则（缺资源工序不排入）跳过，整批排除，并提醒结果不能采用。
  function checked(value, tier = value.search_depth_tier === undefined ? 'standard' : value.search_depth_tier, chassis = [], skipped = []) {
    const selectedRefs = value.batch_refs.filter(ref => !chassis.includes(ref)).sort();
    const effectiveRefs = Array.from(new Set(selectedRefs.concat(chassis))).sort();
    const normalized = C.initialState({ ...value, batch_refs: effectiveRefs, search_depth_tier: tier }).value;
    const tasks = effectiveRefs.map(batch_ref => ({ operation_ref: 'e' + batch_ref.slice(1), operation_code: batchIdOf(batch_ref) + '-10', batch_ref, batch_id: batchIdOf(batch_ref),
      sequence: 10, piece_id: null, label: '车削', source: 'internal', status: skipped.includes(batch_ref) ? 'skipped' : 'eligible',
      issues: skipped.includes(batch_ref) ? [{ code: 'machine_missing', message: '设备没填、已停用，或者工种对不上。请改派设备，或到资料总览核对。' }] : [],
      predecessor_refs: [], has_execution_facts: false, material_ready_date: null, held: null, blocked: false,
      execution: { execution_state: 'unreported', completion_basis: null, first_actual_start: null, confirmed_finish: null, remaining_quantity: 10,
        data_quality: 'incomplete', known_completed_quantity: 0, unknown_record_count: 0 } }));
    return envelope({ input_ref: inputRef, input_expires_at: '2026-10-11T09:00:00', normalized_input: normalized,
      scope: { source: 'production', batch_refs: effectiveRefs },
      selected_batch_refs: selectedRefs, chassis_batch_refs: chassis.slice().sort(), effective_batch_refs: effectiveRefs,
      ...summary(normalized, tasks, []), no_route_batches: [], unready_batches: [],
      effective_config: { ready_check: normalized.ready_check, material_strategy: normalized.material_strategy,
        missing_resource_policy: normalized.missing_resource_policy, completed_policy: normalized.completed_policy,
        hold_window: value.hold_window === undefined ? null : value.hold_window, hold_window_source: value.hold_window === undefined ? 'default' : 'explicit' },
      config_scope: 'single_run', effective_start: normalized.start_date + 'T00:00:00',
      effective_end_exclusive: Kit.moveDay(normalized.end_date, 1) + 'T00:00:00', effective_start_basis: 'window_lower_bound_not_calendar_slot',
      calendar_check: 'not_evaluated', run_blocked: true, run_options: options(tier) });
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
      // 根组件之外没有 Provider：useContext 取上下文的默认值（页面定位口的默认 unlockSidebar 是空函数）。
      useContext: context => context._currentValue,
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
  let remembered = null; const published = [];
  WorkbenchPageContext.useSnapshot = (value, enabled, options) => { if (enabled) { remembered = value; published.push(options === undefined ? 'default' : options.publishSidebar); } };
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
    const saved = C.initialState({ ...input, hold_window: hold }).value;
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
  // 偏好读回才算首读落定：深链带完整范围时偏好读回前只写历史条目、不发布侧栏；读回并规范化后才发布，没有批次也照常发布。
  for (const context of [{ ...input }, {}]) {
    let release; const gate = new Promise(resolve => { release = resolve; });
    const state = hooks(), props = { initialContext: context, renderRunPanel: noRunPanel };
    route = request => request.path.endsWith('/preferences') ? gate.then(() => preferences({ ...input, batch_refs: [] })) : checked(request.body);
    remembered = null; published.length = 0;
    state.render(PreflightWorkspace, props); state.flush(); await turns(); state.render(PreflightWorkspace, props); state.flush();
    assert(published.every(value => value === false), '偏好读回前不发布侧栏：' + JSON.stringify(context));
    if (context.start_date) assert(remembered !== null && published.length > 0, '深链带完整范围时偏好读回前仍写历史条目');
    release(); await turns(); state.render(PreflightWorkspace, props); state.flush(); await turns(); state.render(PreflightWorkspace, props);
    assert.strictEqual(published.at(-1), true, '偏好读回后发布侧栏，没有批次也照常发布：' + JSON.stringify(context));
    state.unmount();
  }
  // 应答体已整份收到后才中止，浏览器不再让这次读取失败：不理会中止，到 deliver 才交回成功应答；deliver 返回这次实际交回的在途请求数。
  const lateDelivery = () => {
    const waiting = [];
    return { wait: () => new Promise(resolve => waiting.push(resolve)), deliver: value => waiting.splice(0).map(resolve => resolve(value)).length };
  };
  // 外壳在同一页面带入新上下文（effect 重跑）时上一轮偏好首读还在途：清理只能中止它的信号，晚到的旧应答仍交回等待处。
  // 旧应答不发布：草稿、日期范围与在用计划批次都按新上下文的首读落定，也不按旧范围再发检查。
  {
    const oldRead = lateDelivery();
    let preferenceReads = 0;
    route = request => request.path.endsWith('/preferences') ? (++preferenceReads === 1 ? oldRead.wait() : preferences(input)) : checked(request.body);
    requests.length = 0;
    const state = hooks(), first = { initialContext: {}, renderRunPanel: noRunPanel };
    const next = { initialContext: { scope: { source: 'production', batch_refs: [other] } }, renderRunPanel: noRunPanel };
    state.render(PreflightWorkspace, first); state.flush(); await turns();
    const staleRead = requests[0];
    state.render(PreflightWorkspace, next); state.flush(); await turns();
    let tree = state.render(PreflightWorkspace, next); state.flush(); await turns(); tree = state.render(PreflightWorkspace, next);
    const settled = () => [nodes(tree).find(node => node.type === PreflightControls.Rules).props.value,
      text(nodes(tree).find(node => node.props && node.props['data-pf-scope-summary'])), requests.map(row => [row.method, row.path.split('/').at(-1)])];
    const expected = C.initialState({ ...input, batch_refs: [other] }).value, landed = settled();
    assert(staleRead.path.endsWith('/preferences') && staleRead.signal.aborted, 'The context change aborts the first preference read');
    h.equal(landed, [expected, '在用计划自动带入 0 批 · 新增手选 1 批 · 本次排产共 1 批', [['GET', 'preferences'], ['GET', 'preferences'], ['POST', 'preflight']]]);
    h.equal(requests[2].body, expected);
    const staleAnswer = preferences({ ...input, end_date: '2026-10-15' }, writeToken, [batch], { start_date: '2026-09-01', end_date: '2026-09-07' });
    assert.equal(oldRead.deliver(staleAnswer), 1, 'The aborted first read is still waiting and now receives its successful answer');
    await turns(); tree = state.render(PreflightWorkspace, next); state.flush(); await turns(); tree = state.render(PreflightWorkspace, next);
    h.equal(settled(), landed);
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
  // 默认时段转显式编辑按 T00:00:00 边界裁剪；手填空格/短微秒草稿经单次准入规范化，校验、页面记忆、保存偏好与检查共用这份产物；
  // 保存后按准入后的草稿与服务端回传的偏好比对，一致就不改写草稿，检查结果照常发布；工序保留时段展示到微秒。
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
    assert(holdSummaryEl, 'The check result for the admitted draft is published');
    // 服务端回传的偏好与准入后的草稿一致：草稿保留手填写法。
    h.equal(nodes(tree).find(node => node.type === PreflightControls.Rules).props.value.hold_window, { start: '2026-10-11T00:00:00', end: '2026-10-11 08:30:00.5' });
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
    // 缺工时与工序阻断用后端原文（preflight_checks.fields 的 hours_missing、preflight_result.result_blockers 的 operation_blocked）。
    const hoursMissing = '单件工时未填写；填 0 和不填不是一回事。请到基础资料补填。', blockedMessage = '这道工序有资料没填或超出范围。请按下面的明细核对补齐后重新检查。';
    const makeTask = (operation_ref, batch_ref, code, message, sequence = 10, label = '车削') => ({
      operation_ref, operation_code: batchIdOf(batch_ref) + '-' + sequence, batch_ref, batch_id: batchIdOf(batch_ref), sequence, label, piece_id: null, status: 'blocked',
      issues: [{ code, message }], material_ready_date: null, held: null, blocked: true,
      execution: { first_actual_start: null, confirmed_finish: null, remaining_quantity: null },
    });
    const navCalls = [];
    // 检查这些工序所在的批次：应答的计数、纳入/排除批次、阻断与运行阻断都由这些工序行与阻断原因派生（summary）。
    const checkPreflightGaps = async (tasks, blockers) => {
      const state = hooks();
      const props = { initialContext: {}, renderRunPanel: noRunPanel, onNavigate: (view, ctx) => navCalls.push({ view, ctx }) };
      const saved = { ...input, batch_refs: Array.from(new Set(tasks.map(row => row.batch_ref))).sort() };
      route = request => {
        if (request.path.endsWith('/preferences')) return preferences(saved);
        const res = checked(request.body);
        Object.assign(res.data, summary(res.data.normalized_input, tasks, blockers));
        return res;
      };
      state.render(PreflightWorkspace, props); state.flush(); await turns();
      const rendered = state.render(PreflightWorkspace, props);
      const gapCard = nodes(rendered).find(node => node.props && node.props.className === 'pf-check' && text(node).includes('工时 / 工艺 / 外协'));
      const gapButton = nodes(gapCard).find(node => node.type === PreflightControls.Button);
      const metricsText = text(PreflightControls.Metrics(nodes(rendered).find(node => node.type === PreflightControls.Metrics).props));
      assert(metricsText.includes('已阻断工序' + tasks.length) && !metricsText.includes('缺资料工序'), metricsText);
      return { rendered, gapCard, gapButton, unmount: () => state.unmount() };
    };
    const unprovenOnly = await checkPreflightGaps(
      [makeTask(opUnproven, batch, 'execution_resource_interval_unknown', '已开工工序资源占用时间未知')],
      [{ code: 'execution_resource_interval_unknown', operation_ref: opUnproven, operation_code: 'B1-10', batch_ref: batch, message: '已开工工序资源占用时间未知' }]
    );
    assert(text(unprovenOnly.gapCard).includes('0 道缺资料，0 批未生成工艺。'), text(unprovenOnly.gapCard));
    assert.strictEqual(unprovenOnly.gapButton.props.disabled, true, 'Non-data-gap blocker must not enable 处理缺项');
    unprovenOnly.unmount();

    const mixed = await checkPreflightGaps(
      [
        makeTask(opUnproven, batch, 'execution_resource_interval_unknown', '已开工工序资源占用时间未知'),
        makeTask(opGap, other, 'hours_missing', hoursMissing),
      ],
      [
        { code: 'execution_resource_interval_unknown', operation_ref: opUnproven, operation_code: 'B1-10', batch_ref: batch, message: '已开工工序资源占用时间未知' },
        { code: 'operation_blocked', operation_ref: opGap, operation_code: 'B2-10', batch_ref: other, message: blockedMessage },
      ]
    );
    assert(text(mixed.gapCard).includes('1 道缺资料，0 批未生成工艺。'), text(mixed.gapCard));
    assert.strictEqual(mixed.gapButton.props.disabled, false);
    mixed.gapButton.props.onClick();
    assert.strictEqual(navCalls.length, 1);
    assert.strictEqual(navCalls[0].view, 'batches');
    assert.strictEqual(navCalls[0].ctx.focus, undefined, '处理缺项按精确 batchIds 定位，不叠加 focus: gaps 二次过滤');
    assert.strictEqual(navCalls[0].ctx.entity_ref, other, '单批缺项直达该批次详情定位');
    h.equal(navCalls[0].ctx.batchIds, ['B2']);
    mixed.unmount();

    const outOfScopeExecReason = {
      code: 'execution_resource_unknown', operation_ref: h.reference(88), operation_code: 'B-OUT-OP90',
      batch_ref: h.reference(89), batch_id: 'B-OUT', message: '实际记录的设备或人员编号不可用。',
      summary_title: '实际报工缺少可识别的设备或人员编号', subject_kind: 'operation',
    };
    const reasonsHost = hooks();
    const reasonsProps = { data: {
      tasks: [makeTask(opGap, other, 'hours_missing', hoursMissing, 20, '精车')],
      included_batches: [], excluded_batches: [{ batch_ref: other, batch_id: batchIdOf(other) }],
      run_blocked_reasons: [
        { code: 'operation_blocked', operation_ref: opGap, operation_code: 'B2-20', batch_ref: other, message: blockedMessage, summary_title: '缺少必填资料', subject_kind: 'operation' },
        outOfScopeExecReason,
      ], warnings: [],
    } };
    let reasonsTree = reasonsHost.render(PreflightControls.Reasons, reasonsProps);
    assert.equal(nodes(reasonsTree).filter(node => node.props && node.props.className === 'pf-reason-item').length, 0,
      'Collapsed pf-reasons mounts 0 .pf-reason-item nodes');
    nodes(reasonsTree).find(node => node.props && node.props.className === 'pf-reasons').props.onToggle({ currentTarget: { open: true } });
    reasonsTree = reasonsHost.render(PreflightControls.Reasons, reasonsProps);
    const reasonItems = nodes(reasonsTree).filter(node => node.props && node.props['data-reason-code']);
    assert(text(reasonItems.find(n => n.props['data-reason-code'] === 'operation_blocked')).startsWith('B2 · 20 精车：'),
      'Operation-level reason resolves task label');
    assert(text(reasonItems.find(n => n.props['data-reason-code'] === 'execution_resource_unknown')).startsWith('B-OUT · B-OUT-OP90：'),
      'Out-of-scope execution_resource_unknown falls back to batch_id · operation_code');
    reasonsHost.unmount();

    // 多批缺资料跳转（不带单批 entity_ref）。
    const opGap2 = h.reference(54);
    const multiGap = await checkPreflightGaps(
      [
        makeTask(opGap2, batch, 'hours_missing', hoursMissing),
        makeTask(opGap, other, 'hours_missing', hoursMissing),
      ],
      [
        { code: 'operation_blocked', operation_ref: opGap2, operation_code: 'B1-10', batch_ref: batch, message: blockedMessage },
        { code: 'operation_blocked', operation_ref: opGap, operation_code: 'B2-10', batch_ref: other, message: blockedMessage },
      ]
    );
    assert(text(multiGap.gapCard).includes('2 道缺资料，0 批未生成工艺。'), text(multiGap.gapCard));
    multiGap.gapButton.props.onClick();
    assert.strictEqual(navCalls.length, 2);
    assert.strictEqual(navCalls[1].ctx.entity_ref, undefined, 'Multi-batch gaps do not set single entity_ref');
    h.equal(navCalls[1].ctx.batchIds, ['B1', 'B2']);
    multiGap.unmount();

    // MINOR-2：齐套状态「查看批次」按精确 batchIds 与单批 entity_ref 定位，不再附带 focus: 'unready'。
    {
      const unreadyState = hooks();
      const unreadyProps = { initialContext: {}, renderRunPanel: noRunPanel, onNavigate: (view, ctx) => navCalls.push({ view, ctx }) };
      route = request => {
        if (request.path.endsWith('/preferences')) return preferences(input);
        const res = checked(request.body);
        res.data.counts.unready_batches = 1;
        res.data.unready_batches = [{ batch_ref: batch, batch_id: batchIdOf(batch) }];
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
      h.equal(navCalls.at(-1).ctx.batchIds, ['B1']);
      h.equal(navCalls.at(-1).ctx.return_to, { view: 'run', context: input });
      unreadyState.unmount();
    }
  }

  const pickerState = hooks(), pickerCalls = [], selections = [], completedRef = h.reference(40);
  // 后端按物料记录算不出有效齐套时 display_ready_status 是 null（字段原值仍是 yes）。
  // 这一行是后端按 active_for_start_date 列入的未结案已完工批次（开始日期当天才完工、仍在当前正式计划里）。
  const completedRow = { ref: completedRef, business_code: 'DONE-001', label: '当天完工批次', status: 'completed',
    fields: { due_date: '2026-10-10', priority: 'normal', ready_status: 'yes' }, display_ready_status: null, relationships: { part_no: 'P1', operation_count: 1 } };
  const pickerProps = { selected: [], onChange: patch => selections.push(patch.batch_refs), disabled: false, startDate: input.start_date, knownCodes: new Map(), onRememberCodes() {}, chassisRefs: [] };
  // 后端 _filter_by_readiness 按有效齐套过滤：display_ready_status 为 null 的行不算齐套，“仅齐套”范围里没有它。
  route = request => {
    if (request.path.endsWith('/preferences')) return preferences(input);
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

  // 快捷全选扣除在用底盘且选择器内部不再重复渲染第二条底盘提示横幅。
  {
    const chRef = h.reference(45), manualRef = h.reference(46), chSelections = [];
    const chRow = { ...completedRow, ref: chRef, business_code: 'CH-001', status: 'processing' };
    const manRow = { ...completedRow, ref: manualRef, business_code: 'MAN-001', status: 'pending' };
    const chPicker = hooks();
    let latestServerChassis = [chRef];
    const chProps = { selected: [], onChange: patch => chSelections.push(patch), disabled: false, startDate: input.start_date, knownCodes: new Map(), onRememberCodes() {}, chassisRefs: [chRef] };
    route = request => {
      if (request.path.endsWith('/preferences')) return preferences(input, writeToken, latestServerChassis);
      if (request.path === batchPath + 'query') return envelope({ entities: [chRow, manRow], page: { number: 1, size: request.body.size, total: 2, pages: 1 } });
      assert.equal(request.path, batchPath + 'selection');
      return envelope({ refs: [chRef, manualRef], count: 2 });
    };
    chPicker.render(PreflightBatchPicker, chProps); chPicker.flush(); await turns();
    let chTree = chPicker.render(PreflightBatchPicker, chProps);
    assert(!nodes(chTree).some(node => node.props && node.props['data-pf-chassis-hint']), 'PreflightBatchPicker does not duplicate the outer chassis hint banner');
    assert(text(chTree).includes('新增手选 0 批'), 'Picker counter clarifies manual additions when active chassis exists');
    for (const label of ['全部可选', '仅齐套', '全选当前筛选']) {
      await nodes(chTree).find(node => node.type === PreflightControls.Button && text(node) === label).props.onClick();
      chTree = chPicker.render(PreflightBatchPicker, chProps);
      h.equal(chSelections.at(-1), { batch_refs: [manualRef], chassis_refs: [chRef] }, label + ' filters out active chassis batches and reports latest chassis atomically');
    }
    // 另一标签页将 manualRef 新纳入底盘（即使父页 chassisRefs 尚未刷新）：快捷全选实时读取最新 chassis_batch_refs，过滤新底盘并在单次 onChange 中原子回传。
    latestServerChassis = [chRef, manualRef];
    await nodes(chTree).find(node => node.type === PreflightControls.Button && text(node) === '全部可选').props.onClick();
    h.equal(chSelections.at(-1), { batch_refs: [], chassis_refs: [chRef, manualRef] }, 'Shortcut select atomically delivers stripped manual refs and refreshed chassis refs');
    chPicker.unmount();
  }

  // 批次列表读取走真实 useQuery，只替换列表应答：换范围时中止旧读取、丢弃晚到的应答；读取出错后重试期间不闪回旧列表；
  // 换范围同时撤下上一次选择动作的错误，列表读取错误一直留到下一次读取。
  const heldPicker = hooks(), heldLists = [];
  const heldPickerProps = { selected: [], onChange() {}, disabled: false, knownCodes: new Map(), onRememberCodes() {}, chassisRefs: [] };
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
  const raceProps = { selected: [], onChange: patch => raceSelections.push(patch.batch_refs), disabled: false, startDate: '2026-10-11', knownCodes: new Map(), onRememberCodes() {}, chassisRefs: [] }, nextDayProps = { ...raceProps, startDate: '2026-10-12' };
  route = request => {
    if (request.path.endsWith('/preferences')) return preferences(input);
    return new Promise(resolve => raceRequests.push({ path: request.path, scope: request.body, signal: request.signal, resolve }));
  };
  const renderRace = props => { const tree = racePicker.render(PreflightBatchPicker, props); racePicker.flush(); return tree; };
  const settleRace = async props => { renderRace(props); await turns(); return renderRace(props); };
  // 已有可见页时读取说明是列表上方的状态行，列表继续挂着并标 aria-busy。
  const raceStatus = tree => nodes(tree).filter(node => node.props.role === 'status').map(text);
  const raceListBusy = tree => nodes(tree).some(node => node.props['aria-label'] === '可选排产批次列表' && node.props['aria-busy'] === true);
  await settleRace(raceProps); raceRequests[0].resolve(heldPage(completedRow));
  const lateShortcut = pickerButton(await settleRace(raceProps), '全部可选').props.onClick(); await turns();
  assert.equal(raceRequests[1].path, batchPath + 'selection');
  const checkingTree = renderRace(raceProps);
  assert(raceStatus(checkingTree).includes('正在核对全部选择范围') && raceListBusy(checkingTree), '快捷全选核对中保留已读列表并标忙');
  renderRace(nextDayProps); const raceTree = await settleRace(nextDayProps);
  assert.equal(raceRequests[1].signal.aborted, true, '换开始日期中止旧日期的快捷全选');
  assert(!raceStatus(raceTree).includes('正在核对全部选择范围') && raceStatus(raceTree).includes('正在读取批次') && raceListBusy(raceTree), '换开始日期撤下核对说明，新范围读取中保留上一页列表并标忙');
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
        selected: selectedRefs, onChange: patch => { selectedRefs = patch.batch_refs; }, disabled: false,
        startDate, knownCodes: persistedCodes, onRememberCodes: rememberPersisted, chassisRefs: [],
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
        selected: selectedRefs, onChange: patch => { selectedRefs = patch.batch_refs; }, disabled: false,
        startDate: '2026-10-12', knownCodes: persistedCodes, onRememberCodes: rememberPersisted, chassisRefs: [],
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
    assert.equal(cancelDoneBtn.props['data-wb-print-value'], true, '隐藏已选按钮承载批次号，打印时保留');
    assert.equal(pickerButton(hTree, '收起非当前页已选').props['data-wb-print-value'], undefined, '展开收起是纯操作按钮，打印时隐藏');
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
        selected: errorSelected, onChange: patch => { errorSelected = patch.batch_refs; }, disabled: false,
        startDate: '2026-10-12', knownCodes: persistedCodes, onRememberCodes: rememberPersisted, chassisRefs: [],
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

  // Mounting RunJobPanel never auto-requests /runs/preview or opens Confirmation; clicking「核对并开始排产」is the single explicit entry.
  w.document.hidden = false;
  const runRef = h.reference(3), admitted = { run_ref: runRef, job_ref: runRef, state: 'queued',
    candidates: [], result_persisted: false, accepted_at: '2026-10-11T08:00:00',
    started_at: null, finished_at: null, receipt_ref: null, error: null, scope_summary: jobScope };
  // Every preflight and run preview carries run_options with the effective time budget (core/services/workbench/run/preflight.py).
  let checkNumber = 0;
  function budgetChecked(value, tier, chassis = [], skipped = []) {
    const result = checked(value, tier, chassis, skipped);
    result.data.input_ref = String(++checkNumber).padStart(32, '0');
    return result;
  }
  const previewFor = result => envelope({ input_ref: result.data.input_ref, normalized_input: result.data.normalized_input,
    run_options: result.data.run_options, calendar_check: 'not_evaluated', warnings: [],
    write_context: { write_token: result.data.input_ref.replace(/^0/, 'p'), expires_at: '2026-10-11T09:00:00', capabilities: { 'scheduling.run': true }, blocked_reasons: [] } });
  // 可提交的检查结果：B1 有资料有效的工序而纳入，B2 那道工序本次跳过而排除（没有阻断，仍可开始排产）。
  const runnable = budgetChecked(input, undefined, [], [other]), runnablePreview = previewFor(runnable);
  h.equal([runnable.data.included_batches.map(row => row.batch_id), runnable.data.excluded_batches.map(row => row.batch_id), runnable.data.blockers], [['B1'], ['B2'], []]);
  const startRunButton = treeNode => nodes(treeNode).find(node => node.type === RunJobControls.Button && text(node) === '核对并开始排产');
  route = request => request.path.endsWith('/runs/preview') ? runnablePreview :
    { ok: true, result: 'accepted', run_ref: runRef, receipt_ref: 'a'.repeat(32), replayed: false };
  const panelNavigations = [];
  const panel = hooks(), props = { preflight: runnable.data, onNavigate: (...args) => panelNavigations.push(args) };
  requests.length = 0;
  panel.render(RunJobPanel, props); panel.flush(); await turns();
  tree = panel.render(RunJobPanel, props);
  assert.deepStrictEqual(requests, [], 'Mounting RunJobPanel with valid preflight must NOT auto-request /runs/preview');
  assert(!nodes(tree).some(node => node.type === RunJobControls.Confirmation), 'Preflight alone must NOT auto-open Confirmation modal');
  await startRunButton(tree).props.onClick(); await turns();
  tree = panel.render(RunJobPanel, props);
  const confirmation = nodes(tree).find(node => node.type === RunJobControls.Confirmation);
  assert(confirmation, 'Clicking 核对并开始排产 requests /runs/preview and opens Confirmation');
  assert.deepStrictEqual(requests.map(row => row.path), ['/api/workbench/v1/scheduling/runs/preview']);
  // 确认窗的「本次排产批次」按这份检查的有效范围逐批列出业务批次号：纳入的 B1 与排除的 B2 都在。
  const confirmationTree = hooks().render(RunJobControls.Confirmation, confirmation.props);
  h.equal(nodes(nodes(confirmationTree).find(node => node.type === 'ol' && node.props.className === 'rj-confirm-batches')).filter(node => node.type === 'li').map(text),
    ['B1', 'B2']);
  // New inputRef clears old confirmation session without auto-requesting /runs/preview.
  const nextRunnable = budgetChecked(input);
  panel.render(RunJobPanel, { ...props, preflight: nextRunnable.data }); panel.flush(); await turns();
  const clearedTree = panel.render(RunJobPanel, { ...props, preflight: nextRunnable.data });
  assert(!nodes(clearedTree).some(node => node.type === RunJobControls.Confirmation), 'New inputRef closes previous confirmation without auto-reopening');
  assert.deepStrictEqual(requests.map(row => row.path), ['/api/workbench/v1/scheduling/runs/preview'], 'New inputRef does not auto-call /runs/preview');
  // Re-open on original runnable and confirm.
  panel.render(RunJobPanel, props); panel.flush(); await turns();
  await startRunButton(panel.render(RunJobPanel, props)).props.onClick(); await turns();
  await nodes(panel.render(RunJobPanel, props)).find(node => node.type === RunJobControls.Confirmation).props.onConfirm();
  assert.deepStrictEqual(requests.map(row => row.path), ['/api/workbench/v1/scheduling/runs/preview', '/api/workbench/v1/scheduling/runs/preview', '/api/workbench/v1/scheduling/runs']);
  assert.strictEqual(requests[2].body.input_ref, runnable.data.input_ref); assert.strictEqual(requests[2].body.write_token, runnablePreview.data.write_context.write_token);
  assert(/^run-[0-9a-f]{48}$/.test(requests[2].body.request_key));
  h.equal(panelNavigations, [['run', { run_ref: runRef }]]);
  panel.unmount();

  // 计算程序没接上时，点击「核对并开始排产」后按钮理由和原因列表都照后端阻断原因的原话显示；同 inputRef 重新核对失败保留原原因与重核按钮。
  const runRoute = route, workerReason = { code: 'run_worker_not_connected', message: '排产功能尚未开通，这次排产不能开始。请联系维护人员。', summary_title: '排产功能尚未开通，这次排产不能开始。请联系维护人员。', subject_kind: 'global' };
  const workerPreview = h.clone(runnablePreview);
  workerPreview.data.write_context = { write_token: null, expires_at: null, capabilities: { 'scheduling.run': false }, blocked_reasons: [workerReason] };
  route = request => { assert(request.path.endsWith('/runs/preview')); return workerPreview; };
  const workerless = hooks();
  workerless.render(RunJobPanel, props); workerless.flush(); await turns();
  await startRunButton(workerless.render(RunJobPanel, props)).props.onClick(); await turns();
  let workerlessTree = workerless.render(RunJobPanel, props);
  assert.equal(nodes(workerlessTree).find(node => node.props.className === 'rj-muted rj-action-reason').props.children, workerReason.message);
  const workerReasons = nodes(workerlessTree).find(node => node.type === PreflightControls.Reasons);
  assert(workerReasons, 'RunJobPanel uses unified PreflightControls.Reasons');
  const workerReasonsHost = hooks();
  assert.equal(text(workerReasonsHost.render(PreflightControls.Reasons, workerReasons.props)), workerReason.message);
  workerReasonsHost.unmount();
  // P4/A7：已预检阻断区按阻断在先合并 blocked_reasons 与同身份 warnings（不漏传 warnings），且可展开查看完整原始明细。
  const mergedPreview = h.clone(workerPreview);
  const pausedWarn = {
    code: 'predecessor_window_paused_successor_warning',
    operation_ref: 'e'.repeat(48),
    operation_code: 'B1#10',
    batch_ref: batch,
    batch_id: 'B1',
    message: '前道晚于已暂停后道实际开工，排产将跳过该暂停链。',
    summary_title: '前道晚于已暂停后道实际开工，排产将跳过该链',
    subject_kind: 'operation',
  };
  const deferredWarn = {
    code: 'official_deferred_not_adoptable',
    batch_ref: other,
    batch_id: 'B2',
    message: '这批有上一版正式计划已排的工序本次晚到料暂未安排，排出的结果只能查看、不能采用。请先调整物料到齐日期后再正式排产。',
    summary_title: '上一版正式计划已排工序本次等料暂缓，结果仅可查看、不能采用',
    subject_kind: 'batch',
  };
  mergedPreview.data.warnings = [pausedWarn, deferredWarn];
  route = request => { assert(request.path.endsWith('/runs/preview')); return mergedPreview; };
  const mergedPanel = hooks();
  mergedPanel.render(RunJobPanel, props); mergedPanel.flush(); await turns();
  await startRunButton(mergedPanel.render(RunJobPanel, props)).props.onClick(); await turns();
  const mergedPanelTree = mergedPanel.render(RunJobPanel, props);
  const mergedReasonsEl = nodes(mergedPanelTree).find(node => node.type === PreflightControls.Reasons);
  assert(mergedReasonsEl, 'P4/A7: blocked RunJobPanel renders unified PreflightControls.Reasons');
  const mergedHost = hooks();
  let mergedTree = mergedHost.render(PreflightControls.Reasons, mergedReasonsEl.props);
  const mergedGroups = nodes(mergedTree).filter(n => n.props && n.props['data-reason-group']);
  assert.deepStrictEqual(
    mergedGroups.map(n => n.props['data-reason-group']),
    ['run_worker_not_connected', 'predecessor_window_paused_successor_warning', 'official_deferred_not_adoptable'],
    'P4/A7: blocked_reasons appear first followed by same-identity warnings',
  );
  assert.equal(nodes(mergedTree).filter(n => n.props && n.props.className === 'pf-reason-item').length, 0);
  nodes(mergedTree).find(n => n.props && n.props.className === 'pf-reasons').props.onToggle({ currentTarget: { open: true } });
  mergedTree = mergedHost.render(PreflightControls.Reasons, mergedReasonsEl.props);
  const mergedItems = nodes(mergedTree).filter(n => n.props && n.props.className === 'pf-reason-item');
  assert.equal(mergedItems.length, 2, 'P4/A7: expanding blocked preview reasons reveals warning detail items');
  assert(text(mergedItems[0]).includes('跳过该暂停链') && text(mergedItems[1]).includes('调整物料到齐日期'),
    'P4/A7: warning details preserve full pause-chain and late-material remediation messages');
  mergedHost.unmount();
  mergedPanel.unmount();
  route = request => { assert(request.path.endsWith('/runs/preview')); return workerPreview; };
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
      await startRunButton(failed.render(RunJobPanel, props)).props.onClick(); await turns();
      const failedTree = failed.render(RunJobPanel, props);
      h.equal(nodes(failedTree).filter(node => node.props && node.props.role === 'alert').map(text), [expected]);
      assert(!nodes(failedTree).some(node => node.type === RunJobControls.Confirmation), 'A failed check keeps the confirmation closed');
      if (requestRef) assert(nodes(failedTree).some(node => node.type === WorkbenchReference && node.props.entries['结果编号'] === requestRef), 'The backend reference stays with its error');
      failed.unmount();
    }
    // A9：这张检查票已经开始过排产时，预览答 409 input_already_used：不开确认、显示后端原话，按钮改提示去「重新检查」，再点也不再发核对请求。
    const used = '这份检查结果已经开始过排产，请重新检查后再开始下一次。', usedRejection = rejection(409, 'input_already_used', used);
    let usedCalls = 0;
    w.fetch = async (...args) => { usedCalls++; return usedRejection(...args); };
    const usedPanel = hooks();
    usedPanel.render(RunJobPanel, props); usedPanel.flush(); await turns();
    await startRunButton(usedPanel.render(RunJobPanel, props)).props.onClick(); await turns();
    const usedTree = usedPanel.render(RunJobPanel, props);
    h.equal(nodes(usedTree).filter(node => node.props && node.props.role === 'alert').map(text), [used]);
    assert(!nodes(usedTree).some(node => node.type === RunJobControls.Confirmation), 'A9: 已用票不开确认');
    const usedStart = nodes(usedTree).find(node => node.type === RunJobControls.Button && text(node) === '核对并开始排产');
    h.equal([usedStart.props.reason, usedStart.props.className], ['这份检查结果已经开始过排产，请点「重新检查」后再开始下一次。', 'btn']);
    await usedStart.props.onClick(); await turns();
    assert.equal(usedCalls, 1, 'A9: 已用票不再触发核对请求');
    usedPanel.unmount();
    w.fetch = panelFetch;
  }

  const abortError = () => Object.assign(new Error('The operation was aborted.'), { name: 'AbortError' });
  // 一直等着、直到请求被中止才像浏览器 fetch 一样以 AbortError 结束的慢请求。
  const hanging = () => ({ wait: signal => new Promise((_, reject) => {
    if (signal.aborted) reject(abortError()); else signal.addEventListener('abort', () => reject(abortError()), { once: true });
  }) });
  const modern = budgetChecked(input);
  modern.data.normalized_input = sortedKeys(modern.data.normalized_input);
  for (const tier of ['fast', 'standard', 'deep']) {
    h.equal(C.initialState({ ...input, search_depth_tier: tier }).value.search_depth_tier, tier);
    h.equal(C.admitDraft({ ...input, search_depth_tier: tier }).input.search_depth_tier, tier);
  }
  for (const invalid of [true, 10, null, 'quick', 'Deep', 'toString']) {
    assert.throws(() => C.initialState({ ...input, search_depth_tier: invalid }), /请核对/);
    assert.match(C.admitDraft({ ...input, search_depth_tier: invalid }).error.message, /请核对/);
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
      error: { code: 'storage_failure', message: '这次检查没有完成。', fields: [], retryable: false, request_ref: 'a'.repeat(32) } }) });
  const rejectedPanel = hooks();
  rejectedPanel.render(RunJobPanel, props); rejectedPanel.flush(); await turns();
  await startRunButton(rejectedPanel.render(RunJobPanel, props)).props.onClick(); await turns();
  await nodes(rejectedPanel.render(RunJobPanel, props)).find(node => node.type === RunJobControls.Confirmation).props.onConfirm();
  const rejectedTree = rejectedPanel.render(RunJobPanel, props);
  const rejectedAlerts = nodes(rejectedTree).filter(node => node.props && node.props.role === 'alert').map(text);
  assert(rejectedAlerts.some(line => line.includes('这次提交结果尚未确认，请勿刷新页面')), 'A 500 storage_failure on a request_key command shows idempotent replay guidance instead of generic refresh copy');
  rejectedPanel.unmount();
  w.fetch = routedFetch;
  assert.equal(RunPresentation.stage({ ...admitted, state: 'running', scope_summary: { ...jobScope, run_options: options('standard') } }), '正在共同优化方案');
  // 运行中收到求解进度：标题带当前阶段中文名与已完成 / 本次上限的排法计算次数。
  assert.equal(RunPresentation.stage({ ...admitted, state: 'running', scope_summary: { ...jobScope, run_options: options('standard') },
    progress: { completed_decodes: 42, total_budget_decodes: 420, stage: 'profiles' } }), '正在共同优化方案 · 按规则生成排法（42 / 420）');

  // The actual SchedulingWorkspace callback connects the persistent parent and panel hook frames.
  async function confirmationFlow({ preflightWait, previewWait, savedInput = input, chassis = [], openConfirmation = true, context = {} } = {}) {
    requests.length = 0;
    const checks = new Map(), rootFrame = hooks(), parentFrame = hooks(), childFrame = hooks(), flowNavigations = [];
    let parentTree, childTree;
    route = request => {
      if (request.path.endsWith('/preferences')) return preferences(savedInput, writeToken, chassis);
      if (request.path.endsWith('/preflight')) {
        const result = budgetChecked(request.body, undefined, chassis); checks.set(result.data.input_ref, result);
        if (preflightWait && request.body.search_depth_tier === preflightWait.tier) { preflightWait.result = result; return preflightWait.wait(request.signal); }
        return result;
      }
      if (request.path.endsWith('/runs/preview')) {
        const result = checks.get(request.body.input_ref), value = previewFor(result);
        if (previewWait && result.data.run_options.search_depth_tier === previewWait.tier) return previewWait.wait(request.signal);
        return value;
      }
      assert.equal(request.path, '/api/workbench/v1/scheduling/runs');
      return { ok: true, result: 'accepted', run_ref: runRef, receipt_ref: 'a'.repeat(32), replayed: false };
    };
    const pageContext = context;
    function render() {
      const rootTree = rootFrame.render(RunWorkspace, { onNavigate: (...args) => flowNavigations.push(args), initialContext: pageContext }); rootFrame.flush();
      const parent = nodes(rootTree).find(node => node.type === PreflightWorkspace);
      parentTree = parentFrame.render(PreflightWorkspace, parent.props); parentFrame.flush();
      const child = nodes(parentTree).find(node => node.type === RunJobPanel);
      childTree = childFrame.render(RunJobPanel, child.props); childFrame.flush();
    }
    async function settle() { for (let i = 0; i < 3; i++) { render(); await turns(); } render(); }
    await settle();
    assert(!nodes(childTree).some(node => node.type === RunJobControls.Confirmation), 'Opening RunWorkspace never auto-opens Confirmation');
    assert(!requests.some(row => row.path.endsWith('/runs/preview')), 'Opening RunWorkspace never auto-requests /runs/preview');
    if (openConfirmation) {
      await startRunButton(childTree).props.onClick();
      await settle();
    }
    return { settle, render, navigations: flowNavigations, confirmation: () => nodes(childTree).find(node => node.type === RunJobControls.Confirmation),
      parent: () => parentTree, child: () => childTree, stop() { childFrame.unmount(); parentFrame.unmount(); rootFrame.unmount(); } };
  }
  const firstBudget = { tier: 'deep', ...hanging() }, flow = await confirmationFlow({ preflightWait: firstBudget });
  let dialog = flow.confirmation();
  assert(dialog); assert.equal(dialog.props.preflight.run_options.search_depth_tier, 'standard', 'The saved effective search depth supplies the initial choice');
  assert.deepEqual(requests.map(row => row.path), ['/api/workbench/v1/scheduling/preferences', '/api/workbench/v1/scheduling/preflight', '/api/workbench/v1/scheduling/runs/preview']);
  const staleConfirm = dialog.props.onConfirm;
  const obsoleteBudget = dialog.props.onTierChange('deep'); await flow.settle();
  dialog = flow.confirmation();
  assert(dialog && dialog.props.preview && dialog.props.preview.run_options.search_depth_tier === 'standard' && dialog.props.busy, 'In-flight search depth recheck preserves the published standard preview while busy blocks submission');
  await staleConfirm(); assert(!requests.some(row => row.path.endsWith('/runs')), 'A saved old confirm callback cannot submit its retired credential');
  const budgetRead = requests.at(-1); assert.equal(budgetRead.body.search_depth_tier, 'deep');
  await dialog.props.onTierChange('fast'); await flow.settle();
  dialog = flow.confirmation();
  assert(dialog && dialog.props.preview); assert.equal(dialog.props.preview.run_options.search_depth_tier, 'fast');
  assert(budgetRead.signal.aborted, 'The newer search depth cancels the parent request belonging to the old choice');
  const newest = dialog.props.preview;
  await obsoleteBudget; await flow.settle();
  assert.equal(flow.confirmation().props.preview.input_ref, newest.input_ref, 'The aborted deep check settles without replacing the current confirmation');
  assert.equal(requests.filter(row => row.path.endsWith('/runs/preview')).length, 2, 'Only the initial and latest valid check obtain a preview');
  assert.equal(requests.filter(row => row.path.endsWith('/preferences')).length, 1, 'Search depth changes neither save nor reread preferences');
  h.equal(requests.filter(row => row.path.endsWith('/preflight')).at(-1).body, { ...input, search_depth_tier: 'fast' });
  await flow.confirmation().props.onConfirm();
  const latestAccept = requests.at(-1);
  assert.equal(latestAccept.path, '/api/workbench/v1/scheduling/runs');
  assert.equal(latestAccept.body.input_ref, newest.input_ref); assert.equal(latestAccept.body.write_token, newest.write_context.write_token);
  assert(/^run-[0-9a-f]{48}$/.test(latestAccept.body.request_key));
  h.equal(flow.navigations, [['run', { run_ref: runRef }]]);
  flow.stop();

  const closingBudget = { tier: 'deep', ...hanging() }, closing = await confirmationFlow({ preflightWait: closingBudget });
  const closedRead = closing.confirmation().props.onTierChange('deep'); await closing.settle();
  closing.confirmation().props.onClose(); await closing.settle();
  assert(!closing.confirmation()); assert(requests.at(-1).signal.aborted);
  assert(!text(closing.parent()).includes('正在读取批次'), 'Closing immediately releases the parent reading state');
  await closedRead; await closing.settle();
  assert(!closing.confirmation(), 'The aborted check settles without reopening the closed confirmation');
  assert.equal(requests.filter(row => row.path.endsWith('/runs/preview')).length, 1, 'The aborted check obtains no preview');
  closing.stop();

  const slowPreview = { tier: 'deep', ...hanging() }, closedPreview = await confirmationFlow({ previewWait: slowPreview });
  const previewRead = closedPreview.confirmation().props.onTierChange('deep'); await closedPreview.settle();
  assert(closedPreview.confirmation().props.preview.run_options.search_depth_tier === 'standard' && closedPreview.confirmation().props.busy);
  closedPreview.confirmation().props.onClose(); await closedPreview.settle();
  assert(requests.at(-1).path.endsWith('/runs/preview') && requests.at(-1).signal.aborted, 'Closing aborts the in-flight deep preview');
  await previewRead; await closedPreview.settle();
  assert(!closedPreview.confirmation(), 'The finished parent check and the aborted preview cannot reopen the closed session');
  closedPreview.stop();

  const unmountBudget = { tier: 'deep', ...hanging() }, unmounted = await confirmationFlow({ preflightWait: unmountBudget });
  const unmountedRead = unmounted.confirmation().props.onTierChange('deep'); await unmounted.settle(); unmounted.stop();
  assert(requests.at(-1).path.endsWith('/preflight') && requests.at(-1).signal.aborted, 'Unmount aborts the in-flight deep check');
  await unmountedRead; await turns();
  assert.equal(requests.filter(row => row.path.endsWith('/runs/preview')).length, 1, 'The aborted check starts no preview after unmount');

  // 搜索深度只有三档下拉，没有自定义秒数；选新档位即按它重新检查，被拒时选择框退回原档位；选回已核对的档位只撤下在途的重新检查。
  // 确认窗的批次名与生产调用方（RunJobPanel）同一来源：这份检查结果的纳入与排除批次；读取期间仍可关闭。
  const controlFrame = hooks(), controlProps = { preflight: modern.data, preview: previewFor(modern).data, batches: modern.data.included_batches.concat(modern.data.excluded_batches),
    effective: modern.data.effective_config, busy: true, submitting: false, unconfirmed: false, onTierChange() {}, onCancelRecheck() {}, onConfirm() {}, onReplay() {}, onClose() {}, onRetry() {} };
  let controlTree = controlFrame.render(RunJobControls.Confirmation, controlProps); controlFrame.flush();
  assert.equal(controlTree.props.locked, false);
  // 两种出卡方式分开说明：没有在用正式计划时各方向代表方案相同就合并；有在用正式计划时按 A/B/C 策略分别列出，沿用同一排法也不合并。
  const cardModes = text(nodes(controlTree).find(node => node.type === 'p' && text(node).startsWith('搜索深度用于一次共同优化')));
  for (const part of ['没有在用正式计划时按各优化方向给出代表方案', '实际相同就合并成一份', '有在用正式计划时按 A、B、C 三种策略分别列出可用方案', '沿用同一排法的也分别列出'])
    assert(cardModes.includes(part), part);
  const footer = nodes(controlTree.props.footer);
  assert.equal(footer.find(node => text(node) === '取消').props.disabled, false);
  const tierNode = nodes(controlTree).find(node => typeof node.type === 'function' && node.type.name === 'DepthTier');
  let tierAnswer = true;
  const tierFrame = hooks(), tierCalls = [], tierCancels = [], tierProps = { ...tierNode.props,
    onChange: async value => { tierCalls.push(value); return tierAnswer; }, onCancelRecheck: () => tierCancels.push('cancel') };
  let tierTree = tierFrame.render(tierNode.type, tierProps); tierFrame.flush();
  const tierSelect = () => nodes(tierTree).find(node => node.type === 'select');
  assert.equal(tierSelect().props.value, 'standard');
  h.equal(nodes(tierSelect()).filter(node => node.type === 'option').map(node => [node.props.value, text(node)]), [['fast', '快速'], ['standard', '常规'], ['deep', '深入']]);
  assert(!nodes(tierTree).some(node => node.type === 'input'), 'No free-form seconds input remains');
  await tierSelect().props.onChange({ target: { value: 'deep' } });
  tierTree = tierFrame.render(tierNode.type, tierProps); tierFrame.flush();
  assert.equal(tierSelect().props.value, 'deep'); h.equal(tierCalls, ['deep']);
  await tierSelect().props.onChange({ target: { value: 'standard' } });
  tierTree = tierFrame.render(tierNode.type, tierProps); tierFrame.flush();
  assert.equal(tierSelect().props.value, 'standard'); h.equal(tierCalls, ['deep']); h.equal(tierCancels, ['cancel'], 'Choosing the checked tier only cancels the pending recheck');
  tierAnswer = false; await tierSelect().props.onChange({ target: { value: 'fast' } });
  tierTree = tierFrame.render(tierNode.type, tierProps); tierFrame.flush();
  assert.equal(tierSelect().props.value, 'standard', 'A rejected recheck returns the choice to the checked tier'); h.equal(tierCalls, ['deep', 'fast']);
  tierFrame.unmount(); controlFrame.unmount();

  // 搜索深度串行核对竞态：深入核对在途时改选快速，立即中止旧的深入核对；被中止的深入核对不改回选择框，快速核对正常完成并可提交。
  {
    const slowDeep = { tier: 'deep', ...hanging() }, raceFlow = await confirmationFlow({ preflightWait: slowDeep });
    const modalFrame = hooks(), raceTierFrame = hooks();
    const renderConfirmation = () => {
      const conf = raceFlow.confirmation();
      const confTree = modalFrame.render(RunJobControls.Confirmation, conf.props); modalFrame.flush();
      const tierEl = nodes(confTree).find(node => typeof node.type === 'function' && node.type.name === 'DepthTier');
      const raceTierTree = raceTierFrame.render(tierEl.type, tierEl.props); raceTierFrame.flush();
      return { conf, confTree, tierTree: raceTierTree };
    };
    const select = view => nodes(view.tierTree).find(node => node.type === 'select');
    let view = renderConfirmation();
    assert.equal(select(view).props.value, 'standard');
    const pendingDeep = select(view).props.onChange({ target: { value: 'deep' } });
    await raceFlow.settle(); view = renderConfirmation();
    const reqDeep = requests.filter(row => row.path.endsWith('/preflight')).at(-1);
    assert.equal(reqDeep.body.search_depth_tier, 'deep');
    const pendingFast = select(view).props.onChange({ target: { value: 'fast' } });
    await raceFlow.settle(); view = renderConfirmation();
    assert.equal(reqDeep.signal.aborted, true, 'Choosing fast aborts the in-flight deep recheck');
    await pendingDeep; await pendingFast; await raceFlow.settle(); view = renderConfirmation();
    assert.equal(select(view).props.value, 'fast', 'The aborted deep check must not revert the choice');
    assert.equal(view.conf.props.preview.run_options.search_depth_tier, 'fast');
    assert.equal(nodes(view.confTree.props.footer).find(node => text(node) === '确认开始排产').props.disabled, false);
    raceTierFrame.unmount(); modalFrame.unmount(); raceFlow.stop();
  }

  // 晚到的成功应答（见 lateDelivery）：深入重检在途时改选快速，或直接关窗，之后那份深入检查结果才交到等待处。它都要被丢弃：
  // 不替换快速档的检查与核对结果、不写进草稿、不再发核对请求、不改回选择框，也不重开已关的确认窗；快速档结果照常可提交。
  {
    const previewCount = () => requests.filter(row => row.path.endsWith('/runs/preview')).length;
    const panelCheck = flow => nodes(flow.parent()).find(node => node.type === RunJobPanel).props.preflight;
    const lateDeep = { tier: 'deep', ...lateDelivery() }, lateFlow = await confirmationFlow({ preflightWait: lateDeep });
    const modalFrame = hooks(), lateTierFrame = hooks();
    const renderLate = () => {
      const conf = lateFlow.confirmation();
      const confTree = modalFrame.render(RunJobControls.Confirmation, conf.props); modalFrame.flush();
      const tierEl = nodes(confTree).find(node => typeof node.type === 'function' && node.type.name === 'DepthTier');
      const tierTree = lateTierFrame.render(tierEl.type, tierEl.props); lateTierFrame.flush();
      return { conf, select: nodes(tierTree).find(node => node.type === 'select') };
    };
    let view = renderLate();
    const pendingDeep = view.select.props.onChange({ target: { value: 'deep' } }); await lateFlow.settle(); view = renderLate();
    const reqDeep = requests.at(-1);
    assert(reqDeep.path.endsWith('/preflight') && reqDeep.body.search_depth_tier === 'deep');
    await view.select.props.onChange({ target: { value: 'fast' } }); await lateFlow.settle(); view = renderLate();
    assert.equal(reqDeep.signal.aborted, true, 'Choosing fast aborts the deep recheck');
    const fastCheck = view.conf.props.preflight, fastPreview = view.conf.props.preview, previewsBefore = previewCount();
    h.equal([fastCheck.run_options.search_depth_tier, fastPreview.input_ref, remembered.search_depth_tier], ['fast', fastCheck.input_ref, 'fast']);
    assert.equal(lateDeep.deliver(lateDeep.result), 1, 'The aborted deep check is still waiting and now receives its successful answer');
    await pendingDeep; await lateFlow.settle(); view = renderLate();
    h.equal([view.conf.props.preflight.input_ref, view.conf.props.preview.input_ref, panelCheck(lateFlow).input_ref, remembered.search_depth_tier, view.select.props.value, previewCount()],
      [fastCheck.input_ref, fastPreview.input_ref, fastCheck.input_ref, 'fast', 'fast', previewsBefore]);
    await view.conf.props.onConfirm();
    assert.equal(requests.at(-1).path, '/api/workbench/v1/scheduling/runs');
    assert.equal(requests.at(-1).body.input_ref, fastPreview.input_ref, 'The fast preview stays submittable after the late deep answer');
    lateTierFrame.unmount(); modalFrame.unmount(); lateFlow.stop();

    const lateClose = { tier: 'deep', ...lateDelivery() }, closeFlow = await confirmationFlow({ preflightWait: lateClose });
    const standardCheck = panelCheck(closeFlow), closedRead = closeFlow.confirmation().props.onTierChange('deep'); await closeFlow.settle();
    const reqClosed = requests.at(-1);
    assert(reqClosed.path.endsWith('/preflight') && reqClosed.body.search_depth_tier === 'deep');
    closeFlow.confirmation().props.onClose(); await closeFlow.settle();
    assert(!closeFlow.confirmation() && reqClosed.signal.aborted, 'Closing aborts the deep recheck');
    assert.equal(lateClose.deliver(lateClose.result), 1, 'The aborted deep check is still waiting and now receives its successful answer');
    await closedRead; await closeFlow.settle();
    assert(!closeFlow.confirmation(), 'The late deep answer cannot reopen the closed confirmation');
    h.equal([panelCheck(closeFlow).input_ref, 'search_depth_tier' in remembered, previewCount()], [standardCheck.input_ref, false, 1]);
    closeFlow.stop();
  }

  // 改搜索深度第 2 步 /runs/preview 500 保留原常规档有效预览可直提；快速 -> 深入（在途）-> 选回快速立即取消在途重检并保留快速档预览可直提。
  {
    const failPreviewFlow = await confirmationFlow({});
    const orig17 = failPreviewFlow.confirmation().props.preview;
    assert.equal(orig17.run_options.search_depth_tier, 'standard');
    const prevRoute = route;
    route = request => {
      if (request.path.endsWith('/runs/preview')) return failed('预览生成失败');
      return prevRoute(request);
    };
    const res30Fail = await failPreviewFlow.confirmation().props.onTierChange('deep');
    await failPreviewFlow.settle();
    assert.equal(res30Fail, false, 'Failed step-2 /runs/preview returns false');
    assert.equal(failPreviewFlow.confirmation().props.busy, false, 'Failed recheck releases busy');
    assert.equal(failPreviewFlow.confirmation().props.preview.input_ref, orig17.input_ref, 'Failed deep preview preserves the published standard preview');
    route = prevRoute;
    await failPreviewFlow.confirmation().props.onConfirm();
    assert.equal(requests.at(-1).path, '/api/workbench/v1/scheduling/runs');
    assert.equal(requests.at(-1).body.input_ref, orig17.input_ref, 'Preserved standard preview remains immediately submittable');
    failPreviewFlow.stop();

    const slow30Revert = { tier: 'deep', ...hanging() }, revertFlow = await confirmationFlow({ preflightWait: slow30Revert });
    await revertFlow.confirmation().props.onTierChange('fast');
    await revertFlow.settle();
    const preview10 = revertFlow.confirmation().props.preview;
    assert.equal(preview10.run_options.search_depth_tier, 'fast');
    const modalFrame = hooks(), budgetFrame = hooks();
    const renderView = () => {
      const conf = revertFlow.confirmation();
      const confTree = modalFrame.render(RunJobControls.Confirmation, conf.props); modalFrame.flush();
      const budgetEl = nodes(confTree).find(node => typeof node.type === 'function' && node.type.name === 'DepthTier');
      const budgetTree = budgetFrame.render(budgetEl.type, budgetEl.props); budgetFrame.flush();
      return { conf, confTree, budgetTree };
    };
    let v = renderView();
    const pending30 = nodes(v.budgetTree).find(node => node.type === 'select').props.onChange({ target: { value: 'deep' } });
    await revertFlow.settle(); v = renderView();
    const req30 = requests.filter(row => row.path.endsWith('/preflight')).at(-1);
    assert.equal(req30.body.search_depth_tier, 'deep');
    assert.equal(v.conf.props.busy, true);
    const preflightCountBeforeRevert = requests.filter(row => row.path.endsWith('/preflight')).length;
    nodes(v.budgetTree).find(node => node.type === 'select').props.onChange({ target: { value: 'fast' } });
    await revertFlow.settle(); v = renderView();
    assert.equal(req30.signal.aborted, true, 'Reverting the dropdown to the published fast tier aborts the in-flight deep request');
    assert.equal(v.conf.props.busy, false, 'Reverting to the published fast tier immediately releases busy');
    assert.equal(requests.filter(row => row.path.endsWith('/preflight')).length, preflightCountBeforeRevert, 'Reverting to the already-published fast tier fires zero extra preflight');
    await pending30; await revertFlow.settle(); v = renderView();
    assert.equal(v.conf.props.preview.input_ref, preview10.input_ref, 'The aborted deep check leaves the fast preview in place');
    await v.conf.props.onConfirm();
    assert.equal(requests.at(-1).path, '/api/workbench/v1/scheduling/runs');
    assert.equal(requests.at(-1).body.input_ref, preview10.input_ref, 'The fast preview stays immediately submittable after fast -> deep -> fast');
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

  // Batch 5 + 分片 3：空底盘禁用「仅重算在用计划」、有底盘空手选自动只读检查不弹窗、统一三数摘要、去重底盘提示、行级阻断标签、深链扣除底盘、规则文案对齐与预算重检只传纯手选增补。
  {
    const chassisRef = h.reference(88), opRef = h.reference(89);
    batchIds.set(chassisRef, 'B-CHASSIS');
    // 1) 无在用底盘时禁用「仅重算在用计划」并给出清晰原因；规则区如实说明偏好记忆与当次计算时间边界。
    {
      const noChassisState = hooks();
      route = request => request.path.endsWith('/preferences')
        ? preferences({ ...input, batch_refs: [] }, writeToken, [])
        : checked(request.body);
      requests.length = 0;
      noChassisState.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
      noChassisState.flush(); await turns();
      const tree0 = noChassisState.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
      assert.deepStrictEqual(requests.map(r => r.path), ['/api/workbench/v1/scheduling/preferences'], 'Empty manual + empty chassis does not auto-preflight');
      const recomputeBtn = nodes(tree0).find(node => node.type === PreflightControls.Button && text(node) === '仅重算在用计划');
      assert.equal(recomputeBtn.props.disabled, true, '无在用底盘时禁用「仅重算在用计划」');
      assert(recomputeBtn.props.reason && recomputeBtn.props.reason.includes('当前没有在用正式计划批次'));
      assert(text(tree0).includes('在用计划自动带入 0 批 · 新增手选 0 批 · 本次排产共 0 批'));
      const rulesEl = nodes(tree0).find(node => node.type === PreflightControls.Rules);
      const rulesTree = hooks().render(() => PreflightControls.Rules(rulesEl.props));
      assert(text(rulesTree).includes('排产检查会记住本次选批与规则；确认窗的搜索深度仅用于当次运行。'));
      assert(!text(rulesTree).includes('规则仅用于本次排产。'));
      noChassisState.unmount();
    }

    // 2) 有在用底盘且空手选：进页自动只读预检（不弹窗）、三数摘要明确、展开选批器仅 1 条底盘提示、行级阻断显示「已开工保护 · 已阻断」。
    const navCalls = [];
    const pfState = hooks();
    const pfProps = { initialContext: {}, onNavigate: (view, ctx) => navCalls.push({ view, ctx }), renderRunPanel: noRunPanel };
    const b5Response = body => {
      const selectedRefs = body.batch_refs.filter(ref => ref !== chassisRef).sort();
      const effectiveRefs = Array.from(new Set(selectedRefs.concat([chassisRef]))).sort();
      const normalized = { ...C.initialState({ ...body, batch_refs: effectiveRefs, search_depth_tier: body.search_depth_tier === undefined ? 'standard' : body.search_depth_tier }).value };
      return envelope({
        input_ref: inputRef,
        input_expires_at: '2026-10-16T10:00:00',
        normalized_input: normalized,
        selected_batch_refs: selectedRefs,
        chassis_batch_refs: [chassisRef],
        effective_batch_refs: effectiveRefs,
        run_options: options(normalized.search_depth_tier),
        effective_config: { hold_window: { start: '2026-10-15T08:00:00', end: '2026-10-15T12:00:00' }, hold_window_source: 'default' },
        counts: { selected_batches: effectiveRefs.length, selected_tasks: 5, ready_tasks: 3, eligible_tasks: 3, protected_tasks: 2, auto_assign_required: 0, skipped_tasks: 0, blocked_tasks: 1, no_route_batches: 0, actual_fact_tasks: 3, missing_resource_tasks: 0, unready_batches: 0, held_tasks: 2, hold_window_tasks: 1 },
        included_batches: [{ batch_ref: chassisRef, batch_id: 'B-CHASSIS' }],
        excluded_batches: [],
        unready_batches: [],
        no_route_batches: [],
        tasks: [
          {
            operation_code: 'B-CHASSIS#10', operation_ref: opRef, batch_ref: chassisRef, batch_id: 'B-CHASSIS',
            sequence: 10, label: '车削', piece_id: null, status: 'protected', blocked: true, execution_disposition: null,
            issues: [{
              code: 'wip_eta_expired',
              message: '预计完工时间已过。',
              disposition_target: { operation_ref: opRef, operation_code: 'B-CHASSIS#10', batch_ref: chassisRef, batch_id: 'B-CHASSIS' },
            }],
            execution: { first_actual_start: '2026-10-15T08:00:00', confirmed_finish: null, remaining_quantity: 5 },
            held: null,
          },
          {
            operation_code: 'B-CHASSIS#20', operation_ref: h.reference(90), batch_ref: chassisRef, batch_id: 'B-CHASSIS',
            sequence: 20, label: '铣削', piece_id: null, status: 'eligible', blocked: false, execution_disposition: 'paused',
            slot_quantity: 4, execution_release_at: '2026-10-15T12:00:00',
            issues: [], execution: { first_actual_start: '2026-10-15T09:00:00', confirmed_finish: null, remaining_quantity: 4 },
            held: null,
          },
          {
            operation_code: 'B-CHASSIS#30', operation_ref: h.reference(91), batch_ref: chassisRef, batch_id: 'B-CHASSIS',
            sequence: 30, label: '磨削', piece_id: null, status: 'protected', blocked: false, execution_disposition: 'continuation',
            issues: [{ code: 'actuals_preserved', message: '已开工，连续占机到 2026-10-15 11:00:00' }],
            execution: { first_actual_start: '2026-10-15T08:30:00', confirmed_finish: null, remaining_quantity: 3 },
            held: null,
          },
          {
            operation_code: 'B-CHASSIS#40', operation_ref: h.reference(98), batch_ref: chassisRef, batch_id: 'B-CHASSIS',
            sequence: 40, label: '钻孔', piece_id: null, status: 'eligible', blocked: false, execution_disposition: null,
            issues: [], execution: { first_actual_start: null, confirmed_finish: null, remaining_quantity: 10 },
            held: { basis: 'batch_pinned', start: '2026-10-15T12:00:00', end: '2026-10-15T14:00:00' },
          },
          {
            operation_code: 'B-CHASSIS#50', operation_ref: h.reference(99), batch_ref: chassisRef, batch_id: 'B-CHASSIS',
            sequence: 50, label: '检验', piece_id: null, status: 'eligible', blocked: false, execution_disposition: null,
            issues: [], execution: { first_actual_start: null, confirmed_finish: null, remaining_quantity: 10 },
            held: { basis: 'hold_window', start: '2026-10-15T11:00:00', end: '2026-10-15T12:00:00' },
          },
        ],
        blockers: [
          {
            code: 'wip_eta_expired', operation_ref: opRef, operation_code: 'B-CHASSIS#10', batch_ref: chassisRef, batch_id: 'B-CHASSIS',
            message: '预计完工时间已过。',
            summary_title: '在制工序预计完工已过，请到现场填预计完工或登记暂停',
            subject_kind: 'operation',
            disposition_target: { operation_ref: opRef, operation_code: 'B-CHASSIS#10', batch_ref: chassisRef, batch_id: 'B-CHASSIS' },
          },
        ],
        run_blocked_reasons: [
          {
            code: 'wip_eta_expired', operation_ref: opRef, operation_code: 'B-CHASSIS#10', batch_ref: chassisRef, batch_id: 'B-CHASSIS',
            message: '预计完工时间已过。',
            summary_title: '在制工序预计完工已过，请到现场填预计完工或登记暂停',
            subject_kind: 'operation',
            disposition_target: { operation_ref: opRef, operation_code: 'B-CHASSIS#10', batch_ref: chassisRef, batch_id: 'B-CHASSIS' },
          },
        ],
        warnings: [],
      });
    };
    route = request => request.path.endsWith('/preferences')
      ? (request.method === 'GET' ? preferences({ ...input, batch_refs: [] }, writeToken, [chassisRef]) : receipt(request.body.input))
      : b5Response(request.body);
    requests.length = 0;
    pfState.render(PreflightWorkspace, pfProps); pfState.flush(); await turns();
    let pfTree = pfState.render(PreflightWorkspace, pfProps);
    assert.deepStrictEqual(requests.map(r => r.path), ['/api/workbench/v1/scheduling/preferences', '/api/workbench/v1/scheduling/preflight'],
      'Empty manual + non-empty active chassis auto-runs read-only preflight without /runs/preview');
    const checkBtn = nodes(pfTree).find(node => node.type === PreflightControls.Button && ['开始排产检查', '重新检查'].includes(text(node)));
    assert(checkBtn && !checkBtn.props.reason && !checkBtn.props.disabled, 'Batch 5: 空手选有底盘时检查按钮可用');
    const chassisBtn = nodes(pfTree).find(node => node.type === PreflightControls.Button && text(node) === '仅重算在用计划');
    assert(chassisBtn && !chassisBtn.props.disabled, 'Batch 5: 有在用底盘时启用「仅重算在用计划」');
    await chassisBtn.props.onClick();
    await turns();
    pfTree = pfState.render(PreflightWorkspace, pfProps);
    const pfText = text(pfTree);
    assert(pfText.includes('在用计划自动带入 1 批 · 新增手选 0 批 · 本次排产共 1 批'), 'Unified triplet summary displays chassis/manual/effective counts');
    assert(pfText.includes('正式计划里正在用的批次会自动带上，不想排请用「从当前计划撤出」'), 'Batch 5: 显示在用底盘自动带入说明');
    assert.equal(nodes(pfTree).filter(node => node.props && node.props['data-pf-chassis-hint']).length, 1, 'Exactly one chassis hint banner');
    const holdSummaryEl = nodes(pfTree).find(node => node.type === PreflightControls.HoldSummary);
    assert(text(holdSummaryEl.type(holdSummaryEl.props)).includes('批次钉死保持原安排 1 道'), 'Batch 5: HoldSummary 区分批次钉死保持原安排');
    const detailsEl = nodes(pfTree).find(node => typeof node.type === 'function' && node.type.name === 'Details');
    const detailsHook = hooks();
    const detailsTree = detailsHook.render(detailsEl.type, detailsEl.props);
    const detailsText = text(detailsTree);
    assert(detailsText.includes('已开工保护 · 已阻断'), 'Row-level blocked status appends · 已阻断 when status !== blocked');
    assert(detailsText.includes('因批次钉死，保持原安排'), 'Batch 5: 明细区分批次钉死保留原因');
    assert(detailsText.includes('已开工，连续占机到 2026-10-15 11:00:00'), 'Batch 5: 明细展示在制续占文案');
    assert(detailsText.includes('已登记暂停，仅排剩余数量（4 件）'), 'Batch 5: 明细展示暂停余段数量');
    const reasonsEl = nodes(pfTree).find(node => node.type === PreflightControls.Reasons);
    const reasonsHook = hooks();
    const reasonsTree = reasonsHook.render(reasonsEl.type, reasonsEl.props);
    const jumpBtn = nodes(reasonsTree).find(node => node.props && node.props['data-pf-field-action'] === 'wip_eta_expired');
    assert(jumpBtn, 'Batch 5: 预计完工已过期阻断提供直达现场按钮');
    jumpBtn.props.onClick();
    reasonsHook.unmount();
    h.equal(navCalls.at(-1), { view: 'field', ctx: { operation_ref: opRef, return_to: { view: 'run', context: { ...input, batch_refs: [] } } } });
    pfState.unmount();

    // 3) 深链带入已在用底盘批次：从手选草稿扣除该底盘批，同时照常自动触发有效预检。
    {
      const deepState = hooks();
      route = request => request.path.endsWith('/preferences')
        ? preferences(input, writeToken, [chassisRef])
        : b5Response(request.body);
      requests.length = 0;
      deepState.render(PreflightWorkspace, { initialContext: { entity_ref: chassisRef }, renderRunPanel: noRunPanel });
      deepState.flush(); await turns();
      const deepTree = deepState.render(PreflightWorkspace, { initialContext: { entity_ref: chassisRef }, renderRunPanel: noRunPanel });
      assert.deepStrictEqual(requests.map(r => r.path), ['/api/workbench/v1/scheduling/preferences', '/api/workbench/v1/scheduling/preflight']);
      h.equal(requests[1].body.batch_refs, [], 'Deep-link for an active chassis batch strips it from manual batch_refs');
      assert(text(deepTree).includes('在用计划自动带入 1 批 · 新增手选 0 批 · 本次排产共 1 批'));
      deepState.unmount();
    }

    // 4) 端到端 RunWorkspace：在用底盘 + 手选增补在确认窗内改预算时，/preflight 请求只回传纯手选 selected_batch_refs，绝不把底盘并集污染进手选。
    {
      const manualOnly = { ...input, batch_refs: [other] };
      const tripletFlow = await confirmationFlow({ savedInput: manualOnly, chassis: [chassisRef], openConfirmation: true });
      const conf = tripletFlow.confirmation();
      assert(conf, 'Explicit click opens Confirmation');
      const confTree = hooks().render(() => RunJobControls.Confirmation(conf.props));
      const scopeEl = nodes(confTree).find(node => typeof node.type === 'function' && node.type.name === 'Scope');
      const scopeText = text(scopeEl.type(scopeEl.props));
      assert(scopeText.includes('在用计划自动带入 1 批 · 新增手选 1 批'), 'Confirmation Scope displays active chassis and manual counts');
      assert(text(confTree).includes('本次排产批次'));
      await conf.props.onTierChange('deep');
      await tripletFlow.settle();
      const budgetPreflight = requests.filter(r => r.path.endsWith('/preflight')).at(-1);
      h.equal(budgetPreflight.body.batch_refs, [other], 'recheckTier sends frozen selected_batch_refs ([other]), never effective union ([chassisRef, other])');
      assert.equal(budgetPreflight.body.search_depth_tier, 'deep');
      tripletFlow.stop();
    }

    // 5) 撤出批次后 SPA 历史/侧栏恢复（resumed=true）不复活已撤出批次且保留 return_to；显式 return_to.context（resumed=false）保留当次草稿。
    {
      const withdrawnRef = h.reference(92), keptRef = h.reference(93);
      batchIds.set(withdrawnRef, 'B-WITHDRAWN').set(keptRef, 'B-KEPT');
      const returnEnv = { view: 'batches', context: { entity_ref: keptRef } };
      const staleHistoryDraft = { ...input, batch_refs: [withdrawnRef, keptRef], return_to: returnEnv };
      const prunedServerInput = { ...input, batch_refs: [keptRef] };
      route = request => request.path.endsWith('/preferences')
        ? preferences(prunedServerInput, writeToken, [])
        : checked(request.body);
      requests.length = 0;
      const resumedHost = hooks();
      resumedHost.render(PreflightWorkspace, { initialContext: staleHistoryDraft, resumed: true, renderRunPanel: noRunPanel });
      resumedHost.flush(); await turns();
      resumedHost.render(PreflightWorkspace, { initialContext: staleHistoryDraft, resumed: true, renderRunPanel: noRunPanel });
      h.equal(requests.filter(r => r.path.endsWith('/preflight')).at(-1).body.batch_refs, [keptRef], 'resumed=true adopts pruned server input and does not resurrect withdrawn batch');
      assert.strictEqual(remembered.return_to, returnEnv, 'resumed=true preserves return_to chain');
      resumedHost.unmount();

      // 显式 return_to.context（resumed=false）：保留当次编辑草稿。
      requests.length = 0;
      const explicitHost = hooks();
      explicitHost.render(PreflightWorkspace, { initialContext: staleHistoryDraft, resumed: false, renderRunPanel: noRunPanel });
      explicitHost.flush(); await turns();
      h.equal(requests.filter(r => r.path.endsWith('/preflight')).at(-1).body.batch_refs, [withdrawnRef, keptRef].sort(), 'resumed=false preserves explicit draft context');
      explicitHost.unmount();
    }

    // 6) 底盘换代（另一标签页将手选批 manualB2/manualB3 纳入正式计划）：确认窗内首次改预算同步剥离父页手选并更新三数摘要，连续第二次、第三次改预算均畅通无阻。
    {
      const manualB2 = h.reference(94), manualB3 = h.reference(95);
      batchIds.set(manualB2, 'B-MANUAL-2').set(manualB3, 'B-MANUAL-3');
      const startManual = { ...input, batch_refs: [manualB2, manualB3] };
      let liveChassis = [chassisRef];
      const flowHost = hooks(), childHost = hooks(), stableCtx = {}, checks = new Map();
      let latestPanel = null, latestPanelTree = null;
      const syncFlow = () => {
        const tree = flowHost.render(PreflightWorkspace, {
          initialContext: stableCtx,
          renderRunPanel: (data, continuation) => {
            latestPanel = { preflight: data, preflightOwner: continuation.confirmationOwner, onRecheck: continuation.onRecheck, onNavigate() {} };
            return null;
          },
        });
        flowHost.flush();
        if (latestPanel) {
          latestPanelTree = childHost.render(RunJobPanel, latestPanel);
          childHost.flush();
        }
        return tree;
      };
      route = request => {
        if (request.path.endsWith('/preferences')) return preferences(startManual, writeToken, liveChassis);
        if (request.path.endsWith('/preflight')) {
          const chassisSet = new Set(liveChassis);
          const remainingManual = request.body.batch_refs.filter(r => !chassisSet.has(r));
          const res = budgetChecked({ ...request.body, batch_refs: remainingManual }, request.body.search_depth_tier, liveChassis);
          checks.set(res.data.input_ref, res);
          return res;
        }
        if (request.path.endsWith('/runs/preview')) return previewFor(checks.get(request.body.input_ref));
        throw new Error('unexpected route ' + request.path);
      };
      requests.length = 0;
      syncFlow(); await turns(); syncFlow();
      await startRunButton(latestPanelTree).props.onClick(); await turns(); syncFlow();
      // 另一标签页采纳 manualB2 进底盘 -> 第 1 次改搜索深度到深入
      liveChassis = [chassisRef, manualB2];
      let confNode = nodes(latestPanelTree).find(n => n.type === RunJobControls.Confirmation);
      assert.equal(await confNode.props.onTierChange('deep'), true, '1st budget change succeeds during chassis changeover');
      await turns();
      let parentTree = syncFlow();
      assert(text(parentTree).includes('在用计划自动带入 2 批 · 新增手选 1 批 · 本次排产共 3 批'), 'Triplet summary updates to new chassis and remaining manual count');
      // 另一标签页再采纳 manualB3 进底盘 -> 第 2 次改搜索深度到快速
      liveChassis = [chassisRef, manualB2, manualB3];
      confNode = nodes(latestPanelTree).find(n => n.type === RunJobControls.Confirmation);
      assert.equal(await confNode.props.onTierChange('fast'), true, '2nd consecutive budget change succeeds after parent manual refs synced');
      await turns();
      parentTree = syncFlow();
      assert(text(parentTree).includes('在用计划自动带入 3 批 · 新增手选 0 批 · 本次排产共 3 批'), 'Triplet summary updates to 3 chassis and 0 manual');
      // 第 3 次改搜索深度回到常规
      confNode = nodes(latestPanelTree).find(n => n.type === RunJobControls.Confirmation);
      assert.equal(await confNode.props.onTierChange('standard'), true, '3rd consecutive budget change succeeds with empty manual refs');
      await turns(); syncFlow();
      const thirdPreflight = requests.filter(r => r.path.endsWith('/preflight')).at(-1);
      h.equal(thirdPreflight.body.batch_refs, [], '3rd budget change sends pure empty manual batch_refs');
      assert.equal(thirdPreflight.body.search_depth_tier, 'standard');
      childHost.unmount(); flowHost.unmount();
    }

    // 7) 预检存在硬阻断（preflight.blockers 非空）：「核对并开始排产」直接禁用、展示首条阻断文案、降为普通 btn 且点击发 0 条 /runs/preview 请求。
    {
      const blockedPref = budgetChecked(input);
      blockedPref.data.blockers = [{ code: 'operation_blocked', message: '批次 B1 工序 10 缺少工时，无法开始排产。', operation_ref: opRef }];
      const blockedPanel = hooks();
      let previewHits = 0;
      route = request => { previewHits++; throw new Error('Must not call ' + request.path); };
      blockedPanel.render(RunJobPanel, { preflight: blockedPref.data, onNavigate() {} });
      blockedPanel.flush(); await turns();
      const blockedTree = blockedPanel.render(RunJobPanel, { preflight: blockedPref.data, onNavigate() {} });
      const btn = startRunButton(blockedTree);
      assert.equal(btn.props.reason, '批次 B1 工序 10 缺少工时，无法开始排产。', 'Hard blocker disables start button with first blocker message');
      assert.equal(btn.props.className, 'btn', 'Hard blocker demotes start button from btn primary to btn');
      await btn.props.onClick(); await turns();
      assert.equal(previewHits, 0, 'Clicking disabled start button with hard blockers sends 0 /runs/preview requests');
      blockedPanel.unmount();
    }

    // 8) A3：从批次详情「去排产」进入后，去现场处理阻断项或去批次页补资料并返回排产，顶层 return_to 链持续保留；草稿校验未过时退化为仅带 return_to，返回后仍回落已存偏好。
    {
      const upstreamReturn = { view: 'batches', context: { read_view: { scope: { page: 1 }, selected_refs: [], entity_ref: other, sort_state: null } } };
      const a3NavCalls = [];
      const a3Host = hooks();
      const a3InitCtx = { scope: { source: 'production', batch_refs: [other] }, return_to: upstreamReturn };
      const a3Props = { initialContext: a3InitCtx, onNavigate: (view, ctx) => a3NavCalls.push({ view, ctx }), renderRunPanel: noRunPanel };
      route = request => {
        if (request.path.endsWith('/preferences')) return preferences({ ...input, batch_refs: [other] }, writeToken, [chassisRef]);
        const res = b5Response(request.body);
        res.data.counts.unready_batches = 1;
        res.data.unready_batches = [{ batch_ref: other, batch_id: batchIdOf(other) }];
        return res;
      };
      a3Host.render(PreflightWorkspace, a3Props); a3Host.flush(); await turns();
      let a3Tree = a3Host.render(PreflightWorkspace, a3Props);
      const expectedRunContext = { ...input, batch_refs: [other], return_to: upstreamReturn };
      // 去现场处理阻断项：携带含上游「返回批次」的完整 runReturnTo
      const a3Reasons = nodes(a3Tree).find(node => node.type === PreflightControls.Reasons);
      const a3ReasonsHook = hooks();
      const a3FieldBtn = nodes(a3ReasonsHook.render(a3Reasons.type, a3Reasons.props)).find(node => node.props && node.props['data-pf-field-action'] === 'wip_eta_expired');
      a3FieldBtn.props.onClick();
      a3ReasonsHook.unmount();
      h.equal(a3NavCalls.at(-1), { view: 'field', ctx: { operation_ref: opRef, return_to: { view: 'run', context: expectedRunContext } } },
        'A3: onOpenField preserves upstream return_to inside runReturnTo');
      // 去批次页查看未齐套批次：共用同一 runReturnTo
      const a3UnreadyBtn = nodes(a3Tree).find(node => node.type === PreflightControls.Button && text(node) === '查看批次');
      a3UnreadyBtn.props.onClick();
      h.equal(a3NavCalls.at(-1), { view: 'batches', ctx: { entity_ref: other, batchIds: ['B2'], return_to: { view: 'run', context: expectedRunContext } } },
        'A3: navigate to batches shares identical runReturnTo preserving upstream return_to');
      // 模拟回到排产页时仅带 return_to（例如草稿非法时降级跳出再返回）：resolveContext 同样回落服务端已存偏好并保住 return_to
      a3Host.unmount();
      const returnOnlyHost = hooks();
      const returnOnlyCtx = { return_to: upstreamReturn };
      requests.length = 0;
      returnOnlyHost.render(PreflightWorkspace, { initialContext: returnOnlyCtx, onNavigate: (view, ctx) => a3NavCalls.push({ view, ctx }), renderRunPanel: noRunPanel });
      returnOnlyHost.flush(); await turns();
      returnOnlyHost.render(PreflightWorkspace, { initialContext: returnOnlyCtx, onNavigate: (view, ctx) => a3NavCalls.push({ view, ctx }), renderRunPanel: noRunPanel });
      h.equal(requests.filter(r => r.path.endsWith('/preflight')).at(-1).body.batch_refs, [other],
        'A3: initialContext with only return_to falls back to saved preferences');
      h.equal(remembered.return_to, upstreamReturn, 'A3: return-only context preserves upstream return_to on remembered snapshot');
      returnOnlyHost.unmount();
    }

    // 9) A4 + B4：另一入口撤出原底盘批次并重检后，展开态选择器以父页 chassisRefs 为唯一事实源（忽略列表行陈旧 plan_membership）可重新手选；
    //    拆批脏草稿守卫取消离开时，快捷全选不得偷改父页 chassisRefs、手选 batch_refs 或清空现有预检结果。
    {
      const WorkbenchGuards = getMod('WorkbenchGuards.js');
      const origConfirmLeave = WorkbenchGuards.confirmLeave;
      const withdrawnChassisRef = h.reference(96), extraManualRef = h.reference(97);
      batchIds.set(withdrawnChassisRef, 'B-CHASSIS-OLD').set(extraManualRef, 'B-EXTRA');
      const staleInPlanRow = {
        ...completedRow, ref: withdrawnChassisRef, business_code: 'B-CHASSIS-OLD', status: 'processing',
        plan_membership: { state: 'in_plan' },
      };
      const extraRow = { ...completedRow, ref: extraManualRef, business_code: 'B-EXTRA', status: 'pending', plan_membership: { state: 'not_in_plan' } };
      let serverChassis = [withdrawnChassisRef];
      const a4Host = hooks(), a4PickerHost = hooks();
      const a4Ctx = {};
      const a4Props = { initialContext: a4Ctx, onNavigate() {}, renderRunPanel: noRunPanel };
      route = request => {
        if (request.path.endsWith('/preferences')) {
          return request.method === 'GET' ? preferences({ ...input, batch_refs: [] }, writeToken, serverChassis) : receipt(request.body.input);
        }
        if (request.path.endsWith('/preflight')) {
          return budgetChecked(request.body, 'standard', serverChassis);
        }
        if (request.path === batchPath + 'query') {
          return envelope({ entities: [staleInPlanRow, extraRow], page: { number: 1, size: request.body.size, total: 2, pages: 1 } });
        }
        if (request.path === batchPath + 'selection') {
          return envelope({ refs: [withdrawnChassisRef, extraManualRef], count: 2 });
        }
        throw new Error('unexpected route ' + request.path);
      };
      a4Host.render(PreflightWorkspace, a4Props); a4Host.flush(); await turns();
      let a4Tree = a4Host.render(PreflightWorkspace, a4Props);
      // 展开批次选择器，此时 withdrawnChassisRef 在底盘中（勾选且禁用）
      nodes(a4Tree).find(node => node.type === PreflightControls.Button && text(node) === '选择批次').props.onClick();
      a4Tree = a4Host.render(PreflightWorkspace, a4Props); a4Host.flush();
      let pickerEl = nodes(a4Tree).find(node => node.type === PreflightBatchPicker);
      a4PickerHost.render(PreflightBatchPicker, pickerEl.props); a4PickerHost.flush(); await turns();
      let pickerTree = a4PickerHost.render(PreflightBatchPicker, pickerEl.props);
      let withdrawnBox = nodes(pickerTree).find(node => node.type === 'input' && node.props['aria-label'] === '选择 B-CHASSIS-OLD');
      assert(withdrawnBox && withdrawnBox.props.disabled && withdrawnBox.props.checked, 'A4: active chassis row starts checked and disabled');
      // 另一入口把 withdrawnChassisRef 撤出正式计划，但选择器列表行仍缓存旧 plan_membership=in_plan；用户在排产页重新检查后 chassisRefs 变为 []
      serverChassis = [];
      const recheckBtn = nodes(a4Tree).find(node => node.type === PreflightControls.Button && ['开始排产检查', '重新检查'].includes(text(node)));
      await recheckBtn.props.onClick(); await turns();
      a4Tree = a4Host.render(PreflightWorkspace, a4Props); a4Host.flush();
      pickerEl = nodes(a4Tree).find(node => node.type === PreflightBatchPicker);
      assert.deepStrictEqual(pickerEl.props.chassisRefs, [], 'A4: recheck syncs empty chassisRefs to open picker');
      pickerTree = a4PickerHost.render(PreflightBatchPicker, pickerEl.props); a4PickerHost.flush();
      withdrawnBox = nodes(pickerTree).find(node => node.type === 'input' && node.props['aria-label'] === '选择 B-CHASSIS-OLD');
      assert(withdrawnBox && !withdrawnBox.props.disabled && !withdrawnBox.props.checked,
        'A4: open picker trusts parent chassisRefs over stale row.plan_membership so withdrawn batch can be manually re-selected');
      // 重新手动勾选 withdrawnChassisRef
      await withdrawnBox.props.onChange(); await turns();
      a4Tree = a4Host.render(PreflightWorkspace, a4Props); a4Host.flush();
      assert(text(a4Tree).includes('在用计划自动带入 0 批 · 新增手选 1 批 · 本次排产共 1 批'),
        'A4: withdrawn batch can be manually selected after recheck');
      // 再跑一次检查得到结果，然后展开拆批面板并让 confirmLeave 返回 false（用户取消离开）
      await nodes(a4Tree).find(node => node.type === PreflightControls.Button && ['开始排产检查', '重新检查'].includes(text(node))).props.onClick();
      await turns();
      a4Tree = a4Host.render(PreflightWorkspace, a4Props); a4Host.flush();
      const rulesEl = nodes(a4Tree).find(node => node.type === PreflightControls.Rules);
      await rulesEl.props.onInspectMaterials();
      a4Tree = a4Host.render(PreflightWorkspace, a4Props); a4Host.flush();
      // 服务端底盘此刻被另一标签页改成 [extraManualRef]；点击快捷全选，但拆批脏守卫取消离开 -> chassisRefs 与 batch_refs 必须原封不动！
      serverChassis = [extraManualRef];
      let guardRejectCalls = 0;
      WorkbenchGuards.confirmLeave = async () => { guardRejectCalls++; return false; };
      try {
        pickerEl = nodes(a4Tree).find(node => node.type === PreflightBatchPicker);
        pickerTree = a4PickerHost.render(PreflightBatchPicker, pickerEl.props); a4PickerHost.flush();
        await nodes(pickerTree).find(node => node.type === PreflightControls.Button && text(node) === '全部可选').props.onClick();
        await turns();
        a4Tree = a4Host.render(PreflightWorkspace, a4Props); a4Host.flush();
        assert.equal(guardRejectCalls, 1, 'A4: shortcut select triggers split dirty guard confirmLeave');
        assert(text(a4Tree).includes('在用计划自动带入 0 批 · 新增手选 1 批 · 本次排产共 1 批'),
          'A4: cancelled dirty guard leaves parent chassisRefs and manual batch_refs untouched');
      } finally {
        WorkbenchGuards.confirmLeave = origConfirmLeave;
      }
      a4PickerHost.unmount();
      a4Host.unmount();
    }

    // 9b) 拆批确收：用户在拆批面板确认拆出子批后，所选里的母批换成子批，这次替换要进侧栏记忆——确收时正好解开一次侧栏锁，之后的重渲染不再解锁。
    {
      const childRef = h.reference(98), splitHost = hooks(), splitProps = { initialContext: {}, onNavigate() {}, renderRunPanel: noRunPanel };
      const realLocate = WorkbenchPageContext.usePageLocate; let unlocks = 0;
      WorkbenchPageContext.usePageLocate = () => ({ ...realLocate(), unlockSidebar() { unlocks++; } });
      route = request => request.path.endsWith('/preferences') ? request.method === 'GET' ? preferences(input) : receipt(request.body.input) : checked(request.body);
      try {
        splitHost.render(PreflightWorkspace, splitProps); splitHost.flush(); await turns();
        let splitTree = splitHost.render(PreflightWorkspace, splitProps);
        const rules = () => nodes(splitTree).find(node => node.type === PreflightControls.Rules);
        await rules().props.onInspectMaterials();
        splitTree = splitHost.render(PreflightWorkspace, splitProps); splitHost.flush();
        const panel = rules().props.materialPanel;
        assert(panel && panel.props.refs.includes(batch), '拆批面板按当前所选批次展开');
        const before = unlocks;
        panel.props.onCommitted({ entity_ref: batch, child_ref: childRef, business_code: 'B1-1' });
        assert.equal(unlocks - before, 1, '拆批确收正好解开一次侧栏锁');
        splitTree = splitHost.render(PreflightWorkspace, splitProps); splitHost.flush(); await turns();
        splitTree = splitHost.render(PreflightWorkspace, splitProps);
        const refs = rules().props.materialPanel.props.refs;
        assert(refs.includes(childRef) && !refs.includes(batch) && refs.includes(other), '确收后所选里的母批换成子批');
        assert.equal(unlocks - before, 1, '确收后的重渲染与结算不再解锁');
        h.equal([remembered.material_strategy, remembered.ready_check], [input.material_strategy, input.ready_check], '拆批只改选批次，保留用户选定的齐套规则与齐套检查');
        // 拆批命令在途：日期、规则与检查都锁住，不能卸下在途的拆批面板。
        rules().props.materialPanel.props.onActivityChange(true);
        splitTree = splitHost.render(PreflightWorkspace, splitProps);
        const locked = [...nodes(splitTree).filter(node => node.type === 'input' && node.props.type === 'date'), rules(),
          nodes(splitTree).find(node => node.type === PreflightControls.Button && ['重新检查', '开始排产检查'].includes(text(node)))];
        assert(locked.length === 4 && locked.every(node => node !== undefined && node.props.disabled === true), '拆批在途锁住日期、规则与检查');
      } finally {
        WorkbenchPageContext.usePageLocate = realLocate;
        splitHost.unmount();
      }
    }

    // 10) 分片 B2：预检归责与现场可处置目标分离、全局说明不拼伪主语/诊断码、停机文案纠偏与关闭齐套警告横幅、选批表严格 7 轨。
    {
      // 本组的 B1、B2 就是批次主数据里的那两批（batch、other），B3 只在本组出现。
      const b3Ref = h.reference(103);
      const opB1Ref = h.reference(105), opB2Ref = h.reference(106), opB3Ref = h.reference(107);
      const openCalls = [];
      const b2Data = {
        included_batches: [{ batch_ref: batch, batch_id: 'B1' }, { batch_ref: other, batch_id: 'B2' }, { batch_ref: b3Ref, batch_id: 'B3' }],
        excluded_batches: [],
        tasks: [
          { operation_code: 'B1#10', operation_ref: opB1Ref, batch_ref: batch, batch_id: 'B1', sequence: 10, label: '车削', piece_id: null },
          { operation_code: 'B2#10', operation_ref: opB2Ref, batch_ref: other, batch_id: 'B2', sequence: 10, label: '铣削', piece_id: null },
          { operation_code: 'B3#10', operation_ref: opB3Ref, batch_ref: b3Ref, batch_id: 'B3', sequence: 10, label: '钻孔', piece_id: null },
        ],
        run_blocked_reasons: [
          { code: 'schedule_not_computed', message: '尚未生成排产结果。', summary_title: '尚未生成排产结果。', subject_kind: 'global' },
          {
            code: 'locked_execution_resource_overlap',
            operation_ref: opB2Ref, operation_code: 'B2#10', batch_ref: other, batch_id: 'B2',
            message: '批次钉死保留原安排，但设备 M1 在 08:00 至 16:00 已有在制续占占用。',
            summary_title: '保留安排或在制续占与实际生产占用重叠',
            subject_kind: 'operation',
            disposition_target: { operation_ref: opB1Ref, operation_code: 'B1#10', batch_ref: batch, batch_id: 'B1' },
          },
          {
            code: 'locked_downtime_conflict',
            operation_ref: opB1Ref, operation_code: 'B1#10', batch_ref: batch, batch_id: 'B1',
            message: '这道工序正在连续占机，但设备 M1 有停机。',
            summary_title: '保留安排或在制续占与设备停机冲突',
            subject_kind: 'operation',
            disposition_target: { operation_ref: opB1Ref, operation_code: 'B1#10', batch_ref: batch, batch_id: 'B1' },
          },
        ],
        warnings: [
          { code: 'calendar_not_evaluated', message: '基础资料检查通过后，排产计算将继续核对资源和班表。', summary_title: '基础资料检查通过后，排产计算将继续核对资源和班表。', subject_kind: 'global' },
          { code: 'ready_check_disabled', message: '这次没有检查齐套状态；原来的齐套记录不变。', summary_title: '这次没有检查齐套状态；原来的齐套记录不变。', subject_kind: 'global' },
        ],
      };
      // 簇 6-A + R2-B4：pf-reasons 默认折叠期不建全量索引 Map、不挂载 .pf-reason-item 子树；单次 useMemo 归组不随展开/复渲重算组头；
      // 展开后单次建索引并完整渲染明细与处置按钮；PreflightWorkspace 换新 input_ref 自动按 key 重挂复位收起态。
      let tasksReads = 0, batchesReads = 0, reasonsReads = 0;
      const lazyB2Data = {
        get included_batches() { batchesReads++; return b2Data.included_batches; },
        get excluded_batches() { batchesReads++; return b2Data.excluded_batches; },
        get tasks() { tasksReads++; return b2Data.tasks; },
        get run_blocked_reasons() { reasonsReads++; return b2Data.run_blocked_reasons; },
        warnings: b2Data.warnings,
      };
      const b2Host = hooks();
      const b2Props = { data: lazyB2Data, onOpenField: target => openCalls.push(target) };
      let rTree = b2Host.render(PreflightControls.Reasons, b2Props);
      let rText = text(rTree);
      assert(!rText.includes('批次与工序未读取'), 'B2: global preflight notices never prepend fake missing-subject prefix');
      assert(!rText.includes('原因编号'), 'B2: diagnostic codes are not displayed as business WorkbenchReference');
      assert.equal(tasksReads, 0, '6-A: collapsed pf-reasons does not read data.tasks to build index Maps');
      assert.equal(batchesReads, 0, '6-A: collapsed pf-reasons does not read batch lists to build index Maps');
      assert.equal(reasonsReads, 1, 'R2-B4: single-pass useMemo groups reasons once on mount');
      assert.equal(nodes(rTree).filter(n => n.props && n.props.className === 'pf-reason-item').length, 0,
        '6-A: collapsed pf-reasons mounts 0 .pf-reason-item nodes');
      const globalGroup = nodes(rTree).find(n => n.props && n.props['data-reason-group'] === 'calendar_not_evaluated');
      assert(globalGroup && text(globalGroup) === '基础资料检查通过后，排产计算将继续核对资源和班表。'
        && !nodes(globalGroup).some(n => n.type === getMod('WorkbenchReferences.jsx').WorkbenchReference && n.type(n.props) !== null),
        'B2/B5: global notice renders clean message once in status without fake prefix or WorkbenchReference');
      const reasonsDetails = nodes(rTree).find(n => n.props && n.props.className === 'pf-reasons');
      assert(reasonsDetails && reasonsDetails.props.open === false && text(nodes(reasonsDetails).find(n => n.type === 'summary')) === '原因明细 · 2 项',
        'B5/6-A: collapsed pf-reasons summary counts only object-level detail items');
      const overlapGroupBtn = nodes(rTree).find(n => n.props && n.props['data-pf-field-action'] === 'locked_execution_resource_overlap');
      assert(overlapGroupBtn, 'B2: group-level field button is available before expanding details');
      overlapGroupBtn.props.onClick();
      assert.equal(openCalls.at(-1).operation_ref, opB1Ref, 'B2: group button targets live continuation B1, not pinned B2');

      // 展开 <details className="pf-reasons"> 后单次构建索引并渲染明细；展开态同票复渲不重算组头也不重建索引。
      reasonsDetails.props.onToggle({ currentTarget: { open: true } });
      rTree = b2Host.render(PreflightControls.Reasons, b2Props);
      assert.equal(reasonsReads, 1, 'R2-B4: opening pf-reasons does not re-run reason grouping or summary');
      assert.equal(tasksReads, 1, '6-A: opening pf-reasons builds task index Maps once');
      assert.equal(batchesReads, 2, '6-A: opening pf-reasons builds batch index Map once');
      rTree = b2Host.render(PreflightControls.Reasons, { data: lazyB2Data, onOpenField: target => openCalls.push(target) });
      assert.equal(reasonsReads, 1, 'R2-B4: re-render with same ticket reuses memoized headings');
      assert.equal(tasksReads, 1, '6-A: re-render while open reuses memoized task index Maps');
      assert.equal(batchesReads, 2, '6-A: re-render while open reuses memoized batch index Map');
      assert.equal(nodes(rTree).find(n => n.props && n.props.className === 'pf-reasons').props.open, true,
        'R2-B4: re-render with same ticket preserves expanded state');
      const reasonItems = nodes(rTree).filter(n => n.props && n.props.className === 'pf-reason-item');
      assert.equal(reasonItems.length, 2, 'B5: pf-reasons detail list excludes objectless global notices');
      assert(!reasonItems.some(n => ['schedule_not_computed', 'calendar_not_evaluated', 'ready_check_disabled'].includes(n.props['data-reason-code'])),
        'B5: objectless global notices are not duplicated into pf-reason-item');
      const overlapItem = reasonItems.find(n => n.props['data-reason-code'] === 'locked_execution_resource_overlap');
      assert.equal(overlapItem.props['data-operation-ref'], opB2Ref, 'B2: blamed operation_ref remains pinned B2');
      assert(text(overlapItem).includes('B2 · 10 铣削'), 'B2: blamed subject shows pinned B2');
      const overlapItemBtn = nodes(overlapItem).find(n => n.props && n.props['data-pf-field-item-action'] === 'locked_execution_resource_overlap');
      assert(overlapItemBtn && text(overlapItemBtn).includes('B1 · 10 车削'), 'B2/6-A: item button preserves cross-operation disposition_target label');
      overlapItemBtn.props.onClick();
      assert.equal(openCalls.at(-1).operation_ref, opB1Ref, 'B2: item button targets live continuation B1, not pinned B2');
      const dtBtn = nodes(rTree).find(n => n.props && n.props['data-pf-field-item-action'] === 'locked_downtime_conflict');
      assert(dtBtn, 'B2: continuation downtime blocker renders field action button');
      dtBtn.props.onClick();
      assert.equal(openCalls.at(-1).operation_ref, opB1Ref);
      b2Host.unmount();

      // 纯全局告警（无对象明细）不挂载 .pf-reasons；且通过 PreflightWorkspace 的 input_ref key 换新票后自动重挂回到折叠态。
      const globalHost = hooks();
      const switchedGlobalTree = globalHost.render(PreflightControls.Reasons, {
        data: {
          included_batches: [], excluded_batches: [], tasks: [],
          run_blocked_reasons: [{ code: 'schedule_not_computed', message: '尚未生成排产结果。', summary_title: '尚未生成排产结果。', subject_kind: 'global' }],
          warnings: [{ code: 'calendar_not_evaluated', message: '基础资料检查通过后，排产计算将继续核对资源和班表。', summary_title: '基础资料检查通过后，排产计算将继续核对资源和班表。', subject_kind: 'global' }],
        },
        onOpenField: target => openCalls.push(target),
      });
      assert(!nodes(switchedGlobalTree).some(n => n.props && n.props.className === 'pf-reasons'),
        'B5/6-A: global-only notices omit pf-reasons');
      assert(text(nodes(switchedGlobalTree).find(n => n.props && n.props['data-reason-group'] === 'calendar_not_evaluated'))
        === '基础资料检查通过后，排产计算将继续核对资源和班表。');
      globalHost.unmount();

      {
        const ticketHost = hooks();
        let ticketSeq = 0;
        // 两批里 B2 那道工序本次跳过：应答带一条按批次的「结果不能采用」提醒进原因明细；每次检查换一张新检查票。
        route = request => {
          if (request.path.endsWith('/preferences')) {
            return request.method === 'GET' ? preferences(input) : receipt(request.body.input);
          }
          const resp = checked(request.body, undefined, [], [other]);
          resp.data.input_ref = 'ticket-' + (++ticketSeq);
          return resp;
        };
        ticketHost.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel }); ticketHost.flush(); await turns();
        const ws1 = ticketHost.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
        const reasonsEl1 = nodes(ws1).find(n => n.type === PreflightControls.Reasons);
        const keyOf = el => el.key != null ? el.key : el.props && el.props.key;
        assert.equal(keyOf(reasonsEl1), 'reasons-ticket-1', 'R2-B4: PreflightWorkspace binds Reasons key to data.input_ref');
        let activeKey = null, activeReasonsHost = null;
        const renderReasonsByKey = el => {
          const k = keyOf(el);
          if (k !== activeKey) {
            if (activeReasonsHost) activeReasonsHost.unmount();
            activeKey = k;
            activeReasonsHost = hooks();
          }
          return activeReasonsHost.render(el.type, el.props);
        };
        let krTree = renderReasonsByKey(reasonsEl1);
        assert.equal(nodes(krTree).find(n => n.props && n.props.className === 'pf-reasons').props.open, false);
        nodes(krTree).find(n => n.props && n.props.className === 'pf-reasons').props.onToggle({ currentTarget: { open: true } });
        krTree = renderReasonsByKey(reasonsEl1);
        assert.equal(nodes(krTree).find(n => n.props && n.props.className === 'pf-reasons').props.open, true, '同票展开保持展开态');
        await nodes(ws1).find(n => n.type === PreflightControls.Button && text(n) === '重新检查').props.onClick();
        await turns();
        const ws2 = ticketHost.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
        const reasonsEl2 = nodes(ws2).find(n => n.type === PreflightControls.Reasons);
        assert.equal(keyOf(reasonsEl2), 'reasons-ticket-2', 'R2-B4: 重新检查换新 input_ref 更新 Reasons key');
        const krTree2 = renderReasonsByKey(reasonsEl2);
        assert.equal(nodes(krTree2).find(n => n.props && n.props.className === 'pf-reasons').props.open, false,
          'R2-B4: 换新 input_ref 后 Reasons 自动重挂回到折叠态');
        assert.equal(nodes(krTree2).filter(n => n.props && n.props.className === 'pf-reason-item').length, 0);
        if (activeReasonsHost) activeReasonsHost.unmount();
        ticketHost.unmount();
      }

      // 撞纯历史完工段 & 非在制保留安排停机（均无 disposition_target）：不渲染虚假现场处置按钮（展开明细后仍为 0）。
      const historyHost = hooks();
      const historyProps = {
        data: {
          included_batches: [{ batch_ref: other, batch_id: 'B2' }, { batch_ref: b3Ref, batch_id: 'B3' }],
          excluded_batches: [],
          tasks: [
            { operation_code: 'B2#10', operation_ref: opB2Ref, batch_ref: other, batch_id: 'B2', sequence: 10, label: '铣削', piece_id: null },
            { operation_code: 'B3#10', operation_ref: opB3Ref, batch_ref: b3Ref, batch_id: 'B3', sequence: 10, label: '钻孔', piece_id: null },
          ],
          run_blocked_reasons: [
            { code: 'locked_execution_resource_overlap', operation_ref: opB2Ref, operation_code: 'B2#10', batch_ref: other, batch_id: 'B2', message: '已有实际生产占用。', summary_title: '保留安排或在制续占与实际生产占用重叠', subject_kind: 'operation' },
            { code: 'locked_downtime_conflict', operation_ref: opB3Ref, operation_code: 'B3#10', batch_ref: b3Ref, batch_id: 'B3', message: '保留安排撞停机。', summary_title: '保留安排或在制续占与设备停机冲突', subject_kind: 'operation' },
          ],
          warnings: [],
        },
        onOpenField: target => openCalls.push(target),
      };
      let historyOnlyTree = historyHost.render(PreflightControls.Reasons, historyProps);
      nodes(historyOnlyTree).find(n => n.props && n.props.className === 'pf-reasons').props.onToggle({ currentTarget: { open: true } });
      historyOnlyTree = historyHost.render(PreflightControls.Reasons, historyProps);
      assert.equal(nodes(historyOnlyTree).filter(n => n.props && (n.props['data-pf-field-action'] || n.props['data-pf-field-item-action'])).length, 0,
        'B2: completed history overlap and held-seed downtime without disposition_target render 0 field buttons');
      historyHost.unmount();

      // P4：共用 RunPresentation.groupReasons 直接消费后端权威 summary_title + subject_kind，按永久引用去重计数，
      // 两个不同原因码各自渲染清晰分类标题，彻底消除相同泛称废话；PreflightControls 与 RunJobControls 同一口径。
      const multiHost = hooks();
      const multiRows = [
        { code: 'locked_execution_resource_overlap', operation_ref: opB2Ref, operation_code: 'B2#10', batch_ref: other, batch_id: 'B2', message: '设备 M1 在 08:00 至 16:00 已有占用。', summary_title: '保留安排或在制续占与实际生产占用重叠', subject_kind: 'operation' },
        { code: 'locked_execution_resource_overlap', operation_ref: opB3Ref, operation_code: 'B3#10', batch_ref: b3Ref, batch_id: 'B3', message: '设备 M2 在 09:00 至 17:00 已有占用。', summary_title: '保留安排或在制续占与实际生产占用重叠', subject_kind: 'operation' },
        { code: 'locked_execution_resource_overlap', operation_ref: opB3Ref, operation_code: 'B3#10', batch_ref: b3Ref, batch_id: 'B3', message: '人员 O2 在 09:00 至 17:00 已有占用。', summary_title: '保留安排或在制续占与实际生产占用重叠', subject_kind: 'operation' },
        { code: 'locked_downtime_conflict', operation_ref: opB2Ref, operation_code: 'B2#10', batch_ref: other, batch_id: 'B2', message: '设备 M1 10:00-12:00 停机。', summary_title: '保留安排或在制续占与设备停机冲突', subject_kind: 'operation' },
        { code: 'locked_downtime_conflict', operation_ref: opB3Ref, operation_code: 'B3#10', batch_ref: b3Ref, batch_id: 'B3', message: '设备 M2 13:00-15:00 停机。', summary_title: '保留安排或在制续占与设备停机冲突', subject_kind: 'operation' },
        { code: 'route_not_generated', batch_ref: batch, batch_id: 'B1', message: '这批还没有生成工艺。', summary_title: '尚未生成工艺', subject_kind: 'batch' },
      ];
      const multiProps = {
        data: {
          included_batches: [{ batch_ref: other, batch_id: 'B2' }, { batch_ref: b3Ref, batch_id: 'B3' }],
          excluded_batches: [{ batch_ref: batch, batch_id: 'B1' }],
          tasks: [
            { operation_code: 'B2#10', operation_ref: opB2Ref, batch_ref: other, batch_id: 'B2', sequence: 10, label: '铣削', piece_id: null },
            { operation_code: 'B3#10', operation_ref: opB3Ref, batch_ref: b3Ref, batch_id: 'B3', sequence: 10, label: '钻孔', piece_id: null },
          ],
          run_blocked_reasons: multiRows,
          warnings: [],
        },
        onOpenField: target => openCalls.push(target),
      };
      let multiGenericTree = multiHost.render(PreflightControls.Reasons, multiProps);
      const overlapGroup = nodes(multiGenericTree).find(n => n.props && n.props['data-reason-group'] === 'locked_execution_resource_overlap');
      const downtimeGroup = nodes(multiGenericTree).find(n => n.props && n.props['data-reason-group'] === 'locked_downtime_conflict');
      const routeGroup = nodes(multiGenericTree).find(n => n.props && n.props['data-reason-group'] === 'route_not_generated');
      assert.equal(text(overlapGroup), '2 道工序：保留安排或在制续占与实际生产占用重叠',
        'P4: operation group deduplicates by permanent operation_ref and renders authoritative summary_title');
      assert.equal(text(downtimeGroup), '2 道工序：保留安排或在制续占与设备停机冲突',
        'P4: distinct reason codes render distinct headings instead of identical generic filler');
      assert.equal(text(routeGroup), '1 批：尚未生成工艺',
        'P4: batch group renders batch count and authoritative summary_title');
      assert.notEqual(text(overlapGroup), text(downtimeGroup));
      assert(!text(multiGenericTree).includes('项待处理原因，详见下方原因明细'),
        'P4: legacy generic filler heading is completely retired');
      // P4/B4：groupReasons 只保留实际消费字段（key / code / heading / firstTarget / firstMaintenanceTarget / detailItems），退役 RunJobControls.Reasons 窄版本。
      const grouped = RunPresentation.groupReasons(multiRows);
      assert.deepStrictEqual(Object.keys(grouped[0]).sort(), ['code', 'detailItems', 'firstMaintenanceTarget', 'firstTarget', 'heading', 'key'],
        'P4/B4: groupReasons returns only consumed fields');
      assert.equal(RunJobControls.Reasons, undefined, 'P4/A7: RunJobControls.Reasons narrow copy is retired');
      assert.equal(nodes(multiGenericTree).filter(n => n.props && n.props.className === 'pf-reason-item').length, 0);
      nodes(multiGenericTree).find(n => n.props && n.props.className === 'pf-reasons').props.onToggle({ currentTarget: { open: true } });
      multiGenericTree = multiHost.render(PreflightControls.Reasons, multiProps);
      const multiItems = nodes(multiGenericTree).filter(n => n.props && n.props.className === 'pf-reason-item');
      assert.equal(multiItems.length, 6);
      assert(text(multiItems[0]).includes('08:00 至 16:00') && text(multiItems[1]).includes('09:00 至 17:00'),
        'P4: detail list preserves each distinct item message');
      multiHost.unmount();

      // P4/A7：确认弹窗与排产检查共用 PreflightControls.Reasons，不硬截断 20 组且可按需展开完整原始明细。
      const manyWarnings = multiRows.concat(Array.from({ length: 20 }, (_, idx) => ({
        code: 'extra_warning_' + idx,
        batch_ref: batch,
        batch_id: 'B1',
        message: '扩展提醒明细 #' + idx,
        summary_title: '扩展提醒分组 #' + idx,
        subject_kind: 'batch',
      })));
      const confirmHost = hooks();
      const confirmTree = confirmHost.render(RunJobControls.Confirmation, {
        preview: { input_ref: 'confirm-p4', warnings: manyWarnings },
        preflight: { ...runnable.data, input_ref: 'confirm-p4', ...multiProps.data, warnings: [] },
        effective: runnable.data.effective_config,
        batches: runnable.data.included_batches.concat(runnable.data.excluded_batches),
        operationCount: runnable.data.counts.selected_tasks,
        onTierChange: async () => true,
        onCancelRecheck() {},
        guardOwner: 'confirm-p4-guard',
        busy: false,
        submitting: false,
        unconfirmed: false,
        error: null,
        onConfirm() {},
        onReplay() {},
        onClose() {},
        onRetry() {},
      });
      const confirmReasonsEl = nodes(confirmTree).find(n => n.type === PreflightControls.Reasons);
      assert(confirmReasonsEl, 'P4/A7: Confirmation renders unified PreflightControls.Reasons');
      const confirmReasonsHost = hooks();
      let confirmReasonsTree = confirmReasonsHost.render(PreflightControls.Reasons, confirmReasonsEl.props);
      assert.equal(
        text(nodes(confirmReasonsTree).find(n => n.props && n.props['data-reason-group'] === 'locked_execution_resource_overlap')),
        '2 道工序：保留安排或在制续占与实际生产占用重叠',
        'P4/A7: Confirmation shares exact PreflightControls.Reasons grouping heading',
      );
      assert.equal(
        nodes(confirmReasonsTree).filter(n => n.props && n.props['data-reason-group']).length,
        23,
        'P4/A7: Confirmation renders all 23 reason groups without 20-group truncation',
      );
      assert(!text(confirmReasonsTree).includes('另有'), 'P4/A7: legacy 20-group truncation notice is retired');
      assert.equal(nodes(confirmReasonsTree).filter(n => n.props && n.props.className === 'pf-reason-item').length, 0);
      nodes(confirmReasonsTree).find(n => n.props && n.props.className === 'pf-reasons').props.onToggle({ currentTarget: { open: true } });
      confirmReasonsTree = confirmReasonsHost.render(PreflightControls.Reasons, confirmReasonsEl.props);
      const confirmItems = nodes(confirmReasonsTree).filter(n => n.props && n.props.className === 'pf-reason-item');
      assert.equal(confirmItems.length, manyWarnings.length, 'P4/A7: Confirmation expands full raw warning details on demand');
      assert(text(confirmItems[0]).includes('B2 · 10 铣削') && text(confirmItems[0]).includes('08:00 至 16:00'));
      assert(text(confirmItems.at(-1)).includes('扩展提醒明细 #19'));
      confirmReasonsHost.unmount();
      confirmHost.unmount();

      // Bug 3：预检“班表与产能”按检查前后区分停机时态；关闭齐套检查渲染醒目且不越权的 .pf-alert 警告横幅。
      const wsHost = hooks();
      const uncheckedSaved = { ...input, ready_check: false, material_strategy: 'strict', batch_refs: [] };
      route = request => request.path.endsWith('/preferences')
        ? (request.method === 'GET' ? preferences(uncheckedSaved, writeToken, []) : receipt(request.body.input))
        : checked(request.body);
      wsHost.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel }); wsHost.flush(); await turns();
      const wsTree = wsHost.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
      assert(text(wsTree).includes('检查排产时会核对保留安排与在制续占停机；全量班表与产能留到计算阶段排入，可到「工作日历」核对。'),
        'B2: PreflightWorkspace uses future tense before check runs');
      assert(!text(wsTree).includes('保留安排与在制续占已核对停机') && !text(wsTree).includes('已对通过前置检查的保留安排与在制续占核对停机'), 'B2: pre-check copy does not claim downtime was already checked');
      assert(!text(wsTree).includes('本次不检查。夜班、停机和产能是否够用'), 'B2: stale false no-downtime-check copy removed');
      const offRulesEl = nodes(wsTree).find(n => n.type === PreflightControls.Rules);
      const offRulesTree = hooks().render(() => PreflightControls.Rules(offRulesEl.props));
      const readyWarn = nodes(offRulesTree).find(n => n.props && n.props['data-pf-ready-check-warning']);
      assert(readyWarn && readyWarn.props.className === 'pf-alert' && readyWarn.props.role === 'alert',
        'B2: ready_check=false renders prominent pf-alert warning banner');
      assert.equal(text(readyWarn), '已关闭齐套检查：本次排产跳过物料到料与齐套限制；能否排入仍取决于工艺、资源等其他排产条件。',
        'B2: ready_check=false warning accurately scopes skipped material check without claiming unconditional scheduling');
      assert(!nodes(offRulesTree).some(n => n.props && n.props.className === 'pf-material-disabled'),
        'B2: muted pf-material-disabled paragraph replaced by warning banner');
      await nodes(wsTree).find(n => n.type === PreflightControls.Button && text(n) === '开始排产检查').props.onClick();
      await turns();
      const wsCheckedTree = wsHost.render(PreflightWorkspace, { initialContext: {}, renderRunPanel: noRunPanel });
      assert(text(wsCheckedTree).includes('已对通过前置检查的保留安排与在制续占核对停机；全量班表与产能留到计算阶段排入，可到「工作日历」核对。'),
        'B2: PreflightWorkspace switches to past tense after check produces counts');
      assert(!text(wsCheckedTree).includes('检查排产时会核对保留安排与在制续占停机'),
        'B2: post-check copy no longer shows pre-check future tense');
      wsHost.unmount();

      // Bug 4：PreflightBatchPicker 无论是否有 自动带入 / 已钉死 徽章，.pf-picker-row 恒定严格 7 个直接子元素。
      const pickerHost = hooks();
      const plainRef = h.reference(111), autoRef = h.reference(112), pinnedRef = h.reference(113), bothRef = h.reference(114);
      const fourRows = [
        { ...completedRow, ref: plainRef, business_code: 'B-PLAIN', status: 'pending', pinned: false },
        { ...completedRow, ref: autoRef, business_code: 'B-AUTO', status: 'processing', pinned: false },
        { ...completedRow, ref: pinnedRef, business_code: 'B-PINNED', status: 'pending', pinned: true },
        { ...completedRow, ref: bothRef, business_code: 'B-BOTH', status: 'processing', pinned: true },
      ];
      route = request => {
        if (request.path === batchPath + 'query') return envelope({ entities: fourRows, page: { number: 1, size: request.body.size, total: 4, pages: 1 } });
        throw new Error('unexpected route ' + request.path);
      };
      const pickerProps = { selected: [], onChange() {}, disabled: false, startDate: input.start_date, knownCodes: new Map(), onRememberCodes() {}, chassisRefs: [autoRef, bothRef] };
      pickerHost.render(PreflightBatchPicker, pickerProps); pickerHost.flush(); await turns();
      const pickerTree = pickerHost.render(PreflightBatchPicker, pickerProps);
      const pickerFrame = nodes(pickerTree).find(n => n.props && typeof n.props.className === 'string' && n.props.className.split(/\s+/).includes('pf-picker-list'));
      assert(pickerFrame && pickerFrame.props.className.split(/\s+/).includes('wb-table-frame')
        && pickerFrame.props.role === 'region' && pickerFrame.props['aria-label'] === '可选排产批次列表' && pickerFrame.props.tabIndex === 0,
        'B5: PreflightBatchPicker list mounts unified wb-table-frame scroll region with keyboard reachability');
      const runCss = fs.readFileSync(path.join(root, 'frontend/workbench/app/styles/34-run.css'), 'utf8');
      const pickerRuleMatch = /\.preflight-workspace\s+\.pf-picker-list\.wb-table-frame\s*\{([^}]*)\}/.exec(runCss);
      assert(pickerRuleMatch, 'R2-B4: 34-run.css defines .preflight-workspace .pf-picker-list.wb-table-frame');
      assert(/overscroll-behavior-y\s*:\s*auto\b/.test(pickerRuleMatch[1]),
        'R2-B4: .pf-picker-list sets overscroll-behavior-y: auto so vertical scroll chains out to page');
      assert(!/(?:^|;|\s)max-height\s*:/.test(pickerRuleMatch[1]),
        'R2-B4: .pf-picker-list uses --wb-table-max-height without duplicating max-height');
      const pickerRowMatch = /\.preflight-workspace\s+\.pf-picker-row\s*\{([^}]*)\}/.exec(runCss);
      assert(pickerRowMatch, 'P7: 34-run.css defines .preflight-workspace .pf-picker-row');
      assert(!/\bmin-width\s*:\s*800px\b/.test(pickerRowMatch[1]) && !/(?:^|;|\s)min-width\s*:/.test(pickerRowMatch[1]),
        'P7: .pf-picker-row removes hardcoded min-width: 800px so 1100px viewports never clip right columns');
      const narrowPickerMatch = /@media\s*\(\s*max-width\s*:\s*1200px\s*\)\s*\{([\s\S]*?\.pf-picker-status[^}]*\}[\s\S]*?)\}/.exec(runCss);
      assert(narrowPickerMatch && /grid-row\s*:\s*2\b/.test(narrowPickerMatch[1]),
        'P7: <=1200px media query moves due/priority/status onto a readable second row');
      const pickerRows = nodes(pickerTree).filter(n => n.props && n.props.className === 'pf-picker-row');
      assert.equal(pickerRows.length, 4);
      for (const rowNode of pickerRows) {
        const directChildren = (Array.isArray(rowNode.props.children) ? rowNode.props.children : [rowNode.props.children]).filter(c => c !== null && c !== undefined && c !== false);
        assert.equal(directChildren.length, 7, 'B2: .pf-picker-row must always have exactly 7 direct children');
        assert.equal(directChildren[1].props.className, 'pf-picker-code', 'B2: 2nd grid track wraps batch code and pills');
        assert.equal(directChildren[2].props.className, 'pf-picker-part', 'P7: 3rd cell has pf-picker-part class');
        assert.equal(directChildren[3].props.className, 'pf-picker-ops', 'P7: 4th cell has pf-picker-ops class');
        assert.equal(directChildren[5].props.className, 'pf-picker-priority', 'P7: 6th cell has pf-picker-priority class');
        assert.equal(directChildren[6].props.className, 'pf-picker-status', 'P7: 7th cell has pf-picker-status class');
      }
      const bothRow = pickerRows[3];
      const bothCell = bothRow.props.children[1];
      assert(nodes(bothCell).some(n => n.props && n.props['data-pf-chassis-badge']), 'B2: chassis badge stays inside 2nd cell');
      assert(nodes(bothCell).some(n => n.props && n.props['data-pf-pinned-badge']), 'B2: pinned badge stays inside 2nd cell');
      pickerHost.unmount();
    }
  }

  // 偏好重排链：运行配置默认快速档。从一次深入档运行「改期重排」进来（草稿是那次的归档输入加返回链，含在用计划批次与
  // 不重排时段 null），改结束日期再检查：排产偏好只记范围与规则（不带当次档位、扣掉在用计划批次、null 原样保留），这次检查
  // 仍按深入；偏好未变走快路；保存超时后同键重放仍按冻结时的深入，重放期间页面的新草稿不串进来；全新打开与侧栏回来按偏好和
  // 默认快速档；明确的返回链带回草稿档位。
  {
    const own = (value, key) => Object.prototype.hasOwnProperty.call(value, key);
    const sameInput = (left, right, message) => assert.equal(JSON.stringify(sortedKeys(left)), JSON.stringify(sortedKeys(right)), message);
    const back = { view: 'analysis', context: { source: 'run_history', history_topic: 'decision_history', decision_history_context: { query: {} } } };
    const chassis = [batch], replanInput = { ...input, search_depth_tier: 'deep' };
    const strip = value => ({ ...value, batch_refs: value.batch_refs.filter(ref => !chassis.includes(ref)) });
    let stored = { ...input, end_date: '2026-10-15', batch_refs: [other] }, savePref = null;
    const keep = request => { stored = strip(request.body.input); return receipt(stored); };
    const posted = [];
    route = request => {
      if (!request.path.endsWith('/preferences'))
        return checked(request.body, request.body.search_depth_tier === undefined ? 'fast' : request.body.search_depth_tier, chassis);
      if (request.method === 'GET') return preferences(stored, writeToken, chassis);
      posted.push(request.body);
      return savePref(request);
    };
    savePref = keep;
    const preflights = () => requests.filter(row => row.path.endsWith('/preflight')).map(row => row.body);
    const paths = () => requests.map(row => [row.method, row.path.split('/').at(-1)]);
    const open = async props => {
      const frame = hooks(); frame.render(PreflightWorkspace, props); frame.flush(); await turns(); frame.render(PreflightWorkspace, props);
      return { frame, tree: () => frame.render(PreflightWorkspace, props) };
    };
    const checkButton = tree => nodes(tree).find(node => node.type === PreflightControls.Button && ['重新检查', '开始排产检查'].includes(text(node)));
    const endInput = tree => nodes(tree).find(node => node.type === 'input' && node.props['aria-label'] === '计划结束日期');
    const replanNav = [], replanProps = { initialContext: { ...replanInput, return_to: back }, renderRunPanel: noRunPanel, onNavigate: (...args) => replanNav.push(args) };

    requests.length = 0;
    const page = await open(replanProps);
    assert.equal(preflights().length, 1);
    sameInput(preflights()[0], { ...replanInput, batch_refs: [other] }, '改期重排打开即按那次的深入档检查，草稿扣掉在用计划批次');

    endInput(page.tree()).props.onChange({ target: { value: '2026-10-20' } });
    requests.length = 0;
    await checkButton(page.tree()).props.onClick();
    h.equal(paths(), [['GET', 'preferences'], ['POST', 'preferences'], ['POST', 'preflight']]);
    const savedPreference = posted.at(-1).input, firstSaveKey = posted.at(-1).request_key;
    assert(!own(savedPreference, 'search_depth_tier'), '偏好保存载荷不带当次搜索深度');
    assert(own(savedPreference, 'hold_window') && savedPreference.hold_window === null, '不重排时段 null 原样记住');
    sameInput(savedPreference, { ...input, batch_refs: [other], end_date: '2026-10-20' }, '偏好只记范围与规则，在用计划批次已扣掉');
    sameInput(preflights().at(-1), { ...stored, search_depth_tier: 'deep' }, '服务端确认的偏好接上草稿档位，这次检查仍按深入');
    const replanRemembered = remembered;
    assert.equal(replanRemembered.search_depth_tier, 'deep'); assert.strictEqual(replanRemembered.return_to, back);

    requests.length = 0; posted.length = 0;
    await checkButton(page.tree()).props.onClick();
    h.equal(paths(), [['GET', 'preferences'], ['POST', 'preflight']], '偏好未变不写');
    assert.equal(preflights().at(-1).search_depth_tier, 'deep', '未变快路同样接上草稿档位');

    // 保存结果未知：同键重放按冻结的偏好与档位，重放期间页面输入仍锁着。
    endInput(page.tree()).props.onChange({ target: { value: '2026-10-21' } });
    savePref = () => failed('保存结果没有确认。');
    requests.length = 0;
    await checkButton(page.tree()).props.onClick();
    h.equal(paths(), [['GET', 'preferences'], ['POST', 'preferences']], '保存结果未知时不检查');
    const timedOut = posted.at(-1);
    assert.notEqual(timedOut.request_key, firstSaveKey, '第二次独立保存换新的意图键');
    let release;
    savePref = request => new Promise(resolve => { release = () => resolve(keep(request)); });
    requests.length = 0;
    const replaying = nodes(page.tree()).find(node => node.type === PreflightControls.Button && text(node) === '重试核对上次结果').props.onClick();
    await turns();
    h.equal(posted.at(-1), timedOut, '未决重放严格复用原请求键、原写入令牌与原载荷');
    assert.equal(endInput(page.tree()).props.disabled, true, '重放期间页面草稿不能改');
    release(); await replaying; await turns();
    h.equal(paths(), [['POST', 'preferences'], ['POST', 'preflight']]);
    sameInput(preflights().at(-1), { ...input, batch_refs: [other], end_date: '2026-10-21', search_depth_tier: 'deep' }, '重放后检查仍按冻结时的原档位（深入）');

    // 明确的返回链带回这次草稿与它的档位。
    nodes(page.tree()).find(node => node.type === PreflightControls.Reasons).props.onOpenField({ operation_ref: h.reference(77) });
    const returnContext = replanNav.at(-1)[1].return_to.context;
    assert.equal(returnContext.search_depth_tier, 'deep'); assert.strictEqual(returnContext.return_to, back);
    page.frame.unmount();
    requests.length = 0;
    const returned = await open({ initialContext: returnContext, renderRunPanel: noRunPanel });
    assert.equal(preflights().at(-1).search_depth_tier, 'deep', '明确返回链保留草稿档位');
    returned.frame.unmount();

    // 全新打开：读回的偏好不带档位，检查按运行配置的默认档。
    requests.length = 0;
    const fresh = await open({ initialContext: {}, renderRunPanel: noRunPanel });
    h.equal(paths(), [['GET', 'preferences'], ['POST', 'preflight']]);
    assert(!own(preflights().at(-1), 'search_depth_tier'), '全新打开不带当次档位');
    sameInput(preflights().at(-1), stored);
    fresh.frame.unmount();

    // 侧栏记忆按受控导航声明投影（真实 WorkbenchNavigation.sidebarProjection）：留下范围与规则，当次档位与返回链都不进侧栏，侧栏回来不带档位。
    const sidebarContext = WorkbenchNavigation.sidebarProjection({ navigation_rules: JSON.parse(process.env.WORKBENCH_NAVIGATION_RULES) }, 'run', replanRemembered).kept;
    sameInput(sidebarContext, { ...input, batch_refs: [other], end_date: '2026-10-20' }, '侧栏记忆保留这次的排产范围与规则');
    assert(!own(sidebarContext, 'search_depth_tier') && !own(sidebarContext, 'return_to'), '当次档位与返回链不进侧栏记忆');
    requests.length = 0;
    const resumed = await open({ initialContext: sidebarContext, resumed: true, renderRunPanel: noRunPanel });
    assert(!own(preflights().at(-1), 'search_depth_tier'), '侧栏回来按偏好与默认档位');
    resumed.frame.unmount();
  }

  // 首读偏好失败：首读落定前（还没读到服务端默认日期范围）范围、规则、快捷周期、检查与范围重置一律不可操作，不发保存也不检查；
  // 「刷新排产偏好」按同一套初始化流程重读，读回后按原导航范围初始化并照常保存、检查。
  {
    const control = (tree, label) => nodes(tree).find(node => node.type === PreflightControls.Button && text(node) === label);
    const field = (tree, label) => nodes(tree).find(node => node.type === 'input' && node.props['aria-label'] === label);
    const steps = () => requests.map(row => [row.method, row.path.split('/').at(-1)]);
    const narrowed = C.initialState({ ...input, batch_refs: [other] }).value;
    for (const context of [{ scope: { source: 'production', batch_refs: [other] } }, { ...narrowed },
      { start_date: input.start_date, end_date: input.end_date, entity_ref: 'x' }]) {
      const label = JSON.stringify(context), invalid = context.entity_ref !== undefined;
      let preferenceReads = 0;
      route = request => {
        if (!request.path.endsWith('/preferences')) return checked(request.body);
        if (request.method === 'POST') return receipt(request.body.input);
        return ++preferenceReads === 1 ? failed('排产偏好暂时没读出来。') : preferences(input);
      };
      requests.length = 0;
      const state = hooks(), props = { initialContext: context, renderRunPanel: noRunPanel };
      state.render(PreflightWorkspace, props); state.flush(); await turns();
      let tree = state.render(PreflightWorkspace, props);
      h.equal(steps(), [['GET', 'preferences']]);
      assert(nodes(tree).some(node => node.type === PreflightControls.ErrorBox && node.props.error), '首读失败显示原因：' + label);
      const locked = [control(tree, '开始排产检查'), control(tree, '选择批次'), field(tree, '计划开始日期'), field(tree, '计划结束日期'),
        nodes(tree).find(node => node.type === PreflightControls.Rules), ...nodes(tree).filter(node => node.props && node.props['data-pf-window-preset']),
        ...(invalid ? [control(tree, '重新选择范围')] : [])];
      assert.equal(locked.length, 5 + C.QUICK_WINDOW_PRESETS.length + (invalid ? 1 : 0));
      assert(locked.every(node => node !== undefined && node.props.disabled === true), '首读落定前范围、规则、快捷周期、检查与范围重置都不可操作：' + label);
      const reread = control(tree, '刷新排产偏好');
      assert(reread, '首读失败给出「刷新排产偏好」：' + label);
      reread.props.onClick();
      state.render(PreflightWorkspace, props); state.flush(); await turns();
      tree = state.render(PreflightWorkspace, props);
      assert.equal(control(tree, '刷新排产偏好'), undefined, '首读落定后不再给重读入口：' + label);
      if (invalid) {
        h.equal(steps(), [['GET', 'preferences'], ['GET', 'preferences']]);
        control(tree, '重新选择范围').props.onClick();
        const rules = nodes(state.render(PreflightWorkspace, props)).find(node => node.type === PreflightControls.Rules);
        h.equal([rules.props.value.start_date, rules.props.value.end_date], [serverDefaultWindow.start_date, serverDefaultWindow.end_date]);
      } else {
        h.equal(steps(), [['GET', 'preferences'], ['GET', 'preferences'], ['POST', 'preflight']]);
        h.equal(sortedKeys(requests[2].body), sortedKeys(narrowed));
        const recheck = control(tree, '重新检查');
        assert(recheck.props.disabled === false && field(tree, '计划结束日期').props.disabled === false, '首读落定后可编辑、可检查：' + label);
        requests.length = 0; await recheck.props.onClick();
        h.equal(steps(), [['GET', 'preferences'], ['POST', 'preferences'], ['POST', 'preflight']]);
        h.equal(sortedKeys(requests[2].body), sortedKeys(narrowed));
      }
      state.unmount();
    }
  }

  // 确认窗主动改档：改期重排带深入档进来，确认窗改成快速并核对成功（手选批次不变，只有档位变）就随同一次发布写进草稿，
  // 关窗改结束日期重新检查与经返回链回来都按快速；没指定档位的草稿点「重新核对」只按这份检查的档位重做，不把默认档写进草稿。
  {
    const back = { view: 'analysis', context: { source: 'run_history', history_topic: 'decision_history', decision_history_context: { query: {} } } };
    const preflightBodies = () => requests.filter(row => row.path.endsWith('/preflight')).map(row => row.body);
    const field = (tree, label) => nodes(tree).find(node => node.type === 'input' && node.props['aria-label'] === label);
    async function editAndCheck(flow, endDate) {
      field(flow.parent(), '计划结束日期').props.onChange({ target: { value: endDate } }); await flow.settle();
      const flowRoute = route;
      route = request => request.method === 'POST' && request.path.endsWith('/preferences') ? receipt(request.body.input) : flowRoute(request);
      requests.length = 0;
      await nodes(flow.parent()).find(node => node.type === PreflightControls.Button && text(node) === '开始排产检查').props.onClick(); await flow.settle();
      route = flowRoute;
      const saved = requests.find(row => row.method === 'POST' && row.path.endsWith('/preferences'));
      assert(saved && !('search_depth_tier' in saved.body.input), '长期偏好保存不带当次档位');
      return preflightBodies().at(-1);
    }
    function returnContextOf(flow) {
      nodes(flow.parent()).find(node => node.type === PreflightControls.Reasons).props.onOpenField({ operation_ref: h.reference(78) });
      return flow.navigations.at(-1)[1].return_to.context;
    }

    const replan = await confirmationFlow({ context: { ...input, search_depth_tier: 'deep', return_to: back } });
    assert.equal(replan.confirmation().props.preflight.run_options.search_depth_tier, 'deep', '改期重排按那次的深入档检查');
    const draftRefs = remembered.batch_refs;
    assert.equal(await replan.confirmation().props.onTierChange('fast'), true); await replan.settle();
    assert.equal(replan.confirmation().props.preview.run_options.search_depth_tier, 'fast');
    h.equal(preflightBodies().at(-1).batch_refs, draftRefs, '改档重检的手选批次就是草稿的手选批次');
    h.equal(remembered.batch_refs, draftRefs, '手选批次没变');
    assert.equal(remembered.search_depth_tier, 'fast', '主动改档随核对结果写进草稿');
    assert.strictEqual(remembered.return_to, back);
    await replan.confirmation().props.onClose(); await replan.settle();
    assert(!replan.confirmation());
    const replanCheck = await editAndCheck(replan, '2026-10-20');
    h.equal([replanCheck.end_date, replanCheck.search_depth_tier], ['2026-10-20', 'fast'], '关窗改结束日期重新检查按主动改的快速档');
    const replanReturn = returnContextOf(replan);
    assert.equal(replanReturn.search_depth_tier, 'fast'); assert.strictEqual(replanReturn.return_to, back);
    replan.stop();
    const returned = await confirmationFlow({ context: replanReturn, openConfirmation: false });
    assert.equal(preflightBodies().at(-1).search_depth_tier, 'fast', '经返回链回来仍按快速档检查');
    returned.stop();

    const plain = await confirmationFlow({});
    assert(!('search_depth_tier' in remembered), '全新进入的草稿不带档位');
    const plainRoute = route;
    route = request => request.path.endsWith('/runs/preview') ? new Answer({ ok: false, committed: false, error: { code: 'snapshot_stale',
      message: '排产检查之后数据有变化，请重新核对。', fields: [], retryable: false, request_ref: '1'.repeat(32) } }, 409) : plainRoute(request);
    assert.equal(await plain.confirmation().props.onTierChange('deep'), false); await plain.settle();
    route = plainRoute;
    const withdrawn = plain.confirmation();
    assert(withdrawn && withdrawn.props.preview === null, '核对被明确拒绝撤下旧预览，确认窗留着');
    const modal = hooks(), modalTree = modal.render(RunJobControls.Confirmation, withdrawn.props); modal.flush();
    const retry = nodes(modalTree.props.footer).find(node => node.type === RunJobControls.Button && text(node) === '重新核对');
    assert(retry, '撤下预览后给出「重新核对」');
    await retry.props.onClick(); await plain.settle(); modal.unmount();
    assert.equal(plain.confirmation().props.preview.run_options.search_depth_tier, 'standard', '「重新核对」按这份检查的档位重做');
    assert(!('search_depth_tier' in remembered), '「重新核对」不把默认档写进草稿');
    await plain.confirmation().props.onClose(); await plain.settle();
    assert(!('search_depth_tier' in await editAndCheck(plain, '2026-10-20')), '之后改日期重新检查仍按默认档');
    assert(!('search_depth_tier' in returnContextOf(plain)), '返回链也不带档位');
    plain.stop();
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

  // ReadRun 虚拟时钟：挂真实 RunWorkspace/ReadRun，受控虚拟时钟与可控异步 GET 替身逐条核对真实 GET 的发起时刻。
  {
    const before = { Date: w.Date, setTimeout: w.setTimeout, clearTimeout: w.clearTimeout,
      addEventListener: w.document.addEventListener, removeEventListener: w.document.removeEventListener };
    let now = 0, timerSeq = 0;
    const timers = new Map(), listeners = new Set();
    w.Date = class VirtualDate extends before.Date { static now() { return now; } };
    w.setTimeout = (fn, ms) => { timers.set(++timerSeq, { at: now + Math.max(0, ms || 0), fn }); return timerSeq; };
    w.clearTimeout = id => { timers.delete(id); };
    w.document.addEventListener = (type, fn) => { if (type === 'visibilitychange') listeners.add(fn); };
    w.document.removeEventListener = (type, fn) => { if (type === 'visibilitychange') listeners.delete(fn); };
    const setHidden = hidden => { w.document.hidden = hidden; for (const fn of Array.from(listeners)) fn(); };
    async function advanceTo(target) {
      for (;;) {
        let due = null;
        for (const entry of timers) if (entry[1].at <= target && (due === null || entry[1].at < due[1].at)) due = entry;
        if (due === null) break;
        timers.delete(due[0]); now = due[1].at; due[1].fn(); await turns();
      }
      now = target; await turns();
    }
    const pollRef = h.reference(71), runPath = '/api/workbench/v1/scheduling/runs/' + pollRef;
    const runs = {
      queued: () => ({ ...admitted, run_ref: pollRef, job_ref: pollRef }),
      running: () => ({ ...admitted, run_ref: pollRef, job_ref: pollRef, state: 'running', started_at: '2026-10-11T08:00:01' }),
      progress: () => ({ ...admitted, run_ref: pollRef, job_ref: pollRef, state: 'running', started_at: '2026-10-11T08:00:01',
        progress: { completed_decodes: 42, total_budget_decodes: 420, stage: 'profiles' } }),
      interrupted: () => ({ ...admitted, run_ref: pollRef, job_ref: pollRef, state: 'interrupted', started_at: '2026-10-11T08:00:01',
        finished_at: '2026-10-11T08:00:09', error: { code: 'run_interrupted', message: '本次排产已中断，未生成候选方案。请重新排产。' } }),
    };
    // 每次 GET 按脚本作答：hold 一直挂着等取消，fail 是 500 读取失败，其余是对应状态的运行；latency 是作答前的虚拟耗时。
    let script = [], latency = 0, inFlight = 0;
    const getsAt = [], counts = { overlapping: 0, other: 0 };
    w.fetch = async (url, options) => {
      if ((options.method || 'GET') !== 'GET' || new URL(url, w.location.href).pathname !== runPath) { counts.other++; throw new TypeError('unexpected request'); }
      if (inFlight) counts.overlapping++;
      inFlight++; getsAt.push(now);
      const kind = script.shift();
      try {
        return await new Promise((resolve, reject) => {
          options.signal.addEventListener('abort', () => reject(abortError()), { once: true });
          const settle = () => resolve(kind === 'fail' ? failed('排产记录暂时没读出来。').response : response(envelope(runs[kind](), null)));
          if (kind !== 'hold') { if (latency) w.setTimeout(settle, latency); else settle(); }
        });
      } finally { inFlight--; }
    };
    async function mountReader(steps, delay = 0) {
      now = 0; timers.clear(); listeners.clear(); getsAt.length = 0; script = steps.slice(); latency = delay; w.document.hidden = false;
      const frame = hooks(), element = RunWorkspace({ variant: 'candidate', initialContext: { run_ref: pollRef }, onNavigate() {} });
      const record = () => nodes(frame.render(element.type, element.props)).find(node => node.type === RunJobControls.Record);
      record(); frame.flush(); await turns();
      return { record, refresh: async () => { record().props.actions.props.onClick(); record(); frame.flush(); await turns(); }, unmount: () => frame.unmount() };
    }
    const gaps = () => getsAt.slice(1).map((at, index) => at - getsAt[index]);

    // 1) 连续慢成功（排队、运行中还没有进度，状态只向前走）：2→4→8→16→30→30 秒。
    let reader = await mountReader(['queued', 'queued', 'running', 'running', 'running', 'running', 'running']);
    await advanceTo(90000);
    h.equal(gaps(), [2000, 4000, 8000, 16000, 30000, 30000], '连续慢成功按 2→4→8→16→30 秒退避');
    reader.unmount();

    // 1b) 读到终态（中断）立即停止：这次读取收尾时不再排下一次，之后也不再自动读取。
    reader = await mountReader(['queued', 'running', 'interrupted', 'running']);
    await advanceTo(5999);
    h.equal(getsAt, [0, 2000]);
    assert.equal(timers.size, 1, '还没到终态时排着下一次读取');
    const [[terminalTimer, terminalRead]] = Array.from(timers);
    timers.delete(terminalTimer); now = terminalRead.at; terminalRead.fn(); await turns();
    h.equal(getsAt, [0, 2000, 6000]);
    assert.equal(reader.record().props.run.state, 'interrupted');
    assert.equal(timers.size, 0, '读到终态的这次读取收尾时不再排下一次');
    await advanceTo(180000);
    h.equal(getsAt, [0, 2000, 6000], '终态之后不再自动读取');
    reader.unmount();

    // 2) 连续有进度后首次失败：每秒一读，首次失败从 2 秒起跳。
    reader = await mountReader(['progress', 'progress', 'progress', 'fail', 'fail']);
    await advanceTo(5000);
    h.equal(gaps(), [1000, 1000, 1000, 2000], '有进度每秒一读，之后的首次失败等 2 秒');
    reader.unmount();

    // 3) 慢成功与失败来回切换：每换一类都从 2 秒起跳。
    reader = await mountReader(['queued', 'queued', 'fail', 'fail', 'queued', 'queued', 'queued']);
    await advanceTo(18000);
    h.equal(gaps(), [2000, 4000, 2000, 4000, 2000, 4000], '换类别从头退避');
    reader.unmount();

    // 4) 连续失败（每次 1 秒才失败）：最后一次等待截到首个失败请求发出后 60 秒，到点暂停，之后不再自动读取。
    reader = await mountReader(Array(8).fill('fail'), 1000);
    await advanceTo(59999);
    h.equal(getsAt, [0, 3000, 8000, 17000, 34000]);
    assert.equal(reader.record().props.retryPaused, false);
    await advanceTo(60000);
    assert.equal(reader.record().props.retryPaused, true, '35 秒失败后只等 25 秒，60 秒整暂停');
    await advanceTo(180000);
    assert.equal(getsAt.length, 5, '暂停后不再自动读取');
    reader.unmount();

    // 5a) 首次失败后切走超过 60 秒再切回：直接暂停，不发读取。
    reader = await mountReader(['fail', 'queued']);
    await advanceTo(1000); setHidden(true); assert.equal(reader.record().props.paused, true);
    await advanceTo(70000); setHidden(false); await turns();
    h.equal(getsAt, [0]); assert.equal(reader.record().props.retryPaused, true, '切回时已过 60 秒直接暂停');
    reader.unmount();

    // 5b) 未满 60 秒切回立即读取，失败链起点不变，到首个失败后 60 秒暂停；手动刷新立即读取并重新开始。
    reader = await mountReader(['fail', 'fail', 'fail', 'fail', 'fail', 'queued', 'queued']);
    await advanceTo(1000); setHidden(true);
    await advanceTo(30000); setHidden(false); await turns();
    await advanceTo(59999);
    h.equal(getsAt, [0, 30000, 32000, 36000, 44000], '切回立即读取，档位从 2 秒重来');
    assert.equal(reader.record().props.retryPaused, false);
    await advanceTo(60000);
    assert.equal(reader.record().props.retryPaused, true, '失败链起点不因切走而重算');
    await reader.refresh();
    assert.equal(reader.record().props.retryPaused, false);
    await advanceTo(62000);
    h.equal(getsAt.slice(5), [60000, 62000], '手动刷新立即读取，再按慢成功退避');
    reader.unmount();

    // 5c) 在途读取被切走取消、切回时它还没收尾：由收尾补发一次，不并发重复读取。
    reader = await mountReader(['hold', 'queued', 'queued']);
    setHidden(true); setHidden(false); await turns();
    h.equal(getsAt, [0, 0], '取消的读取收尾后补发一次');
    await advanceTo(2000);
    h.equal(getsAt, [0, 0, 2000]);
    reader.unmount();

    assert.equal(counts.overlapping, 0, '全程没有并发重复的在途读取');
    assert.equal(counts.other, 0, '全程只有本次排产的 GET，没有 POST');
    Object.assign(w, { Date: before.Date, setTimeout: before.setTimeout, clearTimeout: before.clearTimeout, fetch: routedFetch });
    Object.assign(w.document, { addEventListener: before.addEventListener, removeEventListener: before.removeEventListener, hidden: false });
  }

  // B1-Sched UX Perfection：快捷周期预设（后端单源默认 7 天窗口）、缺设备/人员一键维护跳转。
  {
    assert.equal('defaultDateWindow' in C, false, '浏览器不再暴露重复计算默认今日窗口的导出');
    const serverWindow = { start_date: '2026-09-09', end_date: '2026-09-15' };
    h.equal(
      [C.initialState(undefined, serverWindow).value.start_date, C.initialState(undefined, serverWindow).value.end_date],
      ['2026-09-09', '2026-09-15']
    );
    h.equal(
      C.QUICK_WINDOW_PRESETS.map(([key, _label, days]) => [key, C.windowEndForPreset('2026-09-09', days)]),
      [['7d', '2026-09-15'], ['1m', '2026-10-08'], ['3m', '2026-12-07'], ['6m', '2027-03-07']]
    );

    const maintCalls = [], rHost = hooks();
    const rTree = rHost.render(PreflightControls.Reasons, {
      data: {
        run_blocked_reasons: [{
          code: 'auto_assign_missing_machine_pool',
          subject_kind: 'operation',
          summary_title: '缺少支持该工种的已启用设备',
          message: '工种「粗车」没有启用设备。',
          operation_ref: h.reference(901),
          operation_code: 'B1-10',
          batch_ref: batch,
          batch_id: 'B1',
          maintenance_target: { view: 'process', source: 'production', kind: 'machine' },
        }],
        warnings: [],
      },
      onOpenMaintenance: target => maintCalls.push(target),
    });
    const maintBtn = nodes(rTree).find(n => n.props && n.props['data-pf-maintenance-action'] === 'auto_assign_missing_machine_pool');
    assert(maintBtn, 'B1-Sched: 缺设备池阻断展示一键前往设备维护按钮');
    maintBtn.props.onClick();
    h.equal(maintCalls, [{ view: 'process', source: 'production', kind: 'machine' }]);
    rHost.unmount();
  }
  return { preferences: 'read/write contracts', workspace: 'restore and save-before-check', run: 'preview-before-confirmed-accept-and-navigate',
    budget: 'effective initial tier, preflight→preview, latest owner, close/unmount isolation and three-tier choice', runtime: h.mode };
}
const root = path.join(__dirname, '../..');
// 排产日期是工厂日历日：判日、不重排时段上界和快捷日期加法在任何浏览器时区下都一样，每个时区在子进程里各跑一遍。
// Pacific/Apia 整天跳过了 2011-12-30，America/Sao_Paulo 当年在零点切换夏令时。默认 7 天起止窗口由后端交付，前端纯日历加法与时区无关。
const TIMEZONE_LIST = ['Pacific/Apia', 'Asia/Shanghai', 'America/Sao_Paulo'];
function timezoneContract() {
  class FixedDate extends Date { constructor(...args) { super(...(args.length ? args : [Date.UTC(2011, 11, 24, 22)])); } }
  const context = vm.createContext({ window: {}, Date: FixedDate });
  const tzFiles = ['WorkbenchFormat.js', 'WorkbenchDatePickerModel.js', 'PreflightContract.js'];
  for (const output of compile({ sources: tzFiles.map(name => ({ path: name, code: fs.readFileSync(path.join(root, 'frontend/workbench/app', name), 'utf8') })) }).outputs) vm.runInContext(output.code, context, { filename: output.path });
  const C = context.__wbRuntime.getModule('PreflightContract.js');
  const defaults = C.initialState(undefined, { start_date: '2011-12-25', end_date: '2011-12-31' }).value;
  for (const [start, end, max] of [['2011-12-29', '2011-12-29', '2011-12-30'], ['2011-12-30', '2011-12-30', '2011-12-31'],
    ['2018-11-03', '2018-11-03', '2018-11-04'], ['2018-11-04', '2018-11-04', '2018-11-05'], ['2024-02-28', '2024-02-29', '2024-03-01'],
    ['2023-02-28', '2023-02-28', '2023-03-01'], ['2026-04-30', '2026-04-30', '2026-05-01'], ['2026-12-31', '2026-12-31', '2027-01-01']])
    assert.equal(JSON.stringify(C.admitDraft({ ...defaults, batch_refs: ['a'.repeat(48)], start_date: start, end_date: end }).bounds), JSON.stringify({ min: start + 'T00:00:00', max: max + 'T00:00:00' }), start + ' .. ' + end);
  // 只拦日历上不存在的日期；排产日期能取的年份范围由后端校验（D6-6），前端不再镜像 1900～9999。
  for (const value of ['2023-02-29', '2026-04-31', '0000-01-01']) assert.equal(C.admitDraft({ ...defaults, batch_refs: ['a'.repeat(48)], start_date: value, end_date: value }).bounds, null, value);
  assert.deepEqual([defaults.start_date, defaults.end_date], ['2011-12-25', '2011-12-31'], 'Server-delivered default window is preserved identically across browser timezones');
  assert.equal(C.windowEndForPreset('2011-12-29', 6), '2012-01-04', 'Quick preset offset uses timezone-free calendar arithmetic');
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
    'PreflightBatchPicker.jsx', 'PreflightWorkspace.jsx', 'RunJobAPI.js', 'RunJobControls.jsx', 'RunJobPanel.jsx', 'WorkbenchNavigation.js', 'SchedulingWorkspace.jsx'];
  for (const output of compile({
    sources: files.map(name => ({ path: name, code: fs.readFileSync(path.join(root, 'frontend/workbench/app', name), 'utf8') })) }).outputs) vm.runInContext(output.code, runtime, { filename: output.path });
  return { runtime, mode: 'current-source', reference: number => number.toString(16).padStart(48, '0'), clone: value => JSON.parse(JSON.stringify(value)),
    equal: (left, right) => assert.equal(JSON.stringify(left), JSON.stringify(right)) };
}
if (process.argv[2] === '--timezone') timezoneContract();
else contract(currentSource(), assert).then(result => {
  for (const timezone of TIMEZONE_LIST) {
    const child = spawnNodeSync([__filename, '--timezone'], { env: { ...process.env, TZ: timezone } }, `Scheduling preferences (${timezone})`);
    process.stdout.write(child.stdout);
  }
  console.log(JSON.stringify({ mode: 'current-source', result }));
}).catch(error => { console.error(error.stack); process.exitCode = 1; });
