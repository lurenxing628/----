'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const root = path.resolve(__dirname, '../..'), app = path.join(root, 'frontend/workbench/app');
const { routeFetch, envelope, failure, json, file, browser, loadTransport } = require('./route_fetch.cjs');
const { createHookHost } = require('../_support/hook_host.cjs');
const { memoryStorage } = require('../_support/memory_storage.cjs');
const { commandStub } = require('../_support/command_stub.cjs');
const source = name => fs.readFileSync(path.join(app, name), 'utf8');
// 受控导航声明只有后端 navigation_metadata.NAVIGATION_RULES 一份；Python 包装（test_ui_refinement_node_contracts.py）现取后经环境变量传进来。
const navigationRules = JSON.parse(process.env.WORKBENCH_NAVIGATION_RULES);
const unavailableGraph = () => ({ state: 'unavailable', reason: 'No captured process order', scope: 'full_plan', nodes: [], critical_task_refs: [], critical_edges: [] });
function load(ctx, name, code = source(name)) {
  if (ctx.__wbRuntime) {
    ctx.__wbRuntime.setStub(name, undefined);
  }
  if (ctx.__wbStubs) {
    delete ctx.__wbStubs[name];
  }
  const output = compile({ sources: [{ path: name, code }], check_combined: false }).outputs[0].code;
  vm.runInContext(output, ctx, { filename: name });
  if (ctx.__wbStubs) delete ctx.__wbStubs;
  return ctx.__wbRuntime.getModule(name);
}
const mod = (ctx, name) => ctx.__wbRuntime.getModule(name);
function stub(ctx, stubs) {
  if (ctx.__wbRuntime) ctx.__wbRuntime.setStubs(stubs);
  else ctx.__wbStubs = Object.assign(ctx.__wbStubs || {}, stubs);
}
// 组件实例挂在共享 hook 宿主上（tests/_support/hook_host.cjs）。契约自己调用组件函数、展开它返回的浅元素：
// render(fn, identity) 里的 hook 属于 identity 那个实例，同一个宿主里可以并存多个实例；pass(fn) 是一轮渲染，
// 这一轮没再渲染到的实例卸载并执行 cleanup。instance(identity) 是挂载中的实例，卸载后为 undefined。
function hooks() {
  const host = createHookHost(), mounted = host.scope();
  return { React: { createElement: (type, props, ...children) => ({ type, props: { ...props, children } }), Fragment: 'fragment',
    createContext: value => ({ Provider: 'context-provider', _currentValue: value }),
    useContext: context => context._currentValue, ...host.hooks },
    render: (fn, identity = 'root') => mounted.render(identity, fn), pass: mounted.pass, instance: mounted.instance,
    flush: mounted.flush, unmount: mounted.unmount, scope: mounted };
}
// 计划页两层：外层 WorkspacePage 持有目录状态与分析页签，内层会话以 plan_ref 为 key。两层是同一个宿主里的两个实例，
// 内层实例身份带 key：key 一变，这一轮渲染挂上新会话，旧会话卸载并执行 effect cleanup（等同 React 按 key 重挂载）。
function planPage(ctx, Workspace) {
  const page = hooks(), mounted = page.scope; let session = null;
  return {
    render(props) {
      ctx.React = page.React;
      const element = Workspace.PlanWorkspace(props);
      return page.pass(() => {
        const workspace = mounted.enter('workspace'); session = mounted.run(workspace, () => element.type(element.props));
        const inner = mounted.enter('session#' + session.props.key), tree = mounted.run(inner, () => session.type(session.props));
        // Like React, the child's effects commit before its parent's.
        mounted.commit(inner); mounted.commit(workspace);
        return tree;
      });
    },
    flush: page.flush, unmount: page.unmount,
    get session() { return session.props; }, get inner() { return page.instance('session#' + session.props.key); }
  };
}
const turns = async () => { for (let i = 0; i < 5; i++) await Promise.resolve(); };
// Contexts that write or read through APSWorkbenchTransport load it the way the bundle does: WorkbenchTerms, then transport,
// with a fetch that fails loudly unless a section installs routes of its own.
function withTransport(context, routes = {}) {
  load(context, 'WorkbenchTerms.js'); const fetch = routeFetch(routes); browser(context, fetch); loadTransport(context); return fetch;
}
// fetch 级桩的应答要经 Response.json() 解析，过几轮 macrotask 才落到组件状态。
const answered = async () => { for (let i = 0; i < 3; i++) await new Promise(resolve => setImmediate(resolve)); };
async function main() {
  // Ordinary GET hooks keep cancellation and identity boundaries in the existing owner.
  const queryHooks = hooks(), queryContext = vm.createContext({ window: {}, React: queryHooks.React, AbortController, DOMException });
  const Query = load(queryContext, 'shared/session/query.js');
  let first, second, oldSignal;
  const read = (id, load, enabled = true) => queryHooks.render(() => Query.useQuery(load, [id], { enabled }));
  read('old', signal => { oldSignal = signal; return new Promise(resolve => { first = resolve; }); }); queryHooks.flush(); await turns();
  assert.equal(read('new', () => new Promise(resolve => { second = resolve; })).result, null); queryHooks.flush(); await turns();
  assert.equal(oldSignal.aborted, true); first('stale'); await turns();
  assert.equal(read('new', () => {}).result, null); second('current'); await turns(); assert.equal(read('new', () => {}).result, 'current');
  let reopenLoads = 0;
  assert.equal(read('new', () => { reopenLoads++; }, false).result, 'current'); queryHooks.flush(); await turns();
  assert.equal(read('new', () => { reopenLoads++; }, true).result, 'current'); queryHooks.flush(); await turns();
  assert.equal(reopenLoads, 0, 'Showing the same successful data identity uses the retained result');
  let waitingSignal, queuedLoads = 0;
  const outcomes = [], observe = promise => promise.then(() => outcomes.push('resolved'), error => outcomes.push(error.name));
  const inFlight = observe(read('new', () => {}).reloadAndWait(signal => { waitingSignal = signal; return new Promise(() => {}); }));
  read('new', () => {}); queryHooks.flush(); await turns();
  const replaced = observe(read('new', () => {}).reloadAndWait(() => { queuedLoads++; }));
  const queued = observe(read('new', () => {}).reloadAndWait(() => { queuedLoads++; }));
  // No next render/effect commit: the last request is still queued at unmount.
  queryHooks.unmount(); await turns();
  assert.deepEqual(outcomes, ['AbortError', 'AbortError', 'AbortError']);
  await Promise.all([inFlight, replaced, queued]);
  assert.equal(waitingSignal.aborted, true); assert.equal(queuedLoads, 0);

  // Errors can retry after reopening; a hidden new snapshot waits until shown.
  const retryHooks = hooks(), retryContext = vm.createContext({ window: {}, __wbStubs: { 'resource-contract.js': {} }, React: retryHooks.React, AbortController, DOMException });
  const RetrySession = load(retryContext, 'shared/session/query.js');
  let retryLoads = 0;
  const retryRead = (id, enabled = true) => retryHooks.render(() => RetrySession.useQuery(() => {
    retryLoads++; return retryLoads === 1 ? Promise.reject(new Error('read failed')) : Promise.resolve('snapshot-' + id);
  }, [id], { enabled }));
  retryRead('one'); retryHooks.flush(); await turns(); assert.equal(retryRead('one').error.message, 'read failed');
  retryRead('one', false); retryHooks.flush(); retryRead('one'); retryHooks.flush(); await turns();
  assert.equal(retryRead('one').result, 'snapshot-one'); assert.equal(retryLoads, 2);
  assert.equal(retryRead('two', false).result, null); retryHooks.flush(); await turns(); assert.equal(retryLoads, 2);
  retryRead('two'); retryHooks.flush(); await turns(); assert.equal(retryRead('two').result, 'snapshot-two'); assert.equal(retryLoads, 3);
  retryHooks.unmount();

  // Combined workspaces can issue a new parent object with the same snapshot token.
  const ownerHooks = hooks(), ownerContext = vm.createContext({ window: {}, __wbStubs: { 'resource-contract.js': {} }, React: ownerHooks.React, AbortController, DOMException });
  const OwnerSession = load(ownerContext, 'shared/session/query.js'); let owner = { meta: { snapshot_ref: 'same-token' } }, ownerLoads = 0;
  const ownerRead = (enabled = true) => ownerHooks.render(() => OwnerSession.useQuery(() => { ownerLoads++; return Promise.resolve(owner); }, [owner], { enabled }));
  ownerRead(); ownerHooks.flush(); await turns(); assert.strictEqual(ownerRead().result, owner);
  ownerRead(false); ownerHooks.flush(); ownerRead(); ownerHooks.flush(); await turns(); assert.equal(ownerLoads, 1);
  owner = { meta: { snapshot_ref: 'same-token' } }; assert.equal(ownerRead(false).result, null); ownerHooks.flush(); await turns(); assert.equal(ownerLoads, 1);
  ownerRead(); ownerHooks.flush(); await turns(); assert.strictEqual(ownerRead().result, owner); assert.equal(ownerLoads, 2);
  ownerHooks.unmount();

  // 展示保留：同一个 keep 的新一轮读取进行中 shown 给上一次结果、result 仍是 null；换 keep、读取出错、停用之后都不再保留；没传 keep 时 shown 就是 result。
  const keepHooks = hooks(), KeepSession = load(vm.createContext({ window: {}, React: keepHooks.React, AbortController, DOMException }), 'shared/session/query.js'), answers = [];
  const keepRead = (id, keep, enabled = true) => keepHooks.render(() => KeepSession.useQuery(() => new Promise((resolve, reject) => answers.push({ resolve, reject })), [id], { enabled, keep }));
  const answer = async (outcome, value) => { answers.shift()[outcome](value); await turns(); };
  keepRead('a1', 'A'); keepHooks.flush(); await turns(); await answer('resolve', 'first'); assert.equal(keepRead('a1', 'A').shown, 'first');
  let kept = keepRead('a2', 'A'); assert.equal(kept.result, null); assert.equal(kept.shown, 'first', '同键重读期间 shown 是上一次结果，result 仍是 null');
  keepHooks.flush(); await turns(); kept = keepRead('a2', 'A'); assert.equal(kept.loading, true); assert.equal(kept.result, null); assert.equal(kept.shown, 'first');
  await answer('resolve', 'second'); assert.equal(keepRead('a2', 'A').shown, 'second');
  assert.equal(keepRead('b1', 'B').shown, null, '换键后 shown 立即清空'); keepHooks.flush(); await turns(); await answer('resolve', 'third');
  assert.equal(keepRead('b1', 'B').shown, 'third'); assert.equal(keepRead('b2', 'B').shown, 'third'); keepHooks.flush(); await turns(); await answer('reject', new Error('read failed'));
  kept = keepRead('b2', 'B'); assert.equal(kept.error.message, 'read failed'); assert.equal(kept.shown, null);
  assert.equal(keepRead('b3', 'B').shown, null, '出错之后同键重读不再闪回出错前的结果'); keepHooks.flush(); await turns(); await answer('resolve', 'fourth');
  assert.equal(keepRead('b3', 'B').shown, 'fourth'); assert.equal(keepRead('b4', 'B', false).shown, null, '停用之后不再保留'); keepHooks.flush(); await turns();
  assert.equal(keepRead('b4', 'B').shown, null); keepHooks.flush(); await turns(); await answer('resolve', 'fifth'); assert.equal(keepRead('b4', 'B').shown, 'fifth');
  keepRead('c1'); keepHooks.flush(); await turns(); await answer('resolve', 'sixth'); assert.equal(keepRead('c1').shown, 'sixth');
  assert.equal(keepRead('c2').shown, null, '没传 keep 时重读期间 shown 就是 result'); keepHooks.flush(); await turns(); await answer('resolve', 'seventh');
  assert.equal(answers.length, 0); keepHooks.unmount();

  // 外协登记列表：换筛选读取期间继续显示上一次列表并标忙（保留键固定），读回后换成新筛选的列表。
  const outsourcingHooks = hooks(), outsourcingReads = [];
  const outsourcingContext = vm.createContext({ window: {}, React: outsourcingHooks.React, AbortController, DOMException, __wbStubs: {
    'OutsourcingContract.js': { read: (kind, q) => new Promise(resolve => outsourcingReads.push({ kind, q, resolve })), states: {} },
    'OutsourcingControls.jsx': { value: String, when: String, Pager: 'pager', Editor: 'editor', Target: 'target', Facts: 'facts' },
    'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues', EmptyState: 'empty' },
    'WorkbenchTerms.js': { data_as_of: String }, 'WorkbenchReferences.jsx': { WorkbenchReference: 'reference' } } });
  load(outsourcingContext, 'shared/session/query.js');
  stub(outsourcingContext, { 'OutsourcingSession.js': { useCommand: () => ({ busy: false, saved: null, storageError: null }) } });
  const OutsourcingView = load(outsourcingContext, 'OutsourcingWorkspace.jsx');
  const outsourcingNodes = node => !node || typeof node !== 'object' || !node.props ? [] : [node, ...[].concat(node.props.children).flat(Infinity).flatMap(outsourcingNodes)];
  const receiptRefs = tree => outsourcingNodes(tree).filter(node => node.props['data-outsourcing-ref']).map(node => node.props['data-outsourcing-ref']);
  const receipts = refs => ({ meta: { snapshot_ref: 'receipts', as_of: '2026-10-12T08:00:00' }, data: { page: { number: 1, size: 10, total: refs.length, pages: 1 },
    items: refs.map(ref => ({ outsourcing_ref: ref, target: { kind: 'single', batch: { business_code: 'B1', label: '批次' }, operations: [{ business_code: 'OP1' }], supplier: { label: '供应商' } },
      overdue: false, awaiting_return: true, confirmedState: 'awaiting_confirmation', sent: null, planned: null, returned: null })) } });
  const renderReceipts = () => { const tree = outsourcingHooks.render(() => OutsourcingView.Content({ onUpdated() {} })); outsourcingHooks.flush(); return tree; };
  renderReceipts(); await turns(); outsourcingReads.shift().resolve(receipts(['r-all'])); await turns();
  let receiptTree = renderReceipts(); assert.deepEqual(receiptRefs(receiptTree), ['r-all']);
  outsourcingNodes(receiptTree).find(node => node.type === 'select' && node.props['aria-label'] === '外协登记筛选').props.onChange({ target: { value: 'awaiting' } });
  receiptTree = renderReceipts(); await turns(); assert.equal(outsourcingReads.at(-1).q.status, 'awaiting');
  assert.deepEqual(receiptRefs(receiptTree), ['r-all'], '换筛选读取期间继续显示上一次的列表');
  assert.equal(outsourcingNodes(receiptTree).find(node => node.props['data-sticky-head']).props['aria-busy'], true, '读取期间列表标忙');
  outsourcingReads.shift().resolve(receipts(['r-awaiting'])); await turns();
  receiptTree = renderReceipts(); assert.deepEqual(receiptRefs(receiptTree), ['r-awaiting'], '读回后换成新筛选的列表'); outsourcingHooks.unmount();

  // R18 retains the private baseline result while its display toggle masks it.
  const baselineHooks = hooks(), baselineStubs = { 'resource-contract.js': {}, 'RunCandidateModel.js': {}, 'RunBaselineModel.js': {}, 'ResourceControls.jsx': { Button: 'button' } };
  let baselineLoads = 0; const frozenBaseline = { snapshot: 'baseline-one' };
  baselineStubs['RunBaselineAPI.js'] = { read: async () => { baselineLoads++; return frozenBaseline; } };
  const baselineContext = vm.createContext({ window: {}, __wbStubs: baselineStubs, React: baselineHooks.React, AbortController, DOMException });
  load(baselineContext, 'shared/session/query.js'); const RunBaselineControls = load(baselineContext, 'RunBaselineControls.jsx'); let baselineData = {};
  const baselineRead = () => baselineHooks.render(() => RunBaselineControls.useBaseline(baselineData, true));
  baselineRead().toggle(true); baselineRead(); baselineHooks.flush(); await turns(); assert.strictEqual(baselineRead().result, frozenBaseline);
  baselineRead().toggle(false); assert.equal(baselineRead().result, null); baselineHooks.flush();
  baselineRead().toggle(true); baselineRead(); baselineHooks.flush(); await turns(); assert.strictEqual(baselineRead().result, frozenBaseline); assert.equal(baselineLoads, 1);
  baselineRead().retry(); baselineRead(); baselineHooks.flush(); await turns(); assert.equal(baselineLoads, 2);
  baselineData = {}; assert.equal(baselineRead().result, null); baselineHooks.flush(); await turns(); assert.equal(baselineLoads, 3); baselineHooks.unmount();

  // Scrolling no longer registers controls or recomputes native step values/labels.
  const numberHooks = hooks(), listeners = {}, frames = new Map(); let frameId = 0, scans = 0, values = 0, positions = 0, observer;
  // The page holds one number input; the scan hands its Stepper the registry every mounted Stepper registers into.
  const numberInput = { parentElement: {}, closest: () => null };
  const document = { body: {}, querySelectorAll() { scans++; return [numberInput]; }, addEventListener(name, fn) { listeners[name] = fn; }, removeEventListener() {} };
  const numberContext = vm.createContext({ window: { addEventListener(name, fn) { listeners['window:' + name] = fn; }, removeEventListener() {} }, document,
    React: numberHooks.React, MutationObserver: class { constructor(fn) { observer = fn; } observe() {} disconnect() {} },
    requestAnimationFrame(fn) { const id = ++frameId; frames.set(id, fn); return id; }, cancelAnimationFrame(id) { frames.delete(id); } });
  const WorkbenchNumberControls = load(numberContext, 'WorkbenchNumberControls.jsx'); numberHooks.render(() => WorkbenchNumberControls()); numberHooks.flush();
  const stepper = [].concat(numberHooks.render(() => WorkbenchNumberControls()).props.children).flat(Infinity)[0];
  assert.strictEqual(stepper.props.input, numberInput);
  // Stand in for 100 mounted Steppers: each registers its refresh/position entry the way Stepper's layout effect does.
  const refreshers = stepper.props.refreshers, inputs = Array.from({ length: 100 }, () => ({}));
  inputs.forEach(input => refreshers.set(input, { refresh() { values++; }, position() { positions++; }, scrollDependent: false }));
  const flushFrames = () => { while (frames.size) { const [id, fn] = frames.entries().next().value; frames.delete(id); fn(); } };
  listeners.scroll({ target: { contains: () => false } }); flushFrames(); assert.equal(scans, 1); assert.equal(values, 0); assert.equal(positions, 0);
  refreshers.get(inputs[0]).scrollDependent = true; listeners.scroll({ target: document }); flushFrames(); assert.equal(positions, 1); assert.equal(values, 0);
  listeners.input({ target: inputs[7] }); assert.equal(values, 1);
  observer([{ type: 'attributes', target: { nodeType: 1, matches: () => false, closest: () => null } }]); flushFrames(); assert.equal(scans, 2); assert.equal(values, 101);

  // Run the actual App publication closure with a fake clock/history, including
  // navigation before the trailing write and immediate Back/Forward restoration.
  const appHooks = hooks(), timers = new Map(), animation = new Map(), events = new Map(), documentEvents = new Map(); let timerId = 0, animationId = 0, writes = 0, index = 0;
  const location = { href: 'http://localhost/workbench?view=reports', origin: 'http://localhost', pathname: '/workbench' },
    savedScroll = { windowTop: 80, windowLeft: 0, mainTop: 0, mainLeft: 0, containers: {} },
    entries = [{ state: { workbench: { view: 'reports', key: 0, context: { selected: 'old' }, scroll: savedScroll } }, href: location.href }];
  const setLocation = href => { const url = new URL(href, location.origin); location.href = url.href; location.pathname = url.pathname; };
  const window = { scrollX: 0, scrollY: 0, scrollTo(x, y) { this.scrollX = x; this.scrollY = y; }, dispatchEvent(event) { (events.get(event.type) || []).forEach(fn => fn(event)); },
    addEventListener(name, fn) { if (!events.has(name)) events.set(name, []); events.get(name).push(fn); }, removeEventListener() {} };
  const appStubs = {
    'BatchAPI.js': { create: () => ({}) }, 'shared/runtime/theme.js': { get: () => ({}), subscribe: () => () => {} }, 'WorkbenchDensity.js': { get: () => ({}), subscribe: () => () => {} },
    'WorkbenchGuards.js': { hasDirty: () => false, confirmLeave: async () => true }, 'WorkbenchPageContext.jsx': { Provider: 'remember' }, 'WorkbenchCaption.jsx': { Provider: 'caption' },
    'WorkbenchShell.jsx': 'shell', 'SystemLive.jsx': 'system'
  };
  const history = { scrollRestoration: 'auto', get state() { return entries[index].state; },
    replaceState(state, _, href) { writes++; setLocation(href); entries[index] = { state, href: location.href }; },
    pushState(state, _, href) { entries.splice(++index); setLocation(href); entries.push({ state, href: location.href }); },
    go(delta) { index += delta; setLocation(entries[index].href); window.dispatchEvent({ type: 'popstate' }); } };
  const appDocument = { querySelector: () => null, addEventListener(name, fn) { documentEvents.set(name, fn); }, removeEventListener() {} };
  const appContext = vm.createContext({ window, __wbStubs: appStubs, document: appDocument, history, location, React: appHooks.React, Event,
    boot: { view: 'reports', titles: { reports: '报表', field: '现场', trial: '试调', gantt: '计划' }, entry_url: '/workbench', trial_url: '/trial', navigation_rules: navigationRules }, root: { setAttribute() {} },
    WorkbenchShell: 'shell', SystemLive: 'system', URL, performance: { now: () => 0 },
    setTimeout(fn) { const id = ++timerId; timers.set(id, fn); return id; }, clearTimeout(id) { timers.delete(id); },
    requestAnimationFrame(fn) { const id = ++animationId; animation.set(id, fn); return id; }, cancelAnimationFrame(id) { animation.delete(id); } });
  const WorkbenchNavigation = load(appContext, 'WorkbenchNavigation.js');
  const helpBoot = { entry_url: '/workbench', trial_url: '/trial', help_url: '/help', titles: { analysis: '分析', reports: '报表' }, navigation_rules: navigationRules };
  const historyHelp = { view: 'analysis', context: { source: 'run_history', history_topic: 'decision_history' } };
  const decisionHelp = new URL(WorkbenchNavigation.helpUrl(helpBoot, historyHelp), location.origin);
  assert.equal(decisionHelp.searchParams.get('page'), 'analysis');
  assert.equal(decisionHelp.searchParams.get('src'), '/workbench?view=analysis');
  assert.equal(decodeURIComponent(decisionHelp.hash), '#排产记录');
  assert.equal(new URL(WorkbenchNavigation.helpUrl(helpBoot,
    { ...historyHelp, context: { source: 'run_history', history_topic: 'run_catalog' } }), location.origin).searchParams.get('page'), 'run');
  assert.equal(new URL(WorkbenchNavigation.helpUrl(helpBoot, { view: 'reports', context: {} }), location.origin).searchParams.get('page'), 'reports');
  // 可恢复状态的唯一准入：读后端下发的受控导航声明；返回上下文只有 return_to，旧返回键与旧形状一律按定位无效报错。
  const ruleBoot = { navigation_rules: navigationRules }, invalidRestore = /: 定位信息无效，请从侧栏重新打开。$/;
  const catalogPage = { source: 'run_history', history_topic: 'run_catalog', history_query: { page: 2 } };
  const comparisonPage = { run_ref: 'a'.repeat(48), candidate_ref: 'b'.repeat(48), comparison_tab: 'resources', return_to: { view: 'analysis', context: catalogPage } };
  WorkbenchNavigation.admit(ruleBoot, 'gantt', { run_ref: 'a'.repeat(48), candidate_ref: 'b'.repeat(48), return_to: { view: 'analysis', context: comparisonPage } });
  WorkbenchNavigation.admit(ruleBoot, 'batches', { focus: 'gaps', batchIds: ['B1'], return_to: { view: 'run' } });
  WorkbenchNavigation.admit(ruleBoot, 'review', { return_to: { view: 'calib', context: { scope: {}, table: {}, selected: null } } });
  assert.equal(WorkbenchNavigation.variant(ruleBoot, 'analysis', comparisonPage), 'candidate'); assert.equal(WorkbenchNavigation.variant(ruleBoot, 'analysis', catalogPage), 'history');
  assert.equal(WorkbenchNavigation.variant(ruleBoot, 'gantt', {}), 'plan'); assert.equal(WorkbenchNavigation.variant(ruleBoot, 'run', {}), 'preflight');
  for (const [view, context] of [['gantt', { plan_ref: 'd'.repeat(48), return_decision_context: comparisonPage }], ['analysis', { ...comparisonPage, return_recommendation_context: comparisonPage }],
    ['analysis', { run_ref: 'a'.repeat(48), return_history_context: { page: 2 } }], ['trial', { scenario_ref: 'c'.repeat(48), return_decision_history_context: { query: {} } }],
    ['review', { returnTo: { view: 'calib', context: {} } }], ['batches', { read_view: { scope: {}, source_context: { return_to: { view: 'run' } } }, focus: 'gaps' }],
    ['gantt', { plan_ref: 'd'.repeat(48), return_to: { view: 'analysis', context: { ...comparisonPage, return_decision_history_context: {} } } }],
    ['gantt', { plan_ref: 'd'.repeat(48), return_to: { view: 'missing' } }], ['gantt', { plan_ref: 'd'.repeat(48), return_to: { view: 'run', context: [] } }],
    ['gantt', { plan_ref: 'd'.repeat(48), selected_task_side: 'before' }], ['gantt', { plan_ref: 'd'.repeat(48), selected_batch_ref: 'e'.repeat(48), selected_task_ref: 'f'.repeat(48) }],
    ['process', { source: 'production', kind: 'part', read_view: {}, entity_ref: 'c'.repeat(48) }], ['dashboard', { source: 'production' }],
    ['run', { scope: { source: 'production', batch_refs: [] }, unknown: true }], ['run', { scope: { source: 'production', batch_refs: [] }, entity_ref: 'c'.repeat(48) }]])
    assert.throws(() => WorkbenchNavigation.admit(ruleBoot, view, context), invalidRestore, view + ' ' + Object.keys(context).join(','));
  const mainSource = source('shell/main.jsx'), importsEnd = mainSource.indexOf('const root ='), start = mainSource.indexOf('  function App() {'), end = mainSource.indexOf('  function mountWorkbench() {');
  const TestApp = load(appContext, 'shell/main.jsx', mainSource.slice(0, importsEnd) + 'function href(view) { return WorkbenchNavigation.href(boot, view); }\n' + mainSource.slice(start, end) + '\nexport default App;');
  const find = (node, type, matches = () => true) => { if (!node || !node.props) return null; if (node.type === type && matches(node.props)) return node.props; for (const child of node.props.children.flat(Infinity)) { const result = find(child, type, matches); if (result) return result; } return null; };
  const finishRestore = () => { while (animation.size) { const [id, fn] = animation.entries().next().value; animation.delete(id); fn(); } };
  const renderApp = (completeRestore = true) => { const node = appHooks.render(() => TestApp()); appHooks.flush(); if (completeRestore) finishRestore(); return node; };
  let appNode = renderApp(false), publish = find(appNode, 'remember').remember;
  publish({ selected: 'restoring-latest' }); window.dispatchEvent({ type: 'pagehide' });
  assert.equal(history.state.workbench.context.selected, 'restoring-latest'); assert.deepEqual(history.state.workbench.scroll, savedScroll);
  finishRestore(); timers.values().next().value(); timers.clear(); writes = 0;
  for (let n = 0; n < 60; n++) publish({ selected: n, scroll: { tableTop: n } });
  assert.equal(writes, 0); assert.equal(timers.size, 1);
  timers.values().next().value(); timers.clear(); assert.equal(writes, 1); assert.equal(history.state.workbench.context.selected, 59);
  publish({ selected: 60 }); await find(appNode, 'shell').navigate('field', {});
  assert.equal(history.state.workbenchPages.reports.context.selected, 60); assert.equal(timers.size, 0);
  appNode = renderApp(); find(appNode, 'remember').remember({ task_ref: 'field-latest' }); history.go(-1);
  assert.equal(history.state.workbench.context.selected, 60); history.go(1); assert.equal(history.state.workbench.context.task_ref, 'field-latest');
  renderApp(); window.dispatchEvent({ type: 'pagehide' }); assert.equal(history.state.workbench.context.task_ref, 'field-latest');

  const trialContractStub = { ref: value => /^[a-f0-9]{48}$/.test(value), check: (value, message) => assert(value, message) };
  load(appContext, 'shared/contract/kit.js');
  stub(appContext, {
    'TrialContract.js': trialContractStub,
    'TrialAPI.js': { read: async (_path, q) => q }
  });
  const TrialAdoptionHistoryAPI = load(appContext, 'TrialAdoptionHistoryAPI.js');
  assert.deepEqual(Array.from(TrialAdoptionHistoryAPI.states), ['all', 'current', 'historical']);
  await assert.rejects(() => TrialAdoptionHistoryAPI.read('1'.repeat(48), { status: 'unavailable', page: 1, size: 20 }), /AssertionError/);
  const TrialAdoptionHistoryState = load(appContext, 'TrialAdoptionHistoryState.js');
  appNode = renderApp(); const scenario = '1'.repeat(48), planA = 'a'.repeat(48), planB = 'b'.repeat(48);
  await find(appNode, 'remember').navigate('trial', { scenario_ref: scenario }); appNode = renderApp();
  await TrialAdoptionHistoryState.openPlan(scenario, planA, find(appNode, 'remember').navigate); appNode = renderApp();
  find(appNode, 'remember').remember({ plan_ref: planA, query: 'old-forward-entry' }); history.go(-1); appNode = renderApp();
  await TrialAdoptionHistoryState.openPlan(scenario, planB, find(appNode, 'remember').navigate); renderApp();
  assert.equal(history.state.workbench.context.plan_ref, planB); assert.equal(history.state.workbench.context.query, undefined);
  history.replaceState({ ...history.state, trialAdoptionHistory: { scenario_ref: scenario, tab: 'invalid', status: 'bad', page: 0, size: 99 } }, '', location.href);
  assert.throws(() => TrialAdoptionHistoryState.restore(scenario), /查看状态恢复不了/);
  history.replaceState({ ...history.state, trialAdoptionHistory: { scenario_ref: scenario, tab: 'adoptions', status: 'unavailable', page: 1, size: 20 } }, '', location.href);
  assert.throws(() => TrialAdoptionHistoryState.restore(scenario), /查看状态恢复不了/);
  TrialAdoptionHistoryState.remember(scenario, { tab: 'adoptions', status: 'current', page: 2, size: 10 });
  assert.deepEqual({ ...TrialAdoptionHistoryState.restore(scenario) }, { scenario_ref: scenario, tab: 'adoptions', status: 'current', page: 2, size: 10 });
  {
    const tahHooks = hooks(), tahReads = [];
    let failHistoryReplace = false;
    const tahHistory = { state: { trialAdoptionHistory: { scenario_ref: scenario, tab: 'adoptions', status: 'all', page: 1, size: 20 } },
      replaceState(state) { if (failHistoryReplace) throw new Error('SecurityError'); this.state = state; } };
    const tahItem = { receipt_ref: 'c'.repeat(32), request_key: 'r'.repeat(32), committed_at_utc: '2026-10-12T00:00:00Z',
      committed_plan: { plan_ref: planA, version: 3, row_count: 12 }, current_state: 'current',
      adoption: { application_operator: '班长甲', declared_operator: '计划员乙', reason: '试调确认采用', adopted_at: '2026-10-12T08:00:00' } };
    const tahSource = { scenario_ref: scenario, draft_ref: 'd'.repeat(48), base: { plan_ref: planB }, base_identity: { plan_ref: planB, version: 2, kind: 'official', is_current_official: false, display_name: '正式采用方案' },
      baseline: { plan_ref: null, version: null }, saved_by: '班长甲', saved_at: '2026-10-12T07:50:00', save_request_key: 'k'.repeat(32) };
    const tahStubs = { 'resource-contract.js': {}, 'TrialContract.js': trialContractStub,
      'TrialAdoptionHistoryAPI.js': { states: ['all', 'current', 'historical'], read: async (_ref, q) => { tahReads.push(q); return { meta: { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-12T08:00:00' }, data: { total_adoptions: 1, source: tahSource, items: [tahItem], page: { number: q.page, size: q.size, total: 1, pages: 1 } } }; } },
      'TrialControls.jsx': { Button: 'button', ErrorBox: 'error', Pager: 'pager', timeLabel: String },
      'WorkbenchTerms.js': { current_official: '当前正式计划', historical_official: '历史正式计划' },
      'WorkbenchFormat.js': { instant: String, dateTime: String }, 'WorkbenchReferences.jsx': { default: 'reference', WorkbenchReference: 'reference' },
      'WorkbenchPageContext.jsx': { useNavigate: () => () => {} } };
    const tahContext = vm.createContext({ window: {}, __wbStubs: tahStubs, React: tahHooks.React, history: tahHistory, location: { href: 'http://localhost/trial' }, AbortController, DOMException });
    load(tahContext, 'shared/session/query.js'); load(tahContext, 'TrialAdoptionHistoryState.js'); const TrialAdoptionHistory = load(tahContext, 'TrialAdoptionHistory.jsx');
    const settleTah = async () => { let tree; for (let i = 0; i < 4; i++) { tree = tahHooks.render(() => { const el = TrialAdoptionHistory({ data: { scenario_ref: scenario } }); return el.type(el.props); }); tahHooks.flush(); await turns(); } return tree; };
    let tahTree = await settleTah();
    assert.equal(tahReads.length, 1);
    const statusSelect = find(tahTree, 'select', props => props['aria-label'] === '采用状态');
    assert.deepEqual(statusSelect.children.flat(Infinity).map(opt => opt.props.value), ['all', 'current', 'historical']);
    const viewPlanBtn = find(tahTree, 'button', props => props.children.includes('查看正式计划'));
    assert(viewPlanBtn && viewPlanBtn.disabled === undefined);
    failHistoryReplace = true;
    statusSelect.onChange({ target: { value: 'current' } });
    tahTree = await settleTah();
    assert.equal(tahReads.length, 2, 'A history.replaceState failure warns about restore limits without blocking query update and refresh');
    assert.equal(tahReads.at(-1).status, 'current');
    failHistoryReplace = false;
    tahHooks.unmount();
  }

  // Overview initialization and location consume their captured detail; later interaction reads current facts.
  const masterHooks = hooks(), masterRequests = [], masterRefs = ['a'.repeat(48), 'b'.repeat(48)];
  const masterBatchRef = 'c'.repeat(48), masterPartRef = 'd'.repeat(48), masterPartRefs = [masterPartRef, 'e'.repeat(48)];
  const masterFields = ref => [
    { label: '编号', value: ref[0], source: 'Materials.material_id', state: 'known', checked: true, filled: true },
    { label: '名称', value: '原料 ' + ref[0], source: 'Materials.name', state: 'known', checked: true, filled: true },
    { label: '备注', value: '常备料', source: 'Materials.remark', state: 'known', checked: false, filled: true },
    { label: '状态', value: '启用', source: 'Materials.status', state: 'known', checked: true, filled: true },
    { label: '规格', value: 'Φ20', source: 'Materials.spec', state: 'known', checked: true, filled: true },
    { label: '库存单位', value: '件', source: 'Materials.unit', state: 'known', checked: true, filled: true },
    { label: '库存数量', value: 10, source: 'Materials.stock_qty', state: 'known', checked: true, filled: true },
    { label: 'B1 需求数量', value: 6, source: 'BatchMaterials.required_qty', state: 'known', checked: true, filled: true },
    { label: 'B1 已有到料数量', value: 2, source: 'BatchMaterials.available_qty', state: 'known', checked: true, filled: true },
    { label: 'B1 原维护齐套标记', value: '部分齐套', source: 'BatchMaterials.ready_status', state: 'known', checked: false, filled: true },
    { label: 'B1 当前到料数量', value: 2, source: 'BatchMaterials.available_qty + BatchMaterialArrivals', state: 'known', checked: false, filled: true },
    { label: 'B1 批次当前有效齐套', value: '部分齐套', source: 'MaterialReadiness.readiness_state', state: 'known', checked: false, filled: true }
  ];
  const masterPartFields = ref => {
    const code = ref === masterPartRef ? 'P1' : 'P2';
    return [
      { label: '图号', value: code, source: 'Parts.part_no', state: 'known', checked: true, filled: true },
      { label: '名称', value: '零件 ' + code, source: 'Parts.part_name', state: 'known', checked: true, filled: true },
      { label: '备注', value: '常备件', source: 'Parts.remark', state: 'known', checked: false, filled: true },
      { label: '有效模板工序数', value: 0, source: 'PartOperations.status=active', state: 'known', checked: true, filled: true }
    ];
  };
  const masterEntity = (ref, domain = 'material') => {
    const code = domain === 'part' ? (ref === masterPartRef ? 'P1' : 'P2') : ref[0];
    const checks = (domain === 'part' ? masterPartFields(ref) : masterFields(ref)).filter(row => row.checked);
    return { key: domain + ':' + ref, ref, domain, business_code: code, label: (domain === 'part' ? '零件 ' : '原料 ') + code,
      status: 'attention', issue_count: 1, relation_count: 2,
      filled_fields: checks.filter(row => row.filled).length, checked_fields: checks.length,
      checks_complete: true, summary: domain === 'part' ? '零件无有效模板工序' : '批次到料记录不足',
      target: { view: 'process', context: { source: 'production', kind: domain, entity_ref: ref } } };
  };
  const masterDetailIssue = (ref, title, domain = 'material') => {
    const code = domain === 'part' ? (ref === masterPartRef ? 'P1' : 'P2') : ref[0];
    if (domain === 'part') {
      const issueRef = JSON.stringify(['part:' + ref, 'part.route_missing', null, null, null]);
      return { key: 'issue:' + issueRef, issue_ref: issueRef, entity_ref: ref, domain,
        business_code: code, label: '零件 ' + code, rule: 'part.route_missing',
        title, evidence: title, action: '录入或核对路线', status: 'attention',
        target: { view: 'process', context: { source: 'production', kind: 'part', entity_ref: ref, stage: 'route' } } };
    }
    const issueRef = JSON.stringify(['material:' + ref, 'batch_material.pending', null, null, masterBatchRef + ':' + (ref === masterRefs[0] ? 1 : 2)]);
    return { key: 'issue:' + issueRef, issue_ref: issueRef, entity_ref: ref, domain,
      business_code: code, label: '原料 ' + code, rule: 'batch_material.pending',
      title, evidence: title, action: '核对批次物料需求', status: 'attention',
      target: { view: 'batches', context: { entity_ref: masterBatchRef } } };
  };
  const masterListIssue = (ref, title, domain = 'material') => ({ ...masterDetailIssue(ref, title, domain), issue_count: 1, relation_count: 2 });
  const masterListeners = {};
  const masterWindow = { addEventListener(name, fn) { masterListeners[name] = fn; }, removeEventListener() {} };
  const masterStubs = { 'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', MetricValue: 'metric' },
    'MasterOverviewTable.jsx': { Table: 'master-table', Tabs: 'master-tabs', Pager: 'master-pager' }, 'MasterOverviewDetail.jsx': 'master-detail',
    'WorkbenchPageContext.jsx': { useSnapshot() {} }, 'WorkbenchFormat.js': { dateTime: String } };
  const masterContext = vm.createContext({ window: masterWindow, __wbStubs: masterStubs, React: masterHooks.React, AbortController, URLSearchParams });
  load(masterContext, 'WorkbenchTerms.js'); const MasterContract = load(masterContext, 'MasterOverviewContract.js');
  const masterRelations = (domain = 'material') => domain === 'part' ? [
    { key: 'batch:' + masterBatchRef, ref: masterBatchRef, domain: 'batch', business_code: 'B1', label: '批次 B1',
      relation: '本零件的批次', source: 'Batches.part_no', target: { view: 'batches', context: { entity_ref: masterBatchRef } } },
    { key: 'material:' + masterRefs[0], ref: masterRefs[0], domain: 'material', business_code: masterRefs[0][0], label: '原料 ' + masterRefs[0][0],
      relation: '批次需求物料', source: 'BatchMaterials -> Batches.part_no',
      target: { view: 'process', context: { source: 'production', kind: 'material', entity_ref: masterRefs[0] } } }
  ] : [
    { key: 'batch:' + masterBatchRef, ref: masterBatchRef, domain: 'batch', business_code: 'B1', label: '批次 B1',
      relation: '需求批次', source: 'BatchMaterials.batch_id', target: { view: 'batches', context: { entity_ref: masterBatchRef } } },
    { key: 'part:' + masterPartRef, ref: masterPartRef, domain: 'part', business_code: 'P1', label: '零件 P1',
      relation: '需求批次对应零件', source: 'BatchMaterials -> Batches.part_no',
      target: { view: 'process', context: { source: 'production', kind: 'part', entity_ref: masterPartRef } } }
  ];
  const masterDetail = (scope, ref, section, title, detailPage, domain = 'material') => {
    const fields = domain === 'part' ? masterPartFields(ref) : masterFields(ref), relations = masterRelations(domain);
    const sectionRows = section === 'issues' ? [masterDetailIssue(ref, title, domain)] : section === 'relations' ? relations : fields;
    return { scope, entity: masterEntity(ref, domain), section,
      counts: { issues: 1, relations: relations.length, fields: fields.length },
      rows: sectionRows.slice((detailPage - 1) * 10, detailPage * 10),
      page: { number: detailPage, pages: Math.max(1, Math.ceil(sectionRows.length / 10)), size: 10, total: sectionRows.length } };
  };
  // Fetch-level answers: the real MasterOverviewAPI, transport and contract validate every response.
  const masterTokens = { list: 'M'.repeat(32), refreshed: 'N'.repeat(32), refreshedSecond: 'P'.repeat(32), refreshedThird: 'Q'.repeat(32), located: 'L'.repeat(32) };
  let currentListToken = masterTokens.list;
  // masterHold 设为一个 Promise 时，清单读取等它结算：结算为 true 回失败信封，否则回正常清单。
  let masterHold = null, failNextDetail = false;
  const masterDomainCounts = { part: 2, route: 1, opType: 1, equipment: 1, personnel: 1, material: 2, supplier: 0, calendar: 0 };
  const masterAnswer = call => {
    const scope = JSON.parse(call.query.scope), parts = call.path.split('/'); masterRequests.push(call.url);
    if (call.path.includes('/entities/')) {
      if (failNextDetail) { failNextDetail = false; return json(failure('storage_failure', '详情读取失败，请重试。', { retryable: true }), 500); }
      const rawPage = call.query.detail_page === undefined ? '1' : call.query.detail_page;
      if (!/^[1-9][0-9]{0,8}$/.test(rawPage))
        return json(failure('invalid_input', '页码填写不对，列表没有变化。请回到第 1 页重新查询。'), 400);
      const detailPage = Number(rawPage);
      const detail = masterDetail(scope, parts.at(-1), call.query.section, '当前到料', detailPage, parts.at(-2));
      if (detailPage > detail.page.pages) return json(failure('snapshot_stale', '翻页位置已失效，请回到第 1 页重新查询。'), 409);
      return envelope(detail, { snapshot_ref: call.query.snapshot_ref });
    }
    const located = call.path.includes('/locate/'), locatedDomain = located ? parts.at(-2) : null;
    const currentScope = located ? MasterContract.scope({ view: 'entities', domain: locatedDomain, sort: 'business_code', direction: 'asc' }) : scope;
    const rowDomain = currentScope.domain === 'part' ? 'part' : 'material';
    const rowRefs = rowDomain === 'part' ? masterPartRefs : masterRefs;
    const ref = located ? parts.at(-1) : rowRefs[0];
    const answer = envelope({ scope: currentScope, rows: rowRefs.map(value => currentScope.view === 'entities' ? masterEntity(value, rowDomain) : masterListIssue(value, '捕获到料', rowDomain)),
      page: { number: 1, pages: 1, size: 20, total: 2 }, selected_detail: masterDetail(currentScope, ref, 'issues', '捕获到料', 1, rowDomain),
      ...(located ? { selected: { domain: locatedDomain, entity_ref: ref } } : {}),
      overview: { basis: '基础资料与关联检查', stats: { entities: 8, issues: 2, affected: 2, relations: 10 },
        domains: MasterContract.domains.map(([id, label]) => ({ id, label,
          count: masterDomainCounts[id], attention: id === 'material' ? 2 : 0, unknown: 0 })) } }, { snapshot_ref: located ? masterTokens.located : currentListToken });
    return masterHold ? masterHold.then(fail => fail ? json(failure('snapshot_stale', '资料读取失败，请刷新后重试。'), 409) : answer) : answer;
  };
  browser(masterContext, routeFetch({ 'GET /api/workbench/v1/master-overview': masterAnswer, 'GET /api/workbench/v1/master-overview/entities/*/*': masterAnswer,
    'GET /api/workbench/v1/master-overview/locate/*/*': masterAnswer })); loadTransport(masterContext);
  load(masterContext, 'MasterOverviewAPI.js'); const { MasterOverviewWorkspace, Statistics: MasterOverviewStatistics } = load(masterContext, 'MasterOverviewWorkspace.jsx');
  let masterTree;
  async function settleMaster() {
    for (let index = 0; index < 4; index++) { masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: {} })); masterHooks.flush(); await answered(); }
  }
  const masterDetailReads = () => masterRequests.filter(url => url.pathname.includes('/entities/')).length;
  await settleMaster();
  assert.equal(masterRequests.length, 1); assert.equal(masterDetailReads(), 0);
  const initialCaptured = find(masterTree, 'master-detail').result;
  assert.equal(initialCaptured.data.entity.ref, masterRefs[0]);
  assert.equal(initialCaptured.data.rows[0].title, '捕获到料');
  find(masterTree, 'master-table').onSelect(find(masterTree, 'master-table').data.rows[0], null);
  masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: {} }));
  assert.strictEqual(find(masterTree, 'master-detail').result, initialCaptured, '重选首行不清空随清单捕获的详情');
  assert.equal(find(masterTree, 'master-detail').loading, false);
  await settleMaster();
  assert.equal(masterDetailReads(), 0, '重选首行继续直接复用随清单捕获的详情，不发详情 GET');
  assert.strictEqual(find(masterTree, 'master-detail').result, initialCaptured);
  const detailHooks = hooks(), detailStubs = {
    'resource-contract.js': {}, 'shared/session/query.js': {}, 'resource-api.js': {},
    'shared/ui/icons.jsx': { iconNodes: {}, Ico: 'ico', SMIcon: 'sm-ico', RESOURCE_CONTROL_ICONS: {} },
    'shared/ui/Button.jsx': { TransferIcon: 'transfer-icon' },
    'WorkbenchDetailPanel.jsx': 'detail-panel',
    'WorkbenchReferences.jsx': { WorkbenchReference: 'reference', WorkbenchError: 'error' },
    'WorkbenchGuards.js': {}, 'WorkbenchFormat.js': { number: String }
  };
  const detailCtx = vm.createContext({ window: {}, __wbStubs: detailStubs, React: detailHooks.React });
  load(detailCtx, 'WorkbenchTerms.js'); load(detailCtx, 'MasterOverviewContract.js');
  load(detailCtx, 'ResourceControls.jsx'); load(detailCtx, 'MasterOverviewTable.jsx');
  const RealMasterOverviewDetail = load(detailCtx, 'MasterOverviewDetail.jsx');
  const detailButtons = tree => { const out = []; const walk = node => { if (!node || !node.props) return; if (node.type === 'button') out.push(node.props); for (const child of [].concat(node.props.children || []).flat(Infinity)) walk(child); }; walk(tree); return out; };
  find(masterTree, 'master-table').onSelect(find(masterTree, 'master-table').data.rows[1], null); await settleMaster();
  assert.equal(masterDetailReads(), 1); assert.equal(find(masterTree, 'master-detail').result.data.rows[0].title, '当前到料');
  find(masterTree, 'master-detail').onSection('relations'); await settleMaster();
  assert.equal(masterDetailReads(), 2);
  const scopeBeforeLocate = find(masterTree, 'master-table').data.scope;
  const locateButtons = detailButtons(RealMasterOverviewDetail(find(masterTree, 'master-detail')));
  assert.equal(locateButtons[1].disabled, false);
  locateButtons[1].onClick(); await settleMaster();
  assert.equal(masterRequests.filter(url => url.pathname.includes('/locate/')).length, 1);
  const locateUrl = masterRequests.find(url => url.pathname.includes('/locate/'));
  assert.equal(locateUrl.pathname, '/api/workbench/v1/master-overview/locate/part/' + masterPartRef);
  assert.deepEqual(JSON.parse(locateUrl.searchParams.get('scope')), scopeBeforeLocate);
  assert.equal(locateUrl.searchParams.get('snapshot_ref'), currentListToken);
  assert.equal(masterDetailReads(), 2);
  assert.deepEqual(
    { domain: find(masterTree, 'master-detail').result.data.entity.domain, ref: find(masterTree, 'master-detail').result.data.entity.ref },
    { domain: 'part', ref: masterPartRef }
  );
  assert.deepEqual(
    { domain: find(masterTree, 'master-detail').selected.domain, ref: find(masterTree, 'master-detail').selected.entity_ref },
    { domain: 'part', ref: masterPartRef }
  );
  assert.equal(find(masterTree, 'master-detail').result.data.counts.fields, 4);
  assert.equal(find(masterTree, 'master-detail').result.data.rows[0].title, '捕获到料');
  find(masterTree, 'select', props => props['aria-label'] === '筛选资料类别').onChange({ target: { value: 'material' } });
  await settleMaster();
  assert.deepEqual(
    { domain: find(masterTree, 'master-detail').selected.domain, ref: find(masterTree, 'master-detail').selected.entity_ref },
    { domain: 'material', ref: masterRefs[0] }
  );
  assert.equal(masterDetailReads(), 2);
  find(masterTree, 'master-detail').onSection('fields'); await settleMaster();
  find(masterTree, 'master-table').onSelect(find(masterTree, 'master-table').data.rows[1], null);
  masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: {} }));
  assert.equal(find(masterTree, 'master-detail').section, 'issues');
  assert.equal(find(masterTree, 'master-detail').result, null);
  assert.equal(find(masterTree, 'master-detail').loading, true);
  await settleMaster();
  assert.equal(masterDetailReads(), 4); assert.equal(find(masterTree, 'master-detail').result.data.rows[0].title, '当前到料');
  find(masterTree, 'master-detail').onBack();
  masterListeners.focus();
  masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: {} }));
  assert.equal(find(masterTree, 'master-detail').selected, null);
  find(masterTree, 'button', props => Array.isArray(props.children) && props.children.includes('刷新本页')).onClick();
  await settleMaster();
  assert.equal(find(masterTree, 'master-detail').selected, null);
  assert.equal(find(masterTree, 'master-detail').result, null);
  // 原地刷新沿用同一个 keep：读取期间清单、选中项和详情继续显示上一次结果，导出只读当前结果、不可点；
  // 读取出错后旧清单、详情和统计一起撤下，重试期间也不闪回。
  const masterStats = () => find(masterTree, MasterOverviewStatistics), masterExport = () => find(masterTree, 'button', props => props.transfer === 'export');
  const masterStatus = () => find(masterTree, 'span', props => props.role === 'status').children.join('');
  // 非捕获行详情读取失败（500 storage_failure）后，重选同一行触发重试并恢复详情；成功态下重选同一行复用已有结果不发第 3 次 GET。
  const readsBeforeDetailRetry = masterDetailReads();
  failNextDetail = true;
  find(masterTree, 'master-table').onSelect(find(masterTree, 'master-table').data.rows[1], null); await settleMaster();
  assert.equal(masterDetailReads(), readsBeforeDetailRetry + 1);
  assert.equal(find(masterTree, 'master-detail').selected.entity_ref, masterRefs[1]);
  assert.equal(find(masterTree, 'master-detail').result, null);
  assert.equal(find(masterTree, 'master-detail').error.code, 'storage_failure');
  assert.equal(find(masterTree, 'master-detail').error.message, '详情读取失败，请重试。');
  find(masterTree, 'master-table').onSelect(find(masterTree, 'master-table').data.rows[1], null); await settleMaster();
  assert.equal(masterDetailReads(), readsBeforeDetailRetry + 2, '详情失败后重选同一行发出第 2 次详情 GET 请求');
  assert.equal(find(masterTree, 'master-detail').error, null);
  assert.equal(find(masterTree, 'master-detail').result.data.entity.ref, masterRefs[1]);
  assert.equal(find(masterTree, 'master-detail').result.data.rows[0].title, '当前到料');
  find(masterTree, 'master-table').onSelect(find(masterTree, 'master-table').data.rows[1], null); await settleMaster();
  assert.equal(masterDetailReads(), readsBeforeDetailRetry + 2, '成功态下再次点击同一行不重复发第 3 次详情 GET');
  const keptRows = find(masterTree, 'master-table').data.rows, keptDetailReads = masterDetailReads();
  let settleList; masterHold = new Promise(resolve => { settleList = resolve; });
  masterListeners.focus(); masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: {} }));
  find(masterTree, 'button', props => Array.isArray(props.children) && props.children.includes('刷新本页')).onClick(); await settleMaster();
  assert.equal(find(masterTree, 'master-table').loading, true);
  assert.strictEqual(find(masterTree, 'master-table').data.rows, keptRows, '原地刷新期间清单继续显示上一次结果');
  assert.equal(find(masterTree, 'master-detail').result.data.rows[0].title, '当前到料', '原地刷新期间选中项和详情继续显示');
  assert.equal(find(masterTree, 'master-detail').onLocate, null, '原地刷新挂起期间不把旧快照 locate 回调传给详情');
  const renderRelations = onLocate => RealMasterOverviewDetail({
    selected: { key: 'selected', domain: 'material', entity_ref: masterRefs[1] }, section: 'relations', page: 1, autoFocus: false,
    onSection() {}, onPage() {}, onLocate, onMaintain() {}, onBack() {},
    result: { data: masterDetail(MasterContract.scope({}), masterRefs[1], 'relations', '当前到料', 1, 'material') }
  });
  const pendingRelations = detailButtons(renderRelations(find(masterTree, 'master-detail').onLocate));
  assert.equal(pendingRelations[0].disabled, false, '原地刷新挂起期间批次关联项直接跳转维护，保持可用');
  assert.equal(pendingRelations[1].disabled, true, '原地刷新挂起期间非批次关联项按钮处于禁用态');
  assert.equal(masterExport().disabled, true, '刷新期间还没有当前结果，导出不可点');
  assert.equal(masterStats().overview.stats.entities, 8, '刷新期间统计继续显示上一次结果');
  masterHold = null; settleList(true); await settleMaster();
  assert.equal(find(masterTree, 'master-table').data.rows.length, 0, '原地刷新出错后撤下旧清单');
  assert.equal(find(masterTree, 'master-table').error.message, '资料读取失败，请刷新后重试。');
  assert.equal(find(masterTree, 'master-detail').selected, null, '出错后详情一起收起');
  assert.equal(masterStats().overview, null, '出错后统计撤下'); assert.equal(masterStatus(), ' · 读取失败'); assert.equal(masterExport().disabled, true);
  masterHold = new Promise(resolve => { settleList = resolve; });
  find(masterTree, 'master-table').onRetry(); await settleMaster();
  assert.equal(find(masterTree, 'master-table').loading, true);
  assert.equal(find(masterTree, 'master-table').data.rows.length, 0, '重试期间不闪回出错前的清单');
  assert.equal(masterStats().overview, null, '重试期间不闪回出错前的统计'); assert.equal(masterStatus(), ' · 正在读取资料');
  masterHold = null; settleList(false); await settleMaster();
  assert.equal(find(masterTree, 'master-table').data.rows.length, 2); assert.equal(masterExport().disabled, false);
  assert.equal(typeof find(masterTree, 'master-detail').onLocate, 'function', '新快照落定后恢复关联项 locate 回调');
  assert.equal(detailButtons(renderRelations(find(masterTree, 'master-detail').onLocate))[1].disabled, false);
  assert.equal(masterDetailReads(), keptDetailReads, '刷新、出错和重试都没有多读详情：重读后的默认行用随清单读回的待维护项');
  // 原地刷新挂起期间切页签与翻页不带旧 snapshot_ref 读详情，保持旧详情展示；分页按钮意图始终归属当前屏幕上展示的页签，新清单落定后用新 snapshot_ref 一次读出。
  const renderDetailControls = () => detailHooks.pass(() => {
    const expand = (node, path) => {
      if (!node || typeof node !== 'object') return node;
      if (Array.isArray(node)) return node.map((item, idx) => expand(item, path + '.' + idx));
      if (typeof node.type === 'function') return expand(detailHooks.render(() => node.type(node.props), path + ':' + (node.type.name || 'fn')), path);
      if (!node.props || !node.props.children) return node;
      return { ...node, props: { ...node.props, children: expand(node.props.children, path) } };
    };
    const tree = expand(RealMasterOverviewDetail(find(masterTree, 'master-detail')), 'detail');
    detailHooks.flush();
    return tree;
  });
  const detailTab = (tree, title) => find(tree, 'button', props => props.role === 'tab' && props.children.flat(Infinity).includes(title));
  const detailPagerBtn = (tree, label) => find(tree, 'button', props => props['aria-label'] === label);
  const clickDetail = btn => { assert.equal(Boolean(btn.disabled), false, '点击的详情页签或分页按钮必须真实启用'); btn.onClick({ currentTarget: {} }); };
  // 首行（captured 行）切去相关项再切回待维护项第 1 页：直接复用同一快照已捕获的详情，零额外详情 GET。
  let detailDom = renderDetailControls();
  const retriedCaptured = find(masterTree, 'master-detail').result;
  clickDetail(detailTab(detailDom, '相关项')); await settleMaster();
  assert.equal(masterDetailReads(), keptDetailReads + 1);
  assert.equal(find(masterTree, 'master-detail').result.data.rows[0].relation, '需求批次');
  assert.equal(find(masterTree, 'master-detail').result.data.rows[0].source, 'BatchMaterials.batch_id');
  assert.equal(find(masterTree, 'master-detail').result.data.rows[1].relation, '需求批次对应零件');
  assert.equal(find(masterTree, 'master-detail').result.data.rows[1].source, 'BatchMaterials -> Batches.part_no');
  detailDom = renderDetailControls();
  clickDetail(detailTab(detailDom, '待维护项'));
  masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: {} }));
  assert.strictEqual(find(masterTree, 'master-detail').result, retriedCaptured, '首行切回待维护项第 1 页立即复用已捕获详情');
  assert.equal(find(masterTree, 'master-detail').loading, false);
  await settleMaster();
  assert.equal(masterDetailReads(), keptDetailReads + 1, '首行切回待维护项第 1 页不额外发详情 GET');
  find(masterTree, 'master-table').onSelect(find(masterTree, 'master-table').data.rows[1], null); await settleMaster();
  detailDom = renderDetailControls();
  assert.equal(find(masterTree, 'master-detail').result.data.page.pages, 1);
  assert.equal(detailPagerBtn(detailDom, '详情下一页').disabled, true, '仅 1 页的待维护项面板禁用下一页');
  clickDetail(detailTab(detailDom, '资料项')); await settleMaster();
  detailDom = renderDetailControls();
  assert.equal(find(masterTree, 'master-detail').section, 'fields');
  assert.equal(find(masterTree, 'master-detail').result.data.page.pages, 2);
  assert.equal(find(masterTree, 'master-detail').result.data.page.total, 12);
  assert.equal(find(masterTree, 'master-detail').result.data.rows.length, 10);
  assert.equal(detailPagerBtn(detailDom, '详情下一页').disabled, false, '有 2 页的资料项第 1 页真实可点下一页');
  assert.equal(detailPagerBtn(detailDom, '详情上一页').disabled, true);
  // 序列 ①：展示 fields 第 1/2 页 → 挂起刷新 → 先切 issues 页签 → 再点旧 fields 面板上仍启用的「下一页」→ 落定后唯一请求 fields 第 2 页。
  const readsBeforePending = masterDetailReads(), retainedFieldsPage1 = find(masterTree, 'master-detail').result;
  currentListToken = masterTokens.refreshed;
  masterHold = new Promise(resolve => { settleList = resolve; });
  masterListeners.focus(); masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: {} }));
  find(masterTree, 'button', props => Array.isArray(props.children) && props.children.includes('刷新本页')).onClick(); await settleMaster();
  detailDom = renderDetailControls();
  clickDetail(detailTab(detailDom, '待维护项')); await settleMaster();
  detailDom = renderDetailControls();
  assert.equal(find(masterTree, 'master-detail').section, 'fields', '挂起期间仍展示旧 fields 面板');
  assert.equal(detailPagerBtn(detailDom, '详情下一页').disabled, false, '挂起期间旧 fields 第 1 页的下一页仍真实启用');
  clickDetail(detailPagerBtn(detailDom, '详情下一页')); await settleMaster();
  assert.equal(masterDetailReads(), readsBeforePending, '原地刷新挂起期间切页签与翻页不发旧 snapshot_ref 请求');
  assert.strictEqual(find(masterTree, 'master-detail').result, retainedFieldsPage1, '原地刷新挂起期间详情继续显示旧结果');
  assert.equal(find(masterTree, 'master-detail').section, 'fields');
  assert.equal(find(masterTree, 'master-detail').page, 1);
  assert.equal(find(masterTree, 'master-detail').error, null);
  masterHold = null; settleList(false); await settleMaster();
  assert.equal(masterDetailReads(), readsBeforePending + 1, '新清单落定后只发起唯一 1 次详情请求');
  const settledDetailUrl = masterRequests.at(-1);
  assert.equal(settledDetailUrl.pathname, '/api/workbench/v1/master-overview/entities/material/' + masterRefs[1]);
  assert.equal(settledDetailUrl.searchParams.get('snapshot_ref'), masterTokens.refreshed);
  assert.equal(settledDetailUrl.searchParams.get('section'), 'fields');
  assert.equal(settledDetailUrl.searchParams.get('detail_page'), '2');
  assert.equal(find(masterTree, 'master-detail').section, 'fields');
  assert.equal(find(masterTree, 'master-detail').page, 2);
  assert.equal(find(masterTree, 'master-detail').result.data.rows.length, 2);
  assert.equal(find(masterTree, 'master-detail').result.data.rows[0].label, 'B1 当前到料数量');
  assert.equal(find(masterTree, 'master-detail').result.data.rows[0].value, 2);
  // 序列 ②：展示 fields 第 2/2 页 → 挂起刷新 → 先切 issues 页签（base = { section: 'issues', page: 1 }）
  // → 再点旧 fields 第 2 页面板上真实启用的「上一页」（目标页码 1 === base.page，但 c.section === 'fields' !== base.section）→ 落定后唯一请求 fields 第 1 页。
  detailDom = renderDetailControls();
  assert.equal(detailPagerBtn(detailDom, '详情上一页').disabled, false, 'fields 第 2 页真实可点上一页');
  assert.equal(detailPagerBtn(detailDom, '详情下一页').disabled, true);
  const readsBeforeSamePageCrossSection = masterDetailReads(), retainedFieldsPage2 = find(masterTree, 'master-detail').result;
  currentListToken = masterTokens.refreshedSecond;
  masterHold = new Promise(resolve => { settleList = resolve; });
  masterListeners.focus(); masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: {} }));
  find(masterTree, 'button', props => Array.isArray(props.children) && props.children.includes('刷新本页')).onClick(); await settleMaster();
  detailDom = renderDetailControls();
  clickDetail(detailTab(detailDom, '待维护项')); await settleMaster();
  detailDom = renderDetailControls();
  assert.equal(find(masterTree, 'master-detail').section, 'fields', '挂起期间仍展示旧 fields 第 2 页面板');
  assert.equal(detailPagerBtn(detailDom, '详情上一页').disabled, false, '挂起期间旧 fields 第 2 页的上一页仍真实启用');
  clickDetail(detailPagerBtn(detailDom, '详情上一页')); await settleMaster();
  assert.equal(masterDetailReads(), readsBeforeSamePageCrossSection, '挂起刷新期间先切页签再点上一页不发旧 snapshot_ref 请求');
  assert.strictEqual(find(masterTree, 'master-detail').result, retainedFieldsPage2);
  assert.equal(find(masterTree, 'master-detail').section, 'fields');
  assert.equal(find(masterTree, 'master-detail').page, 2);
  masterHold = null; settleList(false); await settleMaster();
  assert.equal(masterDetailReads(), readsBeforeSamePageCrossSection + 1, '同页码跨页签落定后只发唯一 1 次 fields 第 1 页请求');
  const settledFieldsPage1Url = masterRequests.at(-1);
  assert.equal(settledFieldsPage1Url.pathname, '/api/workbench/v1/master-overview/entities/material/' + masterRefs[1]);
  assert.equal(settledFieldsPage1Url.searchParams.get('snapshot_ref'), masterTokens.refreshedSecond);
  assert.equal(settledFieldsPage1Url.searchParams.get('section'), 'fields');
  assert.equal(settledFieldsPage1Url.searchParams.get('detail_page'), '1');
  assert.equal(find(masterTree, 'master-detail').section, 'fields');
  assert.equal(find(masterTree, 'master-detail').page, 1);
  assert.equal(find(masterTree, 'master-detail').result.data.rows.length, 10);
  assert.equal(find(masterTree, 'master-detail').result.data.rows[0].label, '编号');
  assert.equal(find(masterTree, 'master-detail').result.data.rows[0].value, masterRefs[1][0]);
  // 序列 ③：翻回 fields 第 2/2 页 → 再次挂起刷新 → 先点真实启用的「上一页」回到第 1 页 → 再切 issues 页签 → 落定后唯一请求 issues 第 1 页。
  detailDom = renderDetailControls();
  clickDetail(detailPagerBtn(detailDom, '详情下一页')); await settleMaster();
  detailDom = renderDetailControls();
  assert.equal(find(masterTree, 'master-detail').page, 2);
  const readsBeforeThirdPending = masterDetailReads(), retainedFieldsPage2Again = find(masterTree, 'master-detail').result;
  currentListToken = masterTokens.refreshedThird;
  masterHold = new Promise(resolve => { settleList = resolve; });
  masterListeners.focus(); masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: {} }));
  find(masterTree, 'button', props => Array.isArray(props.children) && props.children.includes('刷新本页')).onClick(); await settleMaster();
  detailDom = renderDetailControls();
  clickDetail(detailPagerBtn(detailDom, '详情上一页')); await settleMaster();
  detailDom = renderDetailControls();
  clickDetail(detailTab(detailDom, '待维护项')); await settleMaster();
  assert.equal(masterDetailReads(), readsBeforeThirdPending, '三次挂起刷新期间翻页再切页签不发旧 snapshot_ref 请求');
  assert.strictEqual(find(masterTree, 'master-detail').result, retainedFieldsPage2Again);
  assert.equal(find(masterTree, 'master-detail').section, 'fields');
  assert.equal(find(masterTree, 'master-detail').page, 2);
  masterHold = null; settleList(false); await settleMaster();
  assert.equal(masterDetailReads(), readsBeforeThirdPending + 1, '三次落定后只发唯一 1 次 issues 第 1 页请求');
  const settledIssuesUrl = masterRequests.at(-1);
  assert.equal(settledIssuesUrl.pathname, '/api/workbench/v1/master-overview/entities/material/' + masterRefs[1]);
  assert.equal(settledIssuesUrl.searchParams.get('snapshot_ref'), masterTokens.refreshedThird);
  assert.equal(settledIssuesUrl.searchParams.get('section'), 'issues');
  assert.equal(settledIssuesUrl.searchParams.get('detail_page'), '1');
  assert.equal(find(masterTree, 'master-detail').section, 'issues');
  assert.equal(find(masterTree, 'master-detail').page, 1);
  assert.equal(find(masterTree, 'master-detail').error, null);
  assert.equal(find(masterTree, 'master-detail').result.data.rows[0].title, '当前到料');
  detailHooks.unmount(); masterHooks.unmount();
  // 跨页携带 { domain, entity_ref } 首进资料总览：直接单次请求 /locate/（不预先拉 /master-overview 列表、不带旧 snapshot_ref），
  // 选中目标资料并直接展示随清单捕获的详情。
  const crossPageStart = masterRequests.length;
  for (let index = 0; index < 4; index++) {
    masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: { domain: 'material', entity_ref: masterRefs[1] } }));
    masterHooks.flush();
    await answered();
  }
  const crossPageRequests = masterRequests.slice(crossPageStart);
  assert.equal(crossPageRequests.length, 1, '跨页首进定位只发出 1 次 locate 请求');
  assert.equal(crossPageRequests[0].pathname, '/api/workbench/v1/master-overview/locate/material/' + masterRefs[1]);
  assert.equal(crossPageRequests[0].searchParams.get('snapshot_ref'), null, '跨页首进定位不带旧 snapshot_ref');
  assert.equal(find(masterTree, 'master-detail').selected.entity_ref, masterRefs[1]);
  assert.equal(find(masterTree, 'master-detail').result.data.entity.ref, masterRefs[1]);
  assert.equal(find(masterTree, 'master-detail').result.data.rows[0].title, '捕获到料');
  assert.equal(find(masterTree, 'master-detail').autoFocus, true);
  masterHooks.unmount();
  // 恢复浏览状态且 read_view.selected === null：清单加载完成后详情保持关闭，不自动重开首行。
  const restoredClosedStart = masterRequests.length;
  const closedReadView = { scope: MasterContract.scope({}), page: 1, selected: null, section: 'issues', detail_page: 1 };
  for (let index = 0; index < 4; index++) {
    masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: { read_view: closedReadView } }));
    masterHooks.flush();
    await answered();
  }
  assert.equal(masterRequests.length - restoredClosedStart, 1, '恢复关闭态只发 1 次清单请求，不额外读取详情');
  assert.equal(find(masterTree, 'master-table').data.rows.length, 2);
  assert.strictEqual(find(masterTree, 'master-detail').selected, null, '恢复 read_view.selected === null 时保持详情关闭');
  assert.strictEqual(find(masterTree, 'master-detail').result, null);
  masterHooks.unmount();

  // The current issue batch owns the comparison scope across analysis changes and page restoration.
  // Fetch-level answers: the real RunCandidateAPI, DashboardCandidateComparisonAPI, transport and useQuery handle every read;
  // each comparison request waits until the test answers it.
  let dashboardHooks = hooks(); const dashboardRequests = [], dashboardStates = [];
  const dashboardRun = '1'.repeat(48), dashboardCandidate = '2'.repeat(48), batchOne = '3'.repeat(48), batchTwo = '4'.repeat(48);
  const dashboardChoice = { run_ref: dashboardRun, candidate_ref: dashboardCandidate,
    range_start: '2026-10-13T00:00:00', range_end: '2026-10-31T00:00:00' };
  const dashboardStubs = { 'DashboardCandidatePanels.jsx': { Metrics: 'dashboard-metrics', Batches: 'dashboard-batches', Summary: 'dashboard-summary' },
    'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues' }, 'WorkbenchReferences.jsx': { default: 'reference', WorkbenchReference: 'reference' },
    'WorkbenchFormat.js': { dateTime: String, compactRange: (start, end) => start + ' / ' + end, compactDateTime: String },
    'WorkbenchTerms.js': { candidate_statuses: { completed: '计算完成' }, hold_window: () => '未设置', material_strategy: () => '全部齐套' } };
  const dashboardContext = vm.createContext({ window: {}, __wbStubs: dashboardStubs, React: dashboardHooks.React, AbortController });
  const dashboardFetch = routeFetch({
    'GET /api/workbench/v1/scheduling/runs/*/candidates': envelope({ run_ref: dashboardRun, run_state: 'completed',
      candidates: [{ candidate_ref: dashboardCandidate, label: '原算法', status: 'completed', task_count: 2 }],
      candidate_count: 1, page: { number: 1, size: 50, total: 1, pages: 1, has_more: false } }, { snapshot_ref: 'c'.repeat(32) }),
    'GET /api/workbench/v1/dashboard/candidates/*/comparison': call => new Promise(resolve =>
      dashboardRequests.push({ candidateRef: call.path.split('/').at(-2), query: call.query, signal: call.signal, resolve })) });
  browser(dashboardContext, dashboardFetch); loadTransport(dashboardContext);
  const DashboardCandidates = load(dashboardContext, 'DashboardCandidates.jsx');
  let dashboardProps = { catalog: { runs: [{ run_ref: dashboardRun, candidate_count: 1, accepted_at: dashboardChoice.range_start }] },
    initialContext: { run_ref: dashboardRun, candidate_ref: dashboardCandidate, batch_ref: batchTwo }, issueBatchRef: batchOne, selectedBatch: batchOne,
    onSelectBatch() {}, onState: state => dashboardStates.push(JSON.parse(JSON.stringify(state))) };
  const renderDashboard = () => { const tree = dashboardHooks.render(() => DashboardCandidates(dashboardProps)); dashboardHooks.flush(); return tree; };
  // 先渲染提交 effect（发出读取），再等网络应答和 hook 落定，最后渲染落定后的界面。
  const settleDashboard = async () => { renderDashboard(); for (let i = 0; i < 4; i++) await turns(); return renderDashboard(); };
  const completeDashboard = async request => {
    const batchRefs = request.query.batch_ref ? [request.query.batch_ref] : [batchOne, batchTwo];
    request.resolve(envelope({ candidate: { candidate_ref: request.candidateRef, run_ref: dashboardRun, label: '原算法' }, batch_ref: request.query.batch_ref || null,
      generation: { run_ref: dashboardRun, input: { start_date: '2026-10-13', end_date: '2026-10-30', ready_check: true, missing_resource_policy: 'exclude', hold_window: null } },
      baseline: { available: false }, batch_refs: batchRefs, time_scope: { range_start: dashboardChoice.range_start, range_end: dashboardChoice.range_end },
      batches: batchRefs.map(batch_ref => ({ batch_ref, batch_id: batch_ref === batchOne ? 'DC-01' : 'DC-02' })) }));
    return settleDashboard();
  };
  const backFilled = { range_start: dashboardChoice.range_start, range_end: dashboardChoice.range_end };
  const assertDashboardBatch = (tree, request, batchRef) => {
    assert.equal(request.query.batch_ref, batchRef);
    assert.equal(find(tree, 'reference', props => props.entries && '原问题批次编号' in props.entries).entries['原问题批次编号'], batchRef);
    assert.deepEqual(Array.from(find(tree, 'dashboard-batches').data.batches, row => row.batch_ref), [batchRef]);
    assert.deepEqual(dashboardStates.at(-1).context, { ...dashboardChoice, batch_ref: batchRef });
  };
  let dashboardTree = await settleDashboard();
  const initialDashboardRequest = dashboardRequests[0];
  assert.equal(initialDashboardRequest.candidateRef, dashboardCandidate);
  assert.deepEqual({ ...initialDashboardRequest.query }, { batch_ref: batchOne }, 'Missing range asks the comparison itself; the request carries the current issue batch');
  dashboardTree = await completeDashboard(initialDashboardRequest);
  assert.equal(dashboardRequests.length, 1, 'Back-filling the range read back keeps the same read and does not read again');
  assertDashboardBatch(dashboardTree, initialDashboardRequest, batchOne); const savedDashboard = dashboardStates.at(-1);
  find(dashboardTree, 'button', props => props['aria-label'] === '刷新候选方案比较').onClick(); await settleDashboard();
  const oldDashboardRequest = dashboardRequests.at(-1);
  assert.deepEqual({ ...oldDashboardRequest.query }, { ...backFilled, batch_ref: batchOne }, 'Refresh reads the back-filled range');
  dashboardProps = { ...dashboardProps, issueBatchRef: batchTwo, selectedBatch: batchTwo }; dashboardTree = renderDashboard();
  assert(!find(dashboardTree, 'dashboard-batches'), 'Changing the issue hides the previous batch result immediately');
  assert.equal(oldDashboardRequest.signal.aborted, true, 'Changing the issue aborts the read for the previous batch');
  await settleDashboard(); const currentDashboardRequest = dashboardRequests.at(-1); dashboardTree = await completeDashboard(currentDashboardRequest);
  assertDashboardBatch(dashboardTree, currentDashboardRequest, batchTwo);
  assert.equal(dashboardStates.at(-1).caption.name, '原算法');
  dashboardTree = await completeDashboard(oldDashboardRequest); assertDashboardBatch(dashboardTree, currentDashboardRequest, batchTwo);
  dashboardHooks.unmount(); dashboardHooks = hooks(); dashboardContext.React = dashboardHooks.React;
  dashboardProps = { ...dashboardProps, initialContext: savedDashboard.context }; await settleDashboard();
  const restoredDashboardRequest = dashboardRequests.at(-1); dashboardTree = await completeDashboard(restoredDashboardRequest);
  assertDashboardBatch(dashboardTree, restoredDashboardRequest, batchTwo);
  dashboardProps = { ...dashboardProps, issueBatchRef: null, selectedBatch: batchOne }; await settleDashboard();
  const wholeDashboardRequest = dashboardRequests.at(-1); dashboardTree = await completeDashboard(wholeDashboardRequest);
  assert.equal(dashboardRequests.length, 5, 'Each read issues one complete comparison request');
  assert.equal(dashboardFetch.calls.filter(call => call.path.endsWith('/workspace')).length, 0, 'Missing range never reads the full candidate workspace');
  assert.deepEqual({ ...wholeDashboardRequest.query }, backFilled);
  assert(!find(dashboardTree, 'reference', props => props.entries && '原问题批次编号' in props.entries), '没有原问题批次时不显示原问题批次编号');
  assert.deepEqual(Array.from(find(dashboardTree, 'dashboard-batches').data.batches, row => row.batch_id), ['DC-01', 'DC-02']);
  assert.equal(find(dashboardTree, 'dashboard-batches').selected, batchOne, 'General catalog highlighting keeps its parent selection without narrowing the request');
  assert.deepEqual(dashboardStates.at(-1).context, dashboardChoice);
  // 读取失败后撤下比较结果；重试期间不把出错前的结果闪回来，读回后才显示。
  find(dashboardTree, 'button', props => props['aria-label'] === '刷新候选方案比较').onClick(); dashboardTree = await settleDashboard();
  assert(!find(dashboardTree, 'dashboard-batches'), 'Refreshing hides the previous comparison while it reads');
  dashboardRequests.at(-1).resolve(json(failure('invalid_input', '比较范围已失效，请重新选择候选方案。'), 422)); dashboardTree = await settleDashboard();
  assert.equal(find(dashboardTree, 'error', props => props.error).error.message, '比较范围已失效，请重新选择候选方案。');
  assert(!find(dashboardTree, 'dashboard-batches'), 'A failed read keeps the earlier comparison off screen');
  find(dashboardTree, 'button', props => props['aria-label'] === '刷新候选方案比较').onClick(); dashboardTree = await settleDashboard();
  assert(!find(dashboardTree, 'dashboard-batches'), 'Retrying does not flash the comparison read before the failure');
  assert(!find(dashboardTree, 'error', props => props.error), 'Retrying clears the previous failure');
  assert.equal(dashboardRequests.length, 7);
  dashboardTree = await completeDashboard(dashboardRequests.at(-1));
  assert.deepEqual(Array.from(find(dashboardTree, 'dashboard-batches').data.batches, row => row.batch_id), ['DC-01', 'DC-02']);
  dashboardHooks.unmount();

  // 系统管理概况读取走真实 useQuery，只替换网络应答：重新检查时中止旧读取，期间继续显示上一次结果、导出不可点；
  // 出错后撤下旧结果，重试期间不闪回；暂停读取期间不拿上一次结果顶替，恢复后重读。
  const liveHooks = hooks(), liveCalls = [];
  const liveStubs = { 'shared/ui/Button.jsx': { ControlButton: 'control-button' }, 'shared/ui/Metric.jsx': { MetricStrip: 'metric-strip', Metric: 'metric' },
    'shared/ui/icons.jsx': { SMIcon: 'icon' }, 'shell/SystemManagementScreen.jsx': { SMStatus: 'sm-status', SMUnavailable: 'sm-unavailable', SMExport: 'sm-export' },
    'shared/runtime/environment.js': { inspectEnvironment: () => ({ checks: [], checkedAt: '2026-10-26T08:00:00Z' }) }, 'shared/runtime/theme.js': { set() {} },
    'SystemMaintenanceAPI.js': { pageContext: () => ({ tab: 'overview', page_size: 20, records: {} }) }, 'SystemMaintenanceWorkspace.jsx': 'maintenance',
    'WorkbenchDensity.js': { get: () => ({ density: 'comfortable' }), subscribe: () => () => {}, set() {} }, 'WorkbenchPageContext.jsx': { useSnapshot() {} },
    'WorkbenchGuards.js': { confirmLeave: async () => true }, 'WorkbenchFormat.js': { dateTime: String, instant: String },
    'WorkbenchReferences.jsx': { WorkbenchError: 'workbench-error' } };
  const liveContext = vm.createContext({ window: {}, __wbStubs: liveStubs, React: liveHooks.React, AbortController });
  withTransport(liveContext, { 'GET /api/workbench/v1/system/overview': call => new Promise(resolve => liveCalls.push({ signal: call.signal, resolve })) });
  const SystemLive = load(liveContext, 'SystemLive.jsx').SystemLive;
  const liveProps = { boot: { overview_url: '/api/workbench/v1/system/overview', instance_label: '本机实例' }, theme: 'light', initialContext: {} };
  const renderLive = () => { const tree = liveHooks.render(() => SystemLive(liveProps)); liveHooks.flush(); return tree; };
  const settleLive = async () => { renderLive(); for (let i = 0; i < 4; i++) await turns(); return renderLive(); };
  const livePayload = asOf => envelope({ database: { state: 'available' }, backups: { state: 'available', count: 0, message: '' },
    logs: { state: 'available', operation_record_count: 0, message: '' }, config: { state: 'available', values: null, message: '' }, maintenance: { jobs: [] } }, { as_of: asOf });
  const liveSource = tree => find(tree, 'span', props => props.className === 'sm-source-note').children.join('');
  const liveReading = tree => find(tree, 'metric', props => props.label === '本机数据读取').value;
  const liveExport = tree => find(tree, 'sm-export').disabled;
  const liveButton = (tree, label) => find(tree, 'control-button', props => props['aria-label'] === label || props.children.flat(Infinity).includes(label));
  let liveTree = renderLive();
  assert.equal(liveCalls.length, 0, '维护状态没确认前不读'); assert.equal(liveReading(liveTree), '读取已暂停');
  find(liveTree, 'maintenance').onReadSuspendedChange(false, ''); liveTree = await settleLive();
  assert.equal(liveCalls.length, 1); assert.equal(liveReading(liveTree), '读取中');
  liveCalls[0].resolve(livePayload('2026-10-26T08:00:00')); liveTree = await settleLive();
  assert(liveSource(liveTree).includes('2026-10-26T08:00:00')); assert.equal(liveExport(liveTree), false);
  liveButton(liveTree, '重新检查').onClick(); liveTree = await settleLive();
  assert.equal(liveCalls.length, 2); assert(liveSource(liveTree).includes('2026-10-26T08:00:00'), '重新检查期间继续显示上一次结果');
  assert.equal(liveExport(liveTree), true, '重新检查期间还没有当前结果，导出不可点');
  liveButton(liveTree, '重新检查').onClick(); liveTree = renderLive();
  assert.equal(liveCalls[1].signal.aborted, true, '再次重新检查中止上一轮读取');
  liveTree = await settleLive(); liveCalls[1].resolve(livePayload('2026-10-26T09:00:00'));
  liveCalls[2].resolve(json(failure('storage_failure', '本机状态接口未连接，请重试。'), 503)); liveTree = await settleLive();
  assert.equal(find(liveTree, 'workbench-error').error.message, '本机状态接口未连接，请重试。');
  assert(!liveSource(liveTree).includes('2026-10-26T'), '出错后撤下上一次结果，晚到的上一轮应答也不上屏'); assert.equal(liveReading(liveTree), '读取失败');
  liveButton(liveTree, '重试').onClick(); liveTree = await settleLive();
  assert.equal(liveCalls.length, 4); assert(liveSource(liveTree).endsWith('尚未完成读取'), '重试期间不闪回出错前的结果');
  liveCalls[3].resolve(livePayload('2026-10-26T10:00:00')); liveTree = await settleLive();
  assert(liveSource(liveTree).includes('2026-10-26T10:00:00'));
  find(liveTree, 'maintenance').onReadSuspendedChange(true, '正在确认恢复结果。'); liveTree = await settleLive();
  assert(liveSource(liveTree).endsWith('尚未完成读取'), '暂停读取期间不拿上一次结果顶替'); assert.equal(liveExport(liveTree), true);
  assert.equal(liveReading(liveTree), '读取已暂停'); assert.equal(liveCalls.length, 4);
  find(liveTree, 'maintenance').onReadSuspendedChange(false, ''); liveTree = await settleLive();
  assert.equal(liveCalls.length, 5, '恢复后重读'); assert(liveSource(liveTree).endsWith('尚未完成读取'));
  liveHooks.unmount(); assert.equal(liveCalls[4].signal.aborted, true);

  // A narrower plan scope starts on its first analysis page; stale remembered pages still show available rows.
  const planHooks = hooks(), timeScope = { range_start: '2026-10-12T08:00:00', range_end: '2026-10-14T18:00:00' };
  const planData = { plan: { plan_ref: planA, display_name: '正式计划', kind: 'official', version: 1, is_current_official: true },
    scope: { range_start: null }, time_scope: timeScope, plan_span: { start: timeScope.range_start, end: timeScope.range_end, end_inclusive: true },
    task_count: 0, tasks: [], resources: [], provenance: {}, gantt_graph: unavailableGraph(), projections: { calendar: { resources: [] }, occupancy: { resources: [] }, baseline: { state: 'unavailable' }, delivery_risks: { state: 'available', issues: [], items: [] } } };
  const planResult = { data: planData, warnings: [], meta: { snapshot_ref: 'plan-snapshot' } };
  const planRead = { result: planResult, shown: planResult, loading: false, error: null, reload() {} };
  const planStubs = { 'PlanContract.js': { workspaceScope: (_, value) => value, checkRange() {} },
    'shared/session/query.js': { useQuery: () => planRead },
    'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues' },
    'PlanCatalogUI.jsx': { Catalog: 'catalog', useCatalog: () => ({}) },
    'WorkbenchFormat.js': {
      compactRange: () => { throw new Error('PlanWorkspace must reuse rangeParts instead of calling compactRange again'); },
      rangeParts: (start, end) => ({ startExact: String(start), endExact: String(end), text: '时间范围', title: start + ' 至 ' + end }),
      dateTime: String,
    }, 'WorkbenchDatePickerModel.js': { factoryTime: value => value },
    'WorkbenchTerms.js': { current_official: '当前正式计划', plan_version: String }, 'FieldContract.js': { quantityReasons: {} },
    'PlanDetailsUI.jsx': { TaskDetail: 'task-detail', ProjectionTables: 'projection-tables', Conflicts: 'conflicts' },
    'WorkbenchPageContext.jsx': { useSnapshot() {} }, 'WorkbenchCaption.jsx': { useCaption() {} }, 'WorkbenchControls.jsx': { Pager: 'pager', EmptyState: 'empty' } };
  const planContext = vm.createContext({ window: {}, __wbStubs: planStubs, React: planHooks.React });
  load(planContext, 'GanttGraph.js'); const PlanGanttModel = load(planContext, 'PlanGanttModel.js'); Object.assign(PlanGanttModel, { names: () => new Map(), timeLabel: String, number: String });
  load(planContext, 'shared/session/result-slice.js'); const PlanWorkspace = load(planContext, 'PlanWorkspace.jsx');
  const planScopePage = planPage(planContext, PlanWorkspace), planScopeProps = { initialContext: { plan_ref: planA, projection_page: 3 }, renderTrial: () => null };
  const renderPlan = () => planScopePage.render(planScopeProps);
  let planTree = renderPlan(); assert.equal(find(planTree, 'projection-tables').page, 3);
  find(find(planTree, 'catalog').actions, 'button').onClick(); planTree = renderPlan();
  find(planTree, 'form').onSubmit({ preventDefault() {} }); planTree = renderPlan();
  assert.equal(find(planTree, 'projection-tables').page, 3, 'Applying the same range preserves the current analysis page');
  find(find(planTree, 'catalog').actions, 'button').onClick(); planTree = renderPlan();
  find(planTree, 'input', props => props['aria-label'] === '读取开始时间').onChange({ target: { value: '2026-10-13T08:00:00' } });
  planTree = renderPlan(); find(planTree, 'form').onSubmit({ preventDefault() {} }); planTree = renderPlan();
  assert.equal(find(planTree, 'projection-tables').page, 0);
  planData.projections.delivery_risks.items = [{ batch_ref: 'batch-1', batch_id: 'B-01', part_no: 'P-01', part_label: '轴',
    due_date: null, completion_state: 'complete', risk: 'on_time', unscheduled_operation_count: 0, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, issues: [] }];
  Object.assign(planStubs['WorkbenchTerms.js'], { delivery_risks: { on_time: '准时' }, delivery_completion_states: { complete: '已排齐' }, due_date: () => '未指定',
    has_actual_delivery: () => false, is_actual_delivery: () => false, finish_label: hasActual => hasActual ? '完工时间' : '预计完工',
    delivery_completion_label: () => '已排齐', delivery_risk_label: () => '准时', overdue_label: () => '预计超期批次' });
  const PlanDetailsUI = load(planContext, 'PlanDetailsUI.jsx');
  const planTaskFacts = PlanGanttModel.prepareTasks(planData);
  const projection = planHooks.render(() => PlanDetailsUI.ProjectionTables({ data: planData, prepared: PlanGanttModel.combinePrepared(planTaskFacts, PlanGanttModel.prepareBaseline(planData, planTaskFacts), PlanGanttModel.prepareOccupancy(planData, null)), tab: 'risk', page: 3, onPage() {}, onTab() {}, onBatch() {} }));
  assert.equal(find(projection, 'pager').page, 1); assert(find(projection, 'button', props => props.children.includes('B-01')));
  assert(!find(projection, 'empty'), '有数据时不显示空表提示');

  {
  // A route outside the loaded tasks uses the complete graph to perform one bounded read.
  const requests = [], ref = number => number.toString(16).padStart(48, '0');
  let routeCatalog = null;
  const tasks = [
    { task_ref: ref(1), operation_ref: ref(11), start: '2026-10-12T08:00:00', end: '2026-10-12T09:00:00' },
    { task_ref: ref(2), operation_ref: ref(12), start: '2026-10-15T23:00:00.123456', end: '2026-10-16T00:00:00.654321' },
    { task_ref: ref(3), operation_ref: ref(13), start: '2026-12-31T23:59:59.999999', end: '2026-12-31T23:59:59.999999', event_kind: 'point', duration_seconds: 0, occupies_resources: false }
  ].map(task => ({ ...task, batch_id: 'ROUTE', piece_id: null, sequence: 1, process_label: '路线工序', machine_ref: null, operator_ref: null, occupied_segments: [] }));
  const graph = { state: 'available', reason: null, scope: 'full_plan', nodes: tasks.map(task => ({ ...task, predecessor_operation_refs: [] })), critical_task_refs: [], critical_edges: [] };
  const routeStubs = { 'PlanContract.js': { workspaceScope: (_, scope) => scope },
    'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues' }, 'PlanCatalogUI.jsx': { Catalog: 'catalog', useCatalog: options => { routeCatalog = options; return {}; } },
    'PlanDetailsUI.jsx': { TaskDetail: 'task-detail', ProjectionTables: 'projection-tables', Conflicts: 'conflicts' },
    'PlanGantt.jsx': { default: 'plan-gantt', PlanGantt: 'plan-gantt', PlanGanttSource: 'plan-source' }, 'PlanExportUI.jsx': 'plan-export',
    'WorkbenchTerms.js': { current_official: '当前正式计划', plan_version: String }, 'FieldContract.js': { quantityReasons: {} }, 'WorkbenchPageContext.jsx': { useSnapshot() {} }, 'WorkbenchCaption.jsx': { useCaption() {} }, 'WorkbenchControls.jsx': { EmptyState: 'empty' } };
  let routeDateParses = 0, currentTaskDateParses = 0;
  const currentTaskTimestamps = new Set([timeScope.range_start, timeScope.range_end, ...tasks.flatMap(task => [task.start, task.end])].map(value => value.slice(0, 19) + 'Z'));
  class RouteCountingDate extends Date {
    static parse(value) {
      routeDateParses++;
      if (currentTaskTimestamps.has(value)) currentTaskDateParses++;
      return Date.parse(value);
    }
  }
  const routeWindow = {};
  const routeContext = vm.createContext({ window: routeWindow, __wbStubs: routeStubs, React: null, AbortController, DOMException, Date: RouteCountingDate });
  for (const name of ['shared/session/query.js', 'shared/session/result-slice.js', 'WorkbenchFormat.js', 'WorkbenchDatePickerModel.js', 'PointContract.js', 'GanttGraph.js', 'PlanContract.js', 'PlanGanttModel.js']) load(routeContext, name);
  const RouteGraph = mod(routeContext, 'GanttGraph.js'), RoutePlanGanttModel = mod(routeContext, 'PlanGanttModel.js');
  const createRouteGraph = RouteGraph.create; let routeGraphBuilds = 0, groupPreparedCalls = 0, groupBaselineCalls = 0;
  RouteGraph.create = graph => { routeGraphBuilds++; return createRouteGraph(graph); };
  const origGroupPrepared = RoutePlanGanttModel.groupPrepared, origGroupBaseline = RoutePlanGanttModel.groupBaseline;
  RoutePlanGanttModel.groupPrepared = (...args) => { groupPreparedCalls++; return origGroupPrepared(...args); };
  RoutePlanGanttModel.groupBaseline = (...args) => { groupBaselineCalls++; return origGroupBaseline(...args); };
  const RoutePlanWorkspace = load(routeContext, 'PlanWorkspace.jsx');
  // Workspace-ownership check: the plan read's own validation runs in plan_transport_probe, fed real backend DTOs by plan_transport_support.run_probe; here only its answers are counted.
  const routePlanApi = { async workspace(_plan, scope) {
    requests.push(JSON.parse(JSON.stringify(scope)));
    const task = tasks.find(task => task.start === scope.range_start) || tasks[0];
    const effectiveScope = scope.range_start ? scope : timeScope;
    return { warnings: [], meta: { snapshot_ref: 'route-' + requests.length }, data: { ...planData,
      plan: { ...planData.plan, plan_ref: _plan }, scope,
      tasks: [task], task_count: 1, gantt_graph: graph, time_scope: effectiveScope } };
  } };
  stub(routeContext, { 'PlanAPI.js': routePlanApi });
  const routeProps = { view: 'gantt', renderTrial: () => null, initialContext: { plan_ref: planA, selected_task_ref: tasks[0].task_ref, range_start: tasks[0].start, range_end: tasks[0].end } };
  const routePage = planPage(routeContext, RoutePlanWorkspace);
  const settleRoute = async () => { let tree; for (let index = 0; index < 4; index++) { tree = routePage.render(routeProps); routePage.flush(); await turns(); } return tree; };
  let routeTree = await settleRoute(); assert.equal(requests.length, 1); assert.equal(routeGraphBuilds, 1);
  assert.strictEqual(find(routeTree, 'plan-gantt').prepared, find(routeTree, 'task-detail').prepared, 'Drawing and details receive the original preparation object');
  assert.strictEqual(find(routeTree, 'plan-gantt').graph, find(routeTree, 'task-detail').graph, 'Drawing and details receive the independent graph index');
  assert.equal(find(routeTree, 'plan-gantt').prepared.graph, undefined);
  find(routeTree, 'task-detail').onRelated(tasks[1].task_ref); routeTree = await settleRoute();
  assert.equal(requests.length, 2); assert.equal(routeGraphBuilds, 2); assert.deepEqual(requests[1], { range_start: tasks[1].start, range_end: tasks[1].end });
  assert.equal(find(routeTree, 'task-detail').selected.task.task_ref, tasks[1].task_ref);
  find(routeTree, 'task-detail').onRelated(tasks[2].task_ref); routeTree = await settleRoute();
  assert.equal(requests.length, 3); assert.equal(routeGraphBuilds, 3); assert.deepEqual(requests[2], { range_start: tasks[2].start, range_end: '2027-01-01T00:00:00' });
  assert.equal(find(routeTree, 'task-detail').selected.task.task_ref, tasks[2].task_ref);
  const beforeLocal = requests.length; find(routeTree, 'task-detail').onRelated(tasks[2].task_ref); await settleRoute();
  assert.equal(requests.length, beforeLocal, 'Locating a loaded node uses its existing task without reading');
  assert.equal(routeGraphBuilds, 3, 'The workspace prepares the graph once per successful result; local selection reuses it');
  let baselineCalls = 0, failBaseline = false, lastSnapshot = null, parsesAtBaselineStart = 0;
  routeStubs['WorkbenchPageContext.jsx'].useSnapshot = (value, ready) => { if (ready) lastSnapshot = value; };
  routePlanApi.baseline = async (_plan, scope) => {
    baselineCalls++;
    parsesAtBaselineStart = currentTaskDateParses;
    if (failBaseline) throw new Error('原安排读取失败');
    assert.equal(scope.snapshot_ref, 'route-' + requests.length);
    return { data: { items: [{ operation_ref: tasks[0].operation_ref, change: 'changed', changed_fields: ['start'],
      before: { ...tasks[0], start: '2026-10-12T06:00:00', end: '2026-10-12T07:00:00' }, after: tasks[0], before_in_scope: true, after_in_scope: true }] } };
  };
  planData.projections.baseline = { state: 'available', items: [], item_count: 1, items_complete: false };
  find(routeTree, 'task-detail').onRelated(tasks[0].task_ref); routeTree = await settleRoute();
  assert.equal(baselineCalls, 1, 'Opening details on an available summary baseline fetches baseline items once');
  assert.equal(currentTaskDateParses - parsesAtBaselineStart, 0, 'On-demand baseline preparation reuses current task timestamps without re-parsing');
  assert.equal(find(routeTree, 'task-detail').prepared.baselineLoaded, true);
  await settleRoute();
  assert.equal(baselineCalls, 1, 'Subsequent renders reuse the loaded baseline items for the same workspace result');
  find(routeTree, 'plan-gantt').baselineSlice.request(); routeTree = await settleRoute();
  assert.equal(baselineCalls, 1);
  const planASession = routePage.inner;
  assert.equal(find(routeTree, 'plan-gantt').prepared.baselineLoaded, true); assert(find(routeTree, 'plan-gantt').selected);
  routeCatalog.onSelect({ plan_ref: planB, display_name: '计划 B' }); routeTree = await settleRoute();
  assert.notStrictEqual(routePage.inner, planASession, 'Choosing another plan rebuilds the session by plan identity');
  assert.equal(JSON.stringify(routePage.session.initialContext), JSON.stringify({ plan_ref: planB }), 'The new session is seeded without the old plan range and focus');
  assert.deepEqual(requests.at(-1), {}, 'The chosen plan is read in full');
  assert.equal(find(routeTree, 'plan-gantt').data.plan.plan_ref, planB);
  assert.equal(find(routeTree, 'plan-gantt').selected, null, 'The old selection does not survive the plan switch');
  assert.equal(find(routeTree, 'plan-gantt').prepared.baselineLoaded, false, 'The old baseline slice does not survive the plan switch');
  assert(!find(routeTree, 'task-detail'), '换计划后不保留旧计划的工序详情');
  assert.equal(baselineCalls, 1, 'Switching to Plan B without details open or Gantt baseline active does not fetch Plan B baseline');
  failBaseline = true;
  find(routeTree, 'plan-gantt').baselineSlice.request(); routeTree = await settleRoute();
  assert.equal(baselineCalls, 2);
  assert.equal(find(routeTree, 'plan-gantt').baselineSlice.error.message, '原安排读取失败');
  assert.equal(find(routeTree, 'plan-gantt').prepared.baselineLoaded, false);
  const ganttHooks = hooks();
  Object.assign(routeStubs['ResourceControls.jsx'], { Icon: 'icon', TimelineZoom: 'plan-zoom', timelineZoomKey: () => null });
  Object.assign(routeStubs['WorkbenchControls.jsx'], { usePrintLayout: () => false });
  routeWindow.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  stub(routeContext, {
    'GanttPresentation.js': { axis: () => ({ ticks: [] }), laneResource: () => '', taskLines: () => ({ primary: '路线工序', secondary: '' }) },
    'GanttPresentationUI.jsx': { useExpanded: () => ({ expanded: false, toggle() {} }), Axis: 'axis' },
    'GanttGraphLayer.jsx': { Controls: 'graph-controls', Lines: 'graph-lines' },
    'PlanGanttCanvas.jsx': { DenseRow: 'dense-row', Overview: 'overview' }
  });
  Object.assign(routeContext, { ResizeObserver: class { observe() {} disconnect() {} }, requestAnimationFrame: () => 1, cancelAnimationFrame() {} });
  load(routeContext, 'PointGanttModel.js'); const RoutePlanGantt = load(routeContext, 'PlanGantt.jsx').PlanGantt;
  const renderGantt = () => {
    const ganttProps = find(routeTree, 'plan-gantt') || find(routeTree, RoutePlanGantt);
    routeContext.React = ganttHooks.React;
    const tree = ganttHooks.render(() => RoutePlanGantt(ganttProps));
    find(tree, 'div', props => props.className === 'plan-board').ref.current = { scrollLeft: 0, scrollTop: 0, clientWidth: 1000, clientHeight: 440 };
    ganttHooks.flush();
    return tree;
  };
  let ganttTree = renderGantt();
  find(ganttTree, 'input', props => props['aria-label'] === '只看有变化的工序').onChange({ target: { checked: true } });
  find(ganttTree, 'input', props => props['aria-label'] === '显示原安排').onChange({ target: { checked: true } });
  ganttTree = renderGantt();
  assert(find(ganttTree, 'div', props => props['data-gantt-row-kind'] === 'current'), 'Unloaded failed baseline does not filter current Gantt tasks to zero');
  assert(!find(ganttTree, 'empty'), '原安排读取失败不让当前甘特显示空状态');
  assert.equal(find(ganttTree, 'error').error.message, '原安排读取失败');
  const groupsBeforeBaselineRetry = groupPreparedCalls, baselineGroupsBeforeRetry = groupBaselineCalls;
  failBaseline = false;
  find(ganttTree, 'button', props => Array.isArray(props.children) && props.children.includes('重试加载原安排')).onClick();
  routeTree = await settleRoute();
  assert.equal(baselineCalls, 3, 'Retry button on PlanGantt triggers baseline reload');
  ganttTree = renderGantt();
  assert.equal(groupPreparedCalls, groupsBeforeBaselineRetry, 'Loading baseline items does not re-run groupPrepared for current task lanes');
  assert.equal(groupBaselineCalls, baselineGroupsBeforeRetry + 1, 'Loading baseline items groups baseline lanes once');
  assert(find(ganttTree, 'div', props => props['data-gantt-row-kind'] === 'original'), 'Loaded baseline renders original lane');
  const groupsBeforeBaselineToggle = groupPreparedCalls, baselineGroupsBeforeToggle = groupBaselineCalls;
  find(ganttTree, 'input', props => props['aria-label'] === '显示原安排').onChange({ target: { checked: false } });
  ganttTree = renderGantt();
  assert(!find(ganttTree, 'div', props => props['data-gantt-row-kind'] === 'original'), 'Hiding baseline removes original lane');
  find(ganttTree, 'input', props => props['aria-label'] === '显示原安排').onChange({ target: { checked: true } });
  ganttTree = renderGantt();
  assert(find(ganttTree, 'div', props => props['data-gantt-row-kind'] === 'original'), 'Re-showing baseline restores original lane');
  assert.equal(groupBaselineCalls - baselineGroupsBeforeToggle, 0, 'Toggling loaded baseline show -> hide -> show reuses cached baseline lanes with 0 groupBaseline calls');
  assert.equal(groupPreparedCalls - groupsBeforeBaselineToggle, 0, 'Toggling loaded baseline show -> hide -> show does not re-run groupPrepared');
  ganttHooks.unmount();
  // 刷新在会话内按原范围重读，不重建会话；新结果的原安排对照要重新读，旧结果的对照不带过来。
  routeTree = await settleRoute(); assert.equal(find(routeTree, RoutePlanGantt).prepared.baselineLoaded, true);
  const planBSession = routePage.inner, rangeBeforeRefresh = requests.at(-1), readsBeforeRefresh = requests.length;
  find(find(routeTree, 'catalog').actions, 'button', props => props['aria-label'] === '刷新所选计划').onClick(); routeTree = await settleRoute();
  assert.strictEqual(routePage.inner, planBSession, 'Refreshing rereads inside the same session');
  assert.equal(requests.length, readsBeforeRefresh + 1); assert.deepEqual(requests.at(-1), rangeBeforeRefresh, 'Refreshing keeps the read range');
  assert.equal(find(routeTree, RoutePlanGantt).prepared.baselineLoaded, false, 'The new result does not reuse the old baseline slice');
  assert.equal(baselineCalls, 3);
  for (const nonGanttView of ['analysis', 'delay']) {
    const restorePage = planPage(routeContext, RoutePlanWorkspace);
    failBaseline = true;
    const restoreProps = { view: nonGanttView, renderTrial: () => null, initialContext: { plan_ref: planA, selected_task_ref: tasks[0].task_ref, selected_task_side: 'before' } };
    const settleRestore = async () => { let tree; for (let index = 0; index < 4; index++) { tree = restorePage.render(restoreProps); restorePage.flush(); await turns(); } return tree; };
    let restoreTree = await settleRestore();
    assert(!find(restoreTree, 'task-detail'), '非甘特视图恢复时不打开工序详情');
    assert.equal(lastSnapshot.selected_task_ref, tasks[0].task_ref);
    assert.equal(lastSnapshot.selected_task_side, 'before');
    const readState = find(restoreTree, 'div', props => typeof props.className === 'string' && props.className.includes('plan-read-state'));
    assert(readState, 'Non-gantt view renders .plan-read-state when restoring before task fails');
    assert.equal(find({ type: 'div', props: readState }, 'error', props => props.error).error.message, '原安排读取失败');
    const retryBtn = find({ type: 'div', props: readState }, 'button', props => Array.isArray(props.children) && props.children.includes('重试加载原安排'));
    assert(retryBtn, 'Non-gantt view renders retry baseline button in .plan-read-state');
    failBaseline = false;
    retryBtn.onClick();
    restoreTree = await settleRestore();
    assert.equal(find(restoreTree, 'task-detail').selected.task.task_ref, tasks[0].task_ref);
    assert.equal(find(restoreTree, 'task-detail').selected.before, true);
    restorePage.unmount();
  }
  planData.projections.baseline = { state: 'unavailable' };
  const RealPlanGantt = RoutePlanGantt;
  stub(routeContext, { 'PlanGantt.jsx': { default: 'plan-gantt', PlanGantt: 'plan-gantt', PlanGanttSource: 'plan-source' } });
  let graphCalls = 0, capacityCalls = 0, resolveDeferredGraph = null;
  const overlapSegment = { start: tasks[0].start, end: tasks[0].end, concurrent_operations: 2, task_refs: [tasks[0].task_ref, tasks[1].task_ref] };
  routePlanApi.ganttGraph = (_plan, q) => {
    graphCalls++;
    assert.equal(q.snapshot_ref, 'route-' + requests.length);
    const payload = { data: { plan_ref: _plan, scope: {}, process_order: { state: 'available', basis: 'run_admission', issues: [] },
      gantt_graph: { ...graph, node_count: graph.nodes.length, nodes_complete: true } } };
    return resolveDeferredGraph ? new Promise(resolve => { resolveDeferredGraph = () => resolve(payload); }) : Promise.resolve(payload);
  };
  routePlanApi.capacity = async (_plan, q) => {
    capacityCalls++;
    assert.equal(q.snapshot_ref, 'route-' + requests.length);
    return { data: { plan_ref: _plan, scope: {}, time_scope: timeScope,
      calendar: { state: 'available', windows_complete: true, resources: [{ resource_ref: ref(200), kind: 'machine', label: 'M1', available_hours: 8, windows: [{ start: tasks[0].start, end: tasks[0].end, allow_normal: true, allow_urgent: true, efficiency: 1 }], issues: [] }], issues: [] },
      occupancy: { state: 'available', segments_complete: true, resources: [{ resource_ref: ref(200), kind: 'machine', label: 'M1', has_overlap: true, task_refs: [tasks[0].task_ref], conflict_segments: [overlapSegment], segments: [overlapSegment, { start: '2026-10-12T09:00:00', end: '2026-10-12T10:00:00', concurrent_operations: 1 }] }], issues: [] } } };
  };
  const summaryGraph = { state: 'available', reason: null, scope: 'full_plan', nodes: [], node_count: tasks.length, nodes_complete: false, critical_task_refs: [], critical_edges: [] };
  routePlanApi.workspace = async (_plan, scope) => {
    requests.push(JSON.parse(JSON.stringify(scope)));
    const task = tasks.find(task => task.start === scope.range_start) || tasks[0];
    const effectiveScope = scope.range_start ? scope : timeScope;
    return { warnings: [], meta: { snapshot_ref: 'route-' + requests.length }, data: { ...planData,
      plan: { ...planData.plan, plan_ref: _plan }, scope,
      tasks: [task], task_count: 1, gantt_graph: summaryGraph, time_scope: effectiveScope,
      projections: { ...planData.projections,
        calendar: { state: 'available', windows_complete: false, resources: [], issues: [] },
        occupancy: { state: 'available', segments_complete: false, resources: [{ resource_ref: ref(200), kind: 'machine', label: 'M1', has_overlap: true, task_refs: [task.task_ref], conflict_segments: [overlapSegment], segments: [overlapSegment] }], issues: [] } } } };
  };
  const onDemandPage = planPage(routeContext, RoutePlanWorkspace), onDemandGanttHooks = hooks();
  const onDemandGanttProps = { view: 'gantt', renderTrial: () => null, initialContext: { plan_ref: planA } };
  const settleOnDemand = async (props = onDemandGanttProps) => {
    let tree;
    for (let index = 0; index < 4; index++) {
      tree = onDemandPage.render(props);
      onDemandPage.flush();
      await turns();
    }
    return tree;
  };
  resolveDeferredGraph = true;
  let onDemandTree = await settleOnDemand();
  assert.equal(graphCalls, 1, 'Gantt view automatically requests incomplete gantt_graph once');
  const renderOnDemandGantt = tree => {
    const props = find(tree, 'plan-gantt');
    routeContext.React = onDemandGanttHooks.React;
    const ganttNode = onDemandGanttHooks.render(() => RealPlanGantt(props));
    find(ganttNode, 'div', props => props.className === 'plan-board').ref.current = { scrollLeft: 0, scrollTop: 0, clientWidth: 1000, clientHeight: 440 };
    onDemandGanttHooks.flush();
    return ganttNode;
  };
  renderOnDemandGantt(onDemandTree);
  const parsesBeforeGraphResolve = routeDateParses, groupsBeforeGraphResolve = groupPreparedCalls;
  resolveDeferredGraph();
  resolveDeferredGraph = null;
  onDemandTree = await settleOnDemand();
  renderOnDemandGantt(onDemandTree);
  assert.equal(routeDateParses, parsesBeforeGraphResolve, 'Loading ganttGraph on demand triggers 0 extra Date.parse calls');
  assert.equal(groupPreparedCalls, groupsBeforeGraphResolve, 'Loading ganttGraph on demand triggers 0 extra M.groupPrepared calls');
  assert.equal(capacityCalls, 0, 'Gantt view does not load capacity windows');
  assert.equal(find(onDemandTree, 'plan-gantt').data.gantt_graph.nodes_complete, true);
  assert.equal(find(onDemandTree, 'plan-gantt').graph.nodes.size, tasks.length);
  onDemandGanttHooks.unmount();
  onDemandTree = await settleOnDemand({ view: 'analysis', renderTrial: () => null, initialContext: { plan_ref: planA } });
  assert.equal(capacityCalls, 0, 'Analysis risk tab does not load capacity windows');
  const parsesBeforeCapacity = routeDateParses;
  find(onDemandTree, 'projection-tables').onTab('calendar');
  onDemandTree = await settleOnDemand({ view: 'analysis', renderTrial: () => null, initialContext: { plan_ref: planA } });
  assert.equal(capacityCalls, 1, 'Switching to calendar tab loads capacity windows once');
  assert.equal(routeDateParses, parsesBeforeCapacity, 'Loading capacity on demand reuses task and overlap-segment timestamps with 0 extra Date.parse calls');
  assert.equal(find(onDemandTree, 'projection-tables').data.projections.calendar.windows_complete, true);
  onDemandPage.unmount();
  const delayPage = planPage(routeContext, RoutePlanWorkspace);
  const settleDelay = async (props = { view: 'delay', renderTrial: () => null, initialContext: { plan_ref: planA } }) => {
    let tree;
    for (let index = 0; index < 4; index++) { tree = delayPage.render(props); delayPage.flush(); await turns(); }
    return tree;
  };
  let delayTree = await settleDelay();
  assert.equal(capacityCalls, 1, 'Delay risk tab does not load capacity windows');
  find(delayTree, 'projection-tables').onTab('calendar');
  delayTree = await settleDelay();
  assert.equal(capacityCalls, 2, 'Switching to calendar tab in delay view loads capacity windows once');
  assert.equal(find(delayTree, 'projection-tables').data.projections.calendar.windows_complete, true);
  delayPage.unmount();
  routePage.unmount();
  }

  {
  // useResultSlice：分片依附结果对象身份。同一计划重读期间展示旧分片、不显示旧错误；结果换身份时取消在途读取，晚到的响应不写入。
  const sliceHooks = hooks(), sliceContext = vm.createContext({ window: {}, React: sliceHooks.React, AbortController, DOMException });
  const Slice = load(sliceContext, 'shared/session/result-slice.js');
  const loads = [], loadSlice = signal => new Promise((resolve, reject) => loads.push({ signal, resolve, reject }));
  const one = { id: 'one' }, two = { id: 'two' }, three = { id: 'three' };
  let sliceRead = { result: one, shown: one };
  const sliceState = () => sliceHooks.render(() => Slice.useResultSlice(sliceRead, { when: () => true, load: loadSlice }));
  const settleSlice = async () => { sliceState(); sliceHooks.flush(); await turns(); return sliceState(); };
  let slice = await settleSlice();
  assert.equal(loads.length, 1); assert.equal(slice.loading, true); assert.equal(slice.value, null);
  loads[0].resolve('one-slice'); slice = await settleSlice();
  assert.equal(slice.value, 'one-slice'); assert.equal(slice.loading, false); assert.equal(loads.length, 1);
  sliceRead = { result: null, shown: one }; slice = await settleSlice();
  assert.equal(slice.value, 'one-slice', 'A same-plan reread keeps showing the slice of the shown result');
  assert.equal(slice.loading, false); assert.equal(loads.length, 1, 'No slice read starts without a current result');
  sliceRead = { result: two, shown: two }; slice = await settleSlice();
  assert.equal(slice.value, null, 'A new result object invalidates the old slice'); assert.equal(slice.loading, true); assert.equal(loads.length, 2);
  loads[1].reject(new Error('分片读取失败')); slice = await settleSlice();
  assert.equal(slice.error.message, '分片读取失败'); assert.equal(loads.length, 2, 'A failed slice waits for request() before reading again');
  sliceRead = { result: null, shown: two }; slice = await settleSlice();
  assert.equal(slice.error, null, 'A reread does not show the error of the previous result'); assert.equal(slice.loading, false);
  sliceRead = { result: three, shown: three }; slice = await settleSlice(); assert.equal(loads.length, 3);
  const late = loads[2];
  sliceRead = { result: one, shown: one }; slice = await settleSlice();
  assert.equal(late.signal.aborted, true, 'Changing the result identity cancels the in-flight slice read'); assert.equal(loads.length, 4);
  late.resolve('three-slice'); slice = await settleSlice();
  assert.equal(slice.value, null, 'A late response for the old result is not written'); assert.equal(slice.loading, true);
  loads[3].resolve('one-again'); slice = await settleSlice(); assert.equal(slice.value, 'one-again');
  sliceRead = { result: two, shown: two }; slice = await settleSlice(); assert.equal(loads.length, 5);
  sliceHooks.unmount(); assert.equal(loads[4].signal.aborted, true, 'Unmounting cancels the in-flight slice read');

  // 要 request() 才读的分片：请求前不读；重复请求不另起读取；出错后 request() 重试；读取被别处取消（AbortError）不记为错误。
  const askHooks = hooks(), askContext = vm.createContext({ window: {}, React: askHooks.React, AbortController, DOMException });
  const AskSlice = load(askContext, 'shared/session/result-slice.js'), asked = [], askRead = { result: one, shown: one };
  const askState = () => askHooks.render(() => AskSlice.useResultSlice(askRead, { when: requested => requested,
    load: signal => new Promise((resolve, reject) => asked.push({ signal, resolve, reject })) }));
  const settleAsk = async () => { askState(); askHooks.flush(); await turns(); return askState(); };
  let ask = await settleAsk(); assert.equal(asked.length, 0, 'A slice that needs request() does not read before it');
  ask.request(); ask = await settleAsk(); assert.equal(asked.length, 1); assert.equal(ask.loading, true);
  ask.request(); ask = await settleAsk(); assert.equal(asked.length, 1, 'Repeating request() while reading does not start another read');
  asked[0].reject(new Error('原安排读取失败')); ask = await settleAsk(); assert.equal(ask.error.message, '原安排读取失败');
  ask.request(); ask = await settleAsk(); assert.equal(ask.error, null); assert.equal(asked.length, 2, 'request() retries after an error');
  asked[1].reject(new DOMException('筛选条件已更新，前一次读取已取消。', 'AbortError')); ask = await settleAsk();
  assert.equal(ask.error, null, 'AbortError is not recorded as a slice error'); askHooks.unmount();
  }

  {
  // 换计划按计划身份重建会话；目录状态留在外层：从目录第 2 页选计划后，目录页码和下拉显示不变，也不重复读目录。
  const ref = number => number.toString(16).padStart(48, '0'), catalogReads = [], workspaceReads = [];
  const catalogPlan = number => ({ plan_ref: ref(number), display_name: '正式采用方案', version: number, kind: 'official', is_current_official: number === 4 });
  const catalogStubs = { 'PlanContract.js': { workspaceScope: (_, scope) => scope },
    'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues' },
    'PlanDetailsUI.jsx': { TaskDetail: 'task-detail', ProjectionTables: 'projection-tables', Conflicts: 'conflicts', Facts: 'facts' },
    'PlanGantt.jsx': { default: 'plan-gantt', PlanGantt: 'plan-gantt', PlanGanttSource: 'plan-source' }, 'PlanExportUI.jsx': 'plan-export',
    'WorkbenchReferences.jsx': { default: 'reference', WorkbenchReference: 'reference' },
    'WorkbenchTerms.js': { current_official: '当前正式', historical_official: '历史正式', plan_version: v => '正式 v' + v },
    'WorkbenchPageContext.jsx': { useSnapshot() {} }, 'WorkbenchCaption.jsx': { useCaption() {} },
    'WorkbenchControls.jsx': { EmptyState: 'empty', Pager: 'pager' },
    'PlanAPI.js': {
      async catalog(scope) {
        catalogReads.push(JSON.parse(JSON.stringify(scope)));
        return { warnings: [], meta: { snapshot_ref: 'catalog-snapshot' }, data: scope.cursor ? { plans: [catalogPlan(2), catalogPlan(1)], page: { has_more: false, next_cursor: null } }
          : { plans: [catalogPlan(4), catalogPlan(3)], page: { has_more: true, next_cursor: 'page-2' } } };
      },
      async workspace(planRef, scope) {
        workspaceReads.push({ planRef, scope: JSON.parse(JSON.stringify(scope)) });
        return { warnings: [], meta: { snapshot_ref: 'plan-' + planRef.slice(-2), as_of: '2026-10-12T12:00:00' }, data: { ...planData,
          plan: { ...planData.plan, plan_ref: planRef }, gantt_graph: unavailableGraph(), tasks: [], task_count: 0,
          projections: { calendar: { state: 'unavailable', resources: [], issues: [] }, occupancy: { state: 'available', resources: [], issues: [] },
            baseline: { state: 'unavailable' }, delivery_risks: { state: 'available', issues: [], items: [] } } } };
      } } };
  const catalogContext = vm.createContext({ window: {}, document: { activeElement: null }, __wbStubs: catalogStubs, React: null, AbortController, DOMException });
  for (const name of ['shared/session/query.js', 'shared/session/result-slice.js', 'WorkbenchFormat.js', 'WorkbenchDatePickerModel.js', 'PointContract.js', 'GanttGraph.js', 'PlanGanttModel.js', 'PlanSelectionModel.js', 'PlanCatalogUI.jsx']) load(catalogContext, name);
  const CatalogWorkspace = load(catalogContext, 'PlanWorkspace.jsx'), catalogPage = planPage(catalogContext, CatalogWorkspace);
  const catalogProps = { view: 'analysis', renderTrial: () => null, initialContext: {} };
  const settleCatalog = async () => { let tree; for (let index = 0; index < 4; index++) { tree = catalogPage.render(catalogProps); catalogPage.flush(); await turns(); } return tree; };
  // Catalog 只按外层状态渲染、不含 hook，直接按会话树里的元素属性展开。
  const CatalogUI = mod(catalogContext, 'PlanCatalogUI.jsx'), catalogView = tree => CatalogUI.Catalog(find(tree, CatalogUI.Catalog));
  const picker = tree => find(catalogView(tree), 'select', props => props['aria-label'] === '切换所选计划');
  const pickerOptions = tree => picker(tree).children.flat(Infinity).filter(Boolean).map(node => [].concat(node.props.children).join(''));
  const catalogButton = (tree, label) => find(catalogView(tree), 'button', props => props['aria-label'] === label);
  let catalogTree = await settleCatalog();
  assert.equal(catalogReads.length, 1); assert.deepEqual(workspaceReads, [{ planRef: ref(4), scope: {} }], 'An empty entry auto-selects the default plan once');
  assert.equal(JSON.stringify(catalogPage.session.initialContext), JSON.stringify({ plan_ref: ref(4) }));
  assert.deepEqual(pickerOptions(catalogTree), ['请选择计划', '正式采用方案 · 正式 v4 · 当前正式', '正式采用方案 · 正式 v3']);
  find(catalogTree, 'projection-tables').onPage(2); find(catalogTree, 'projection-tables').onTab('load'); catalogTree = await settleCatalog();
  assert.equal(find(catalogTree, 'projection-tables').page, 2);
  catalogButton(catalogTree, '展开计划列表').onClick(); catalogTree = await settleCatalog();
  assert.deepEqual(Array.from(find(catalogView(catalogTree), 'thead').children[0].props.children, th => th.props.children.join('')), ['计划 / 方案', '版本', '类型']);
  assert.equal(mod(catalogContext, 'PlanSelectionModel.js').defaultPlan([]), null);
  find(catalogView(catalogTree), 'pager').onNext(); catalogTree = await settleCatalog();
  assert.equal(catalogReads.length, 2); assert.equal(find(catalogView(catalogTree), 'pager').page, 2);
  const firstSession = catalogPage.inner;
  find(catalogView(catalogTree), 'input', props => props['aria-label'] === '选择 正式采用方案 · 正式 v2').onChange(); catalogTree = await settleCatalog();
  assert.notStrictEqual(catalogPage.inner, firstSession, 'Choosing a plan rebuilds the session');
  assert.equal(JSON.stringify(catalogPage.session.initialContext), JSON.stringify({ plan_ref: ref(2) }));
  assert.deepEqual(workspaceReads.at(-1), { planRef: ref(2), scope: {} });
  assert.equal(catalogReads.length, 2, 'Choosing a plan does not read the catalog again');
  assert.equal(picker(catalogTree).value, ref(2));
  assert.deepEqual(pickerOptions(catalogTree), ['请选择计划', '正式采用方案 · 正式 v2', '正式采用方案 · 正式 v1'], 'The picker keeps listing the catalog page the plan was chosen from');
  assert.equal(find(catalogTree, 'projection-tables').page, 0, 'The analysis page belongs to the old plan');
  assert.equal(find(catalogTree, 'projection-tables').tab, 'load', 'The analysis tab is kept across plans');
  catalogButton(catalogTree, '展开计划列表').onClick(); catalogTree = await settleCatalog();
  assert.equal(find(catalogView(catalogTree), 'pager').page, 2, 'The catalog stays on the page the plan was chosen from'); assert.equal(catalogReads.length, 2);
  // 从下拉框换计划：会话重建后焦点交还新挂载的下拉框。
  const focused = [], pickerSession = catalogPage.inner;
  find(catalogTree, CatalogUI.Catalog).catalog.section.current = { querySelector: selector => ({ focus() { focused.push(selector); } }) };
  catalogContext.document.activeElement = { closest: selector => selector === '.plan-catalog-picker' ? {} : null };
  picker(catalogTree).onChange({ target: { value: ref(1) } }); catalogTree = await settleCatalog();
  assert.notStrictEqual(catalogPage.inner, pickerSession); assert.equal(picker(catalogTree).value, ref(1));
  assert.deepEqual(focused, ['[aria-label="切换所选计划"]'], 'Choosing from the picker hands focus back to the remounted picker');
  assert.equal(catalogReads.length, 2);
  catalogPage.unmount();
  }

  {
  const fileHooks = hooks(), sentTokens = [], preview = { can_confirm: true, preview_ref: 'preview', write_context: { write_token: 'p'.repeat(32) }, rows: [], summary: { total: 3, changed: 3 } };
  const command = commandStub({ phase: 'idle', stale: false, error: null, isUnconfirmed: () => false, frozen: () => null, abandon() {}, clearRejection: () => true, runRefresh: fn => fn(),
    submit: (kind, action, ref, context) => { sentTokens.push(context.write_token); } });
  const fileStubs = { 'FieldControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error', Feedback: 'feedback' } };
  const fileContext = vm.createContext({ window: { addEventListener() {}, removeEventListener() {} }, __wbStubs: fileStubs, React: fileHooks.React, AbortController });
  let previewSnapshots = [], downloadSnapshots = [], refreshCalls = 0, staleOnce = false, downloadStaleOnce = false;
  const xlsxBytes = new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0x00]);
  const { downloads } = browser(fileContext, routeFetch({
    'POST /api/workbench/v1/execution/files/preview': call => {
      previewSnapshots.push(call.body.get('snapshot_ref'));
      if (staleOnce) { staleOnce = false; return json(failure('snapshot_stale', '现场记录已变化，请刷新后重试。'), 409); }
      return envelope(preview);
    },
    'POST /api/workbench/v1/execution/files/*': call => {
      downloadSnapshots.push([call.path.split('/').at(-1), call.body.snapshot_ref]);
      if (downloadStaleOnce) { downloadStaleOnce = false; return json(failure('snapshot_stale', '现场记录已变化，请刷新后重试。'), 409); }
      return file(xlsxBytes, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', { 'Content-Disposition': 'attachment; filename="field.xlsx"' });
    },
  }));
  load(fileContext, 'shared/ui/file-input.js');
  const FieldFiles = load(fileContext, 'FieldFiles.jsx');
  const fileProps = { command, scope: {}, snapshot: 'snapshot-1', onRefreshSnapshot: async () => 'snapshot-' + (++refreshCalls + 1) };
  const renderFile = () => fileHooks.render(() => FieldFiles(fileProps));
  let fileTree = renderFile(); find(fileTree, 'input').onChange({ target: { files: [{ name: '报工.xlsx', size: 10 }] } }); fileTree = renderFile();
  await find(find(fileTree, 'modal').footer, 'button', props => props.children.includes('开始预检')).onClick(); fileTree = renderFile();
  assert.deepEqual(previewSnapshots, ['snapshot-1']);
  assert(find(fileTree, 'p', props => props.children.includes('预检通过，尚未写入报工。')));
  // 确认送出 P1，被明确判过期：命令会话交出这次终拒（实际送出的票），预检会话按票撤下这份预检，只能重新预检。
  find(find(fileTree, 'modal').footer, 'button', props => props.children.includes('确认导入')).onClick();
  assert.deepEqual(sentTokens, ['p'.repeat(32)]);
  const staleImport = Object.assign(new Error('预检之后报工记录有变化，报工还没有写入。请点「重新预检」。'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] });
  Object.assign(command, { phase: 'rejected', stale: true, error: staleImport, rejection: Object.freeze({ writeToken: sentTokens.at(-1), error: staleImport }) });
  fileTree = renderFile(); fileHooks.flush();
  assert(!find(find(fileTree, 'modal').footer, 'button', props => props.children.includes('确认导入')), 'A rejected import must be prechecked again before another confirmation');
  assert(!find(fileTree, 'p', props => props.children.includes('预检通过，尚未写入报工。')), '确认被拒后不再显示预检通过');
  // B5: stale rejection re-preview automatically refreshes snapshot before previewing.
  await find(find(fileTree, 'modal').footer, 'button', props => props.children.includes('开始预检')).onClick(); fileTree = renderFile();
  assert.equal(refreshCalls, 1); assert.equal(previewSnapshots.at(-1), 'snapshot-2');
  // 服务端复用同串票时，重新预检发布的新预检不被已处理过的那笔拒绝连坐。
  assert.equal(find(find(fileTree, 'modal').footer, 'button', props => props.children.includes('确认导入')).disabled, false);
  // B5: preview returning snapshot_stale reuses latest refreshed snapshot then refreshes and retries once.
  Object.assign(command, { phase: 'idle', stale: false, error: null, rejection: null }); staleOnce = true; fileTree = renderFile();
  await find(fileTree, 'button', props => props.children.includes('重新预检')).onClick(); fileTree = renderFile();
  assert.equal(refreshCalls, 2); assert.deepEqual(previewSnapshots.slice(-2), ['snapshot-2', 'snapshot-3']);
  // MINOR 6: template/export downloads reuse the latest refreshed snapshot and auto-retry once on snapshot_stale.
  await find(fileTree, 'button', props => props.children.includes('下载模板')).onClick(); fileTree = renderFile();
  assert.deepEqual(downloadSnapshots.at(-1), ['template', 'snapshot-3']);
  downloadStaleOnce = true;
  await find(fileTree, 'button', props => props.children.includes('导出当前范围')).onClick(); fileTree = renderFile();
  assert.equal(refreshCalls, 3); assert.deepEqual(downloadSnapshots.slice(-2), [['export', 'snapshot-3'], ['export', 'snapshot-4']]);
  assert.deepEqual(downloads.map(d => d.filename), ['field.xlsx', 'field.xlsx']);
  command.phase = 'done'; fileTree = renderFile();
  assert(!find(fileTree, 'p', props => props.children.includes('预检通过，尚未写入报工。')), '导入完成后不再显示预检通过');
  assert(find(fileTree, 'div', props => props.className === 'field-files-summary')); assert(find(fileTree, 'table'));
  assert.strictEqual(find(fileTree, 'feedback').command, command); fileHooks.unmount();
  }

  // Result/constraint/preparation task selection uses the same guarded detail-opening action.
  const trialHooks = hooks(), trialData = { draft_ref: 'draft', base: { candidate_ref: 'c'.repeat(48) },
    base_identity: { candidate_ref: 'c'.repeat(48), kind: 'candidate', display_name: '候选 2', completeness: 'complete' }, name: '试调', status: 'editing',
    baseline: { version: null }, time_scope: { start: timeScope.range_start, end: timeScope.range_end }, comparison: {}, tasks: [], validation: { constraints_status: 'valid' } };
  let mayLeave = true, guardCalls = 0, trialCommands = { busy: false, isUnconfirmed: () => false, clearRejection() {} };
  const trialWindow = { addEventListener() {}, removeEventListener() {} };
  const trialStubs = { 'TrialAPI.js': {}, 'TrialContract.js': {},
    'TrialControls.jsx': { Button: 'button', ErrorBox: 'error', Modal: 'modal', Issues: 'issues' },
    'TrialSession.js': { useCommands: () => trialCommands }, 'shared/session/query.js': { useQuery: () => ({ result: { data: trialData, meta: {} }, loading: false, error: null }) },
    'WorkbenchGuards.js': { useDirtyGuard() {}, confirmLeave: async () => { guardCalls++; return mayLeave; } }, 'WorkbenchReferences.jsx': { default: 'reference', WorkbenchReference: 'reference' },
    'WorkbenchCaption.jsx': { useCaption() {} }, 'WorkbenchFormat.js': { dateTime: String, compactRange: () => '时间范围', rangeWithTitle: () => ({ text: '时间范围', title: '时间范围' }) }, 'WorkbenchTerms.js': { delivery_coverage: () => '', actions: { query_result: '查询结果' }, trial_draft_status: String, trial_constraint_status: String },
    'TrialCatalog.jsx': { Directory: 'trial-directory', Create: 'trial-create' }, 'TrialGantt.jsx': 'trial-gantt', 'TrialDetails.jsx': 'trial-details', 'TrialResults.jsx': { Summary: 'trial-summary', Results: 'trial-results' } };
  const trialContext = vm.createContext({ window: trialWindow, __wbStubs: trialStubs, React: trialHooks.React, document: { documentElement: {} } });
  const TrialWorkspace = load(trialContext, 'TrialWorkspace.jsx');
  trialCommands.ledger = mod(trialContext, 'shared/session/write-basis.js').createBasisLedger();
  const renderTrial = () => trialHooks.render(() => TrialWorkspace.TrialWorkspaceSession({ initialTarget: { draft_ref: 'draft' }, onTargetChange() {} }));
  let trialTree = renderTrial(); assert(!find(trialTree, 'trial-details'), '首屏不展开试调详情');
  await find(trialTree, 'trial-gantt').onSelect('task-one'); trialTree = renderTrial();
  assert(!find(trialTree, 'trial-details'), 'Ordinary Gantt selection keeps details collapsed');
  await find(trialTree, 'trial-results').onSelect('task-one'); trialTree = renderTrial();
  assert.equal(find(trialTree, 'trial-details').selected, 'task-one');
  mayLeave = false; await find(trialTree, 'trial-results').onSelect('task-two'); trialTree = renderTrial();
  assert.equal(find(trialTree, 'trial-details').selected, 'task-one');
  mayLeave = true; await find(trialTree, 'trial-details').onCollapse(); trialTree = renderTrial(); assert(!find(trialTree, 'trial-details'), '收起后不再显示试调详情');
  const beforeReopen = guardCalls; await find(trialTree, 'trial-results').onSelect('task-one'); trialTree = renderTrial();
  assert.equal(find(trialTree, 'trial-details').selected, 'task-one'); assert.equal(guardCalls, beforeReopen);

  // Related-resource editing keeps the current list on its displayed clamped page. The list reads go through the real
  // resource-api listPage, transport and envelope checks; only the network answer is stubbed.
  const resourceHooks = hooks(), resourceRequests = [], resourceDetails = [], resourceSnapshots = [];
  const machineRef = '1'.repeat(48), operatorRef = '2'.repeat(48), resourceSnapshot = kind => (kind === 'machine' ? 'm' : 'o').repeat(32);
  const resourceRoutes = { 'GET /api/workbench/v1/entities/*': call => {
    const kind = call.path.split('/').at(-1), page = Number(call.query.page), size = Number(call.query.size);
    resourceRequests.push({ kind, page, snapshot_ref: call.query.snapshot_ref || null });
    const total = kind === 'machine' ? 21 : 1;
    return envelope({ entities: [], page: { number: page, size, total, pages: Math.max(1, Math.ceil(total / size)) } },
      { snapshot_ref: call.query.snapshot_ref || resourceSnapshot(kind) });
  }, 'GET /api/workbench/v1/entities/*/*': call => {
    const [kind, ref] = call.path.split('/').slice(-2); resourceDetails.push({ kind, ref });
    return envelope({ ref, fields: {}, write_context: { write_token: 'resource-token' } });
  }, 'POST /api/workbench/v1/entities/operator/*/update': call => {
    assert.equal(call.path.split('/').at(-2), operatorRef);
    return { ok: true, result: 'committed', receipt_ref: 'd'.repeat(32), replayed: false, warnings: [], data: { entity_ref: operatorRef } };
  } };
  const resourceForms = () => null; resourceForms.Detail = 'resource-detail'; resourceForms.Feedback = 'resource-feedback';
  const resourceTables = () => null; resourceTables.Pager = 'resource-pager';
  const resourceContract = { nodes: { machine: { kind: 'machine', label: '设备', chain: 'internal' }, operator: { kind: 'operator', label: '人员', chain: 'internal' } },
    statuses: { machine: [], operator: [] }, object: value => value !== null && typeof value === 'object' && !Array.isArray(value),
    own: (value, key) => Object.prototype.hasOwnProperty.call(value, key), query: value => value,
    blocked: () => '',
    stale: error => !!error && ['stale_write', 'snapshot_stale'].includes(error.code), resultRef: (value, fallback) => value.data.entity_ref || fallback };
  const resourceWindow = { addEventListener() {}, removeEventListener() {} };
  const resourceStubs = { 'resource-contract.js': resourceContract, 'ResourceControls.jsx': { Button: 'button', Icon: 'icon', ErrorBox: 'error', Issues: 'issues', Modal: 'modal' },
    'ResourceForms.jsx': resourceForms, 'ResourceTables.jsx': resourceTables, 'ResourceRail.jsx': 'resource-rail', 'ResourceMetrics.jsx': 'resource-metrics',
    'ResourceTableFilterModel.js': { rules: filters => filters }, 'WorkbenchPageContext.jsx': { useSnapshot: (...args) => resourceSnapshots.push(args) } };
  const resourceContext = vm.createContext({ window: resourceWindow, __wbStubs: resourceStubs, React: resourceHooks.React, AbortController, DOMException });
  withTransport(resourceContext, resourceRoutes); load(resourceContext, 'shared/session/command-session.js'); const ResourceAPI = load(resourceContext, 'resource-api.js'); ResourceAPI.useCounts = () => ({ summary: { reload() {} } });
  const ResourceWorkspace = load(resourceContext, 'ResourceWorkspace.jsx');
  const resourceContextInput = { source: 'production', kind: 'machine', read_view: { scope: { query: '', status: '', page: 3, size: 20, sort: 'business_code', direction: 'asc' },
    selected_refs: [], sort_active: false, detail: null } };
  const resourceRender = () => resourceHooks.render(() => ResourceWorkspace({ host: {}, admittedTarget: ResourceWorkspace.navigation(resourceContextInput), onNavigationReady() {} }));
  const settleResource = async () => { let tree; for (let n = 0; n < 4; n++) { tree = resourceRender(); resourceHooks.flush(); await new Promise(resolve => setImmediate(resolve)); } return tree; };
  let resourceTree = await settleResource();
  assert.deepEqual(resourceRequests.map(value => [value.kind, value.page, value.snapshot_ref]), [['machine', 1, null], ['machine', 2, resourceSnapshot('machine')]],
    'MAJOR 3: Page 3 without snapshot_ref fetches page 1 first, then reads clamped page 2 pinned to that snapshot');
  assert.equal(resourceSnapshots.at(-1)[0].read_view.scope.page, 2);
  find(resourceTree, resourceTables).onOpen(machineRef); resourceTree = await settleResource();
  find(resourceTree, 'resource-detail').onRelated('operator', operatorRef); resourceTree = await settleResource();
  assert.equal(find(resourceTree, 'resource-detail').kind, 'operator');
  find(resourceTree, 'resource-detail').onEdit(); resourceTree = resourceRender();
  const resourceEditor = find(resourceTree, resourceForms); assert.equal(resourceEditor.kind, 'operator');
  await resourceEditor.command.submit('operator', 'update', operatorRef, { write_token: 'resource-token' }, { label: '保存后的人员' });
  resourceTree = await settleResource();
  assert.deepEqual(resourceRequests.slice(2).map(value => [value.kind, value.page, value.snapshot_ref]), [['operator', 1, null], ['machine', 1, null], ['machine', 2, resourceSnapshot('machine')]],
    'Saving a related operator reads its own category and refreshes the current machine list via page 1 ticket then page 2');
  assert.deepEqual(resourceDetails, [{ kind: 'machine', ref: machineRef }, { kind: 'operator', ref: operatorRef }, { kind: 'operator', ref: operatorRef }]);
  assert.equal(find(resourceTree, resourceForms).refreshState.done, true);
  assert.equal(find(resourceTree, resourceForms).refreshState.detail.data.ref, operatorRef);
  assert.equal(resourceSnapshots.at(-1)[0].read_view.scope.page, 2); resourceHooks.unmount();

  // Op-type entity membership can be both; command readback keeps the originating list.
  async function opTypeWorkspace(initialNode, existing = false) {
    const workspaceHooks = hooks(), localWindow = {
      crypto: { getRandomValues: bytes => bytes.fill(1) }, addEventListener() {}, removeEventListener() {}
    };
    const tables = () => null; tables.Pager = 'resource-pager';
    const localStubs = {
      'ResourceControls.jsx': { ...Object.fromEntries(['Button', 'Icon', 'ErrorBox', 'Issues', 'Status', 'Modal', 'Choice', 'Relation', 'Field'].map(name => [name, name])), focusFirstInvalid() {} },
      'ResourceRail.jsx': 'resource-rail', 'ResourceMetrics.jsx': 'resource-metrics',
      'ResourceTableFilterModel.js': { rules: filters => filters }, 'WorkbenchPageContext.jsx': { useSnapshot() {} },
      'WorkbenchGuards.js': { useDirtyGuard: () => 'op-type-form', confirmLeave: async () => true }, 'WorkbenchTerms.js': { refresh_latest: '刷新最新资料' },
      'ResourceTables.jsx': tables
    };
    const context = vm.createContext({ window: localWindow, __wbStubs: localStubs, React: workspaceHooks.React, AbortController, DOMException });
    // 列表、详情和写入都走真实 resource-api、transport 与本机待确认记录，只替换网络应答。
    const listRoutes = {};
    withTransport(context, listRoutes);
    load(context, 'resource-contract.js');
    load(context, 'shared/session/command-session.js'); const OpResourceAPI = load(context, 'resource-api.js'); OpResourceAPI.useCounts = () => ({ summary: { reload() {} } });
    const OpForms = load(context, 'ResourceForms.jsx').ResourceForms;
    const OpWorkspace = load(context, 'ResourceWorkspace.jsx');
    const ref = '3'.repeat(48), supplierRef = '4'.repeat(48), requests = [], details = [], saved = [], writes = [];
    const writeContext = { write_token: 'op-type-token', capabilities: { 'op_type.create': true, 'op_type.update': true, 'op_type.delete': true }, blocked_reasons: [] };
    const makeEntity = (kind, fields = {}) => ({ ref: kind === 'supplier' ? supplierRef : ref, business_code: kind === 'supplier' ? 'SUPPLIER' : 'F01-BOTH',
      label: kind === 'supplier' ? '供应商' : '两用工种', status: kind === 'supplier' ? 'active' : null, fields, relationships: {}, issues: [], write_context: writeContext });
    let entity = existing ? makeEntity('op_type', { category: 'both', default_merge_mode: 'separate', remark: '原备注' }) : null;
    const snapshot = () => String(requests.length).padStart(32, '0');
    listRoutes['GET /api/workbench/v1/entities/*'] = call => {
      const kind = call.path.split('/').at(-1), scope = call.query;
      requests.push({ kind, ...scope });
      if (kind === 'op_type') assert(['internal', 'external'].includes(scope.category), 'List readback must use a real list category');
      const entities = kind === 'supplier' ? [makeEntity('supplier')] : entity && [scope.category, 'both'].includes(entity.fields.category) ? [entity] : [];
      return envelope({ entities, create_context: writeContext, page: { number: Number(scope.page), size: Number(scope.size), total: entities.length, pages: 1, sort: [] } },
        { snapshot_ref: snapshot() });
    };
    listRoutes['GET /api/workbench/v1/entities/*/*'] = call => {
      const [kind, selectedRef] = call.path.split('/').slice(-2); details.push({ kind, ref: selectedRef });
      assert.equal(selectedRef, kind === 'supplier' ? supplierRef : ref);
      return envelope(kind === 'supplier' ? makeEntity('supplier') : entity, { snapshot_ref: snapshot() });
    };
    listRoutes['POST /api/workbench/v1/entities/op_type/**'] = call => {
      const action = call.path.split('/').at(-1), body = call.body; writes.push({ action, input: body.input });
      if (action === 'create') entity = { ...makeEntity('op_type'), ...body.input, fields: body.input.fields };
      else if (action === 'update') entity = { ...entity, ...body.input, fields: { ...entity.fields, ...body.input.fields } };
      else { assert.equal(action, 'delete'); entity = null; }
      return { ok: true, result: 'committed', receipt_ref: String(writes.length).padStart(32, 'a'), data: { entity_ref: ref }, warnings: [] };
    };
    let tree, formHooks;
    const render = () => workspaceHooks.render(() => OpWorkspace({ host: {}, initialNode, admittedTarget: { context: null }, onNavigationReady() {} }));
    async function settle() { for (let n = 0; n < 6; n++) { tree = render(); workspaceHooks.flush(); await new Promise(resolve => setImmediate(resolve)); } return tree; }
    const editor = () => find(tree, OpForms);
    function form() { context.React = formHooks.React; const result = formHooks.render(() => OpForms(editor())); formHooks.flush(); context.React = workspaceHooks.React; return result; }
    function change(name, value) { find(form(), name === 'category' ? 'select' : 'input', props => props.name === name).onChange({ target: { value } }); }
    async function submit() { await find(form(), 'form').onSubmit({ preventDefault() {}, currentTarget: { elements: [] } }); await settle(); assert.equal(editor().refreshState.done, true); assert.equal(editor().refreshState.error, undefined); }
    const anyProps = (node, matches) => { if (!node || !node.props) return null; if (matches(node.props)) return node.props; for (const child of node.props.children.flat(Infinity)) { const result = anyProps(child, matches); if (result) return result; } return null; };
    await settle();
    return { requests, details, writes, editor, form, change, submit, settle,
      create: async () => { anyProps(tree, props => typeof props.onCreate === 'function').onCreate(); await settle(); formHooks = hooks(); },
      edit: async () => { find(tree, tables).onOpen(initialNode === 'supplier' ? supplierRef : ref); await settle();
        if (initialNode === 'supplier') { find(tree, OpForms.Detail).onRelated('op_type', ref, 'external'); await settle(); }
        find(tree, OpForms.Detail).onEdit(); await settle(); formHooks = hooks(); },
      remove: async () => { find(tree, tables).onOpen(ref); await settle(); find(tree, OpForms.Detail).onDelete(); await settle(); formHooks = hooks();
        find(form(), 'input', props => props.type === 'checkbox').onChange({ target: { checked: true } }); },
      close: async () => { editor().onClose(); await settle(); }, dispose: () => { workspaceHooks.unmount(); if (formHooks) formHooks.unmount(); }
    };
  }
  for (const [node, category] of [['op_int', 'internal'], ['op_ext', 'external']]) {
    const both = await opTypeWorkspace(node);
    await both.create(); both.change('business_code', 'F01-BOTH'); both.change('label', '两用工种'); both.change('category', 'both'); await both.submit();
    assert.equal(both.writes.at(-1).input.fields.category, 'both');
    assert.equal(both.editor().refreshState.detail.data.fields.category, 'both'); await both.close();
    await both.edit(); assert.equal(both.editor().category, category, 'Entering edit preserves the source list for a both entity');
    await find(both.form(), 'Button', props => [].concat(props.children).includes('刷新最新资料')).onClick(); await both.settle(); assert.equal(both.editor().category, category, 'Context reload preserves the source list');
    both.change('label', '已更新的两用工种'); await both.submit();
    assert.equal(both.editor().refreshState.detail.data.label, '已更新的两用工种'); await both.close();
    await both.remove(); await both.submit(); assert.equal(both.editor().refreshState.detail, null);
    assert.deepEqual(both.requests.map(request => request.category), Array(both.requests.length).fill(category));
    assert.deepEqual(both.writes.map(write => write.action), ['create', 'update', 'delete']); both.dispose();
  }
  const relatedBoth = await opTypeWorkspace('supplier', true);
  await relatedBoth.edit(); assert.equal(relatedBoth.editor().category, 'external'); relatedBoth.change('label', '供应商详情中的两用工种'); await relatedBoth.submit();
  assert.deepEqual(relatedBoth.requests.slice(-2).map(request => [request.kind, request.category || null]), [['op_type', 'external'], ['supplier', null]],
    'Saving a related both entity refreshes its source category and the parent list'); relatedBoth.dispose();

  {
    // Pure in-memory command session: 422 / 500 settle as rejected, reset() returns to idle,
    // editing clears ordinary rejection while 409 stale_write requires includeStale:true.
    const commandHooks = hooks(), rejectedForms = () => null, rejectedTables = () => null;
    rejectedForms.Detail = 'resource-detail'; rejectedForms.Feedback = 'resource-feedback'; rejectedTables.Pager = 'resource-pager';
    const commandWindow = { crypto: { getRandomValues: bytes => bytes.fill(2) }, addEventListener() {}, removeEventListener() {} };
    const commandStubs = {
      'ResourceControls.jsx': Object.fromEntries(['Button', 'Icon', 'ErrorBox', 'Issues', 'Modal'].map(name => [name, name.toLowerCase()])),
      'ResourceForms.jsx': rejectedForms, 'ResourceTables.jsx': rejectedTables, 'ResourceRail.jsx': 'resource-rail', 'ResourceMetrics.jsx': 'resource-metrics',
      'ResourceTableFilterModel.js': { rules: filters => filters }, 'WorkbenchPageContext.jsx': { useSnapshot() {} } };
    const commandRoutes = {};
    const commandContext = vm.createContext({ window: commandWindow, __wbStubs: commandStubs, React: commandHooks.React, AbortController, DOMException });
    withTransport(commandContext, commandRoutes);
    load(commandContext, 'resource-contract.js');
    const CommandResourceAPI = load(commandContext, 'resource-api.js');
    const CommandSession = load(commandContext, 'shared/session/command-session.js');
    CommandResourceAPI.useCounts = () => ({ summary: { reload() {} } });
    const refusal = (code, message, status) => () => json(failure(code, message, { retryable: status >= 500 }), status);
    const rejection = refusal('validation_failed', '编号重复。', 422), resources = CommandResourceAPI.forNamespace('resources');
    commandRoutes['POST /api/workbench/v1/entities/machine/create'] = rejection;
    const useCleared = () => commandHooks.render(() => CommandSession.useCommand(resources));
    useCleared(); commandHooks.flush();
    await useCleared().submit('machine', 'create', null, { write_token: 'token' }, { label: '设备' });
    const dropped = useCleared();
    assert.equal(dropped.phase, 'rejected');
    assert.equal(dropped.error.code, 'validation_failed'); assert.equal(dropped.error.message, '编号重复。');
    assert.equal(dropped.reset(), true);
    assert.equal(useCleared().phase, 'idle');
    commandHooks.unmount();

    commandRoutes['POST /api/workbench/v1/entities/machine/create'] = () => json(failure('storage_failure', '更正记录缺失，本次没有提交。', { retryable: true }), 500);
    const false500Hooks = hooks();
    commandContext.React = false500Hooks.React;
    const useFalse500 = () => false500Hooks.render(() => CommandSession.useCommand(resources));
    useFalse500(); false500Hooks.flush();
    await useFalse500().submit('machine', 'create', null, { write_token: 'token' }, { label: '设备' });
    const rejected500 = useFalse500();
    assert.equal(rejected500.phase, 'rejected');
    assert.equal(rejected500.busy, false);
    assert.equal(rejected500.unconfirmed, true);
    assert.equal(rejected500.error.code, 'storage_failure');
    assert.equal(rejected500.error.status, 500);
    assert.equal(rejected500.reset(), false);
    assert.equal(useFalse500().unconfirmed, true);
    assert.equal(useFalse500().abandon(), true);
    assert.equal(useFalse500().phase, 'idle');
    false500Hooks.unmount();

    // Editing input clears an ordinary rejection; a stale one waits for refreshed data unless a fresh preview replaces the write basis.
    const staleRejection = refusal('stale_write', '本页数据已过期。', 409);
    for (const [response, stale] of [[rejection, false], [staleRejection, true]]) {
      const editHooks = hooks(); commandContext.React = editHooks.React;
      commandRoutes['POST /api/workbench/v1/entities/machine/create'] = response;
      const useEdited = () => editHooks.render(() => CommandSession.useCommand(resources));
      useEdited(); editHooks.flush();
      assert.equal(useEdited().clearRejection(), false, 'An idle command has no rejection to clear');
      await useEdited().submit('machine', 'create', null, { write_token: 'token' }, { label: '设备' });
      assert.equal(useEdited().phase, 'rejected'); assert.equal(useEdited().stale, stale);
      assert.equal(useEdited().clearRejection(), !stale); assert.equal(useEdited().phase, stale ? 'rejected' : 'idle');
      if (stale) { assert.equal(useEdited().clearRejection({ includeStale: true }), true); assert.equal(useEdited().phase, 'idle'); }
      editHooks.unmount();
    }

    const shiftHooks = hooks(); commandContext.React = shiftHooks.React;
    Object.assign(commandStubs['ResourceControls.jsx'], { focusFirstInvalid() {}, EmptyState: 'empty', Pager: 'pager' });
    stub(commandContext, {
      'ResourceCatalogModel.js': { names: { shift_profile: '班次' }, memberCount: () => 0, draft: () => ({}), isDirty: () => false, input: () => ({}) },
      'ResourceCatalogEditor.jsx': Object.assign(() => null, { Facts: 'editor-facts', fieldPaths: () => [] })
    });
    const shiftRef = '2'.repeat(48); let defaultReads = 0, detailReads = 0;
    const shiftEntity = { ref: shiftRef, business_code: 'S-01', label: '早班', status: 'active', fields: { cycle_days: 1 }, relationships: { operator_count: 0, operators: [] }, write_context: { write_token: 'w'.repeat(32), capabilities: { 'shift_profile.update': true, 'shift_profile.delete': true }, blocked_reasons: [] } };
    const shiftEnvelope = data => ({ ok: true, schema_version: 1, data, warnings: [], meta: { source: 'production', time_basis: 'factory_local', request_ref: '1'.repeat(32), snapshot_ref: 'S'.repeat(32), as_of: '2026-10-12T08:00:00' } });
    Object.assign(commandRoutes, {
      'GET /api/workbench/v1/entities/shift_profile': () => shiftEnvelope({ entities: [shiftEntity], create_context: { write_token: 'w'.repeat(32), capabilities: { 'shift_profile.create': true }, blocked_reasons: [] }, page: { number: 1, size: 20, total: 1, pages: 1, sort: [] } }),
      'GET /api/workbench/v1/entities/shift_profile/*': () => { detailReads++; return shiftEnvelope(shiftEntity); },
      'GET /api/workbench/v1/calendar/defaults': () => { defaultReads++; return shiftEnvelope({ periods: [{ start: '08:00', end: '12:00', day_offset: 0 }] }); }
    });
    const ResourceCatalog = load(commandContext, 'ResourceCatalog.jsx');
    const WorkbenchTerms = mod(commandContext, 'WorkbenchTerms.js');
    const settleShift = async () => { let tree; for (let i = 0; i < 4; i++) { tree = shiftHooks.render(() => ResourceCatalog({ kind: 'shift_profile', onClose() {} })); shiftHooks.flush(); await answered(); } return tree; };
    let shiftTree = await settleShift();
    find(shiftTree, 'div', props => props.className === 'modal-b form scroll').children.find(c => c && c.props && typeof c.props.onOpen === 'function').props.onOpen('update', shiftRef);
    shiftTree = await settleShift();
    assert.equal(detailReads, 1);
    assert.equal(defaultReads, 1, 'Opening shift_profile editor fetches default calendar periods once');
    find(shiftTree, 'button', props => Array.isArray(props.children) ? props.children.includes(WorkbenchTerms.refresh_latest) : props.children === WorkbenchTerms.refresh_latest).onClick();
    shiftTree = await settleShift();
    assert.equal(detailReads, 2);
    assert.equal(defaultReads, 1, 'Refreshing shift_profile review facts does not re-fetch unconsumed default calendar periods');
    shiftHooks.unmount();
  }

  const modelContext = vm.createContext({ window: {}, __wbStubs: { 'WorkbenchFormat.js': {}, 'FieldContract.js': { quantityReasons: {}, states: {} } } });
  load(modelContext, 'PlanGanttModel.js'); const ActualGanttModel = load(modelContext, 'ActualGanttModel.js'); let reads = 0;
  const data = { execution_summary: { scope: 'full_response_cohort', complete: 334, pending: 333, reported: 333, average_finish_deviation_minutes: 30, known_finish_count: 334 }, items: Array.from({ length: 1000 }, (_, n) => ({ task: { end: '2026-09-09T08:00:00' },
    execution: { get execution_state() { reads++; return ['complete', 'unreported', 'partial'][n % 3]; }, confirmed_finish: '2026-09-09T08:30:00' } })) };
  assert.deepEqual(JSON.parse(JSON.stringify(ActualGanttModel.metrics(data))), { complete: 334, pending: 333, reported: 333, average: 30 }); assert.equal(reads, 0, 'Actual metrics consume the shared full cohort summary without recomputing execution rows');

  {
  // Prepared Gantt facts survive local filtering, collapse and geometric width changes.
  let timeReads = 0;
  class CountingDate extends Date { static parse(value) { timeReads++; return Date.parse(value); } }
  const preparedContext = vm.createContext({ window: {}, __wbStubs: { 'WorkbenchFormat.js': {}, 'FieldContract.js': { quantityReasons: {}, states: {} } }, Date: CountingDate });
  for (const name of ['PointContract.js', 'PointGanttModel.js', 'SegmentLaneModel.js', 'GanttGraph.js', 'PlanGanttModel.js', 'ActualGanttModel.js']) load(preparedContext, name);
  const PM = mod(preparedContext, 'PlanGanttModel.js'), PGM = mod(preparedContext, 'PointGanttModel.js'), SL = mod(preparedContext, 'SegmentLaneModel.js'), AM = mod(preparedContext, 'ActualGanttModel.js'), AH = mod(preparedContext, 'shared/hours.js'), PG = mod(preparedContext, 'GanttGraph.js'), stamp = hour => '2026-10-12T' + String(hour).padStart(2, '0') + ':00:00';
  const createGraph = PG.create; let graphBuilds = 0;
  PG.create = value => { graphBuilds++; return createGraph(value); };
  const task = (id, start, end) => ({ task_ref: id, operation_ref: 'op-' + id, batch_id: id, process_label: id, sequence: 1, piece_id: null,
    machine_ref: 'machine', operator_ref: null, start: stamp(start), end: stamp(end), occupied_segments: [] });
  const firstTask = task('first', 8, 10), secondTask = task('second', 9, 11), resources = [{ ref: 'machine', label: '设备' }];
  const sharedData = { tasks: [firstTask, secondTask], resources, plan_span: { start: stamp(8), end: stamp(12) }, time_scope: { range_start: stamp(8), range_end: stamp(12) },
    projections: { calendar: { resources: [] }, occupancy: { resources: [] }, baseline: { state: 'unavailable' } } };
  const sharedTaskFacts = PM.prepareTasks(sharedData);
  const sharedOccupancyFacts = PM.prepareOccupancy(sharedData, null);
  const sharedFacts = PM.combinePrepared(sharedTaskFacts, PM.prepareBaseline(sharedData, sharedTaskFacts), sharedOccupancyFacts);
  assert.strictEqual(sharedFacts.labels, sharedTaskFacts.labels);
  assert.equal(graphBuilds, 0, 'Shared task, time and mark preparation does not require or build a process graph');
  assert.equal(sharedFacts.taskIndex.get('first').start, PGM.instant(firstTask.start));
  const planFacts = sharedFacts;
  const preparedTimes = timeReads, planGroup = PM.groupPrepared(planFacts, 'machine');
  const selectedPlan = PM.selectPrepared(planGroup, 'second'), narrowPlan = PM.layoutPrepared(selectedPlan, 640), widePlan = PM.layoutPrepared(selectedPlan, 2000);
  PM.selectPrepared(planGroup, 'first'); PM.groupPrepared(planFacts, 'operator');
  assert.equal(timeReads, preparedTimes, 'Plan local filters, resource grouping and width reuse parsed time facts');
  assert.equal(narrowPlan.tasks.length, 1); assert.equal(narrowPlan.rows[0].taskCount, 1);
  assert.strictEqual(narrowPlan.barLocations.get(SL.barKey('second', null)).item, widePlan.barLocations.get(SL.barKey('second', null)).item);
  assert.equal(graphBuilds, 0);
  const execution = reports => ({ execution_state: 'complete', reports, data_gaps: [], remaining_quantity: 0 });
  // Reports as ActualGanttContract admits them: the exact hours text is already an exact amount.
  const report = (id, start, end, hours) => ({ report_ref: id, report_no: id, actual_start: stamp(start), actual_end: stamp(end),
    actual_machine_ref: 'machine', actual_operator_ref: null, effective_processing_hours: hours === null ? null : Number(hours),
    effective_processing_hours_exact: hours === null ? null : AH.parseHours(hours) });
  const actualData = { resources, gantt_graph: unavailableGraph(), axis_span: { start: stamp(8), end: stamp(12) }, items: [
    { task: firstTask, deviation: { finish_late: true }, execution: execution([report('known', 8, 10, '2'), report('unknown', 9, 11, null)]) },
    { task: secondTask, deviation: { finish_late: false }, execution: execution([report('other', 10, 11, '1')]) }
  ] };
  const actualFacts = AM.prepare(actualData, stamp(12)), actualTimes = timeReads, actualGroup = AM.groupPrepared(actualFacts, 'machine');
  const fullView = { query: '', late: 'all', onlySelected: false, selected: null, collapsed: {} };
  const allSelected = AM.selectPrepared(actualGroup, fullView), firstSelected = AM.selectPrepared(actualGroup, { ...fullView, query: 'first' });
  assert.equal(graphBuilds, 0); assert.strictEqual(firstSelected.taskIndex, actualFacts.taskIndex);
  const allActual = AM.layoutPrepared(allSelected, {}), firstActual = AM.layoutPrepared(firstSelected, {});
  const groupHours = group => [group.reportCount, AH.exactHoursText(group.hours.known), group.hours.unknown];
  assert.deepEqual(groupHours(allActual.groups[0]), [3, '3', 1]);
  assert.deepEqual(groupHours(firstActual.groups[0]), [2, '2', 1], 'A local query sums only the shown members of the group');
  const firstRow = firstActual.rows.find(row => row.kind === 'actual');
  assert.strictEqual(firstRow.marks, allActual.rows.find(row => row.key === firstRow.key).marks, 'Visible layouts share prepared marks');
  const collapsedActual = AM.layoutPrepared(allSelected, { machine: true });
  const actualGraph = createGraph(actualData.gantt_graph);
  assert.equal(collapsedActual.locations.size, 0); assert.equal(AM.graphLocations(collapsedActual, actualGraph).size, 0);
  // 连线端点在准备时定好：入边落在最早开工的报工，出边从最晚结束的报工引出（两条报工重叠时分在两条子行）；没有报工才落在原计划细基线。
  const firstEnds = AM.graphLocations(firstActual, actualGraph).get('first'), firstReports = actualFacts.facts[0].reports;
  assert.deepEqual([firstEnds.boxes.length, firstEnds.in.start, firstEnds.out.end], [3, firstReports[0].start, firstReports[1].end]);
  assert(firstEnds.in.top < firstEnds.out.top, 'The earliest report and the latest finish sit on their own drawn tracks');
  const secondEnds = AM.graphLocations(allActual, actualGraph).get('second');
  assert.strictEqual(secondEnds.in, secondEnds.out, 'A single report holds both endpoints');
  const actualEdge = { edge: { from_task_ref: 'first', to_task_ref: 'second', edge_type: 'process' }, order: 0 };
  const actualLines = PG.paths({ adjacency: new Map([['first', [actualEdge]]]), critical: new Set(), related: new Set(['first', 'second']), target: null },
    allActual, 1000, { left: 0, top: 0, width: 1000, height: allActual.height }, { locationIndex: PG.locationIndex(AM.graphLocations(allActual, actualGraph)) });
  assert.equal(actualLines.paths.length, 1); assert(!/NaN|undefined/.test(actualLines.paths[0].d), 'Actual connectors use the shared endpoint geometry');
  assert.equal(timeReads, actualTimes);

  const actualWindow = load(preparedContext, 'ActualGanttWindow.js');
  const initialActual = actualWindow.initial(allActual); assert(Number.isFinite(initialActual.zoom));
  assert.equal(actualWindow.anchor(allActual, 'first', 'known'), ((actualFacts.facts[0].reports[0].start + actualFacts.facts[0].reports[0].end) / 2 - allActual.start) / (allActual.end - allActual.start));
  actualWindow.anchor(firstActual, null, null); assert.equal(timeReads, actualTimes, 'Default windows and zoom anchors reuse the model time facts');

  // Candidate and baseline search share their fixed facts, including hide/show of the same baseline.
  stub(preparedContext, { 'WorkbenchTerms.js': {} });
  const CM = load(preparedContext, 'RunCandidateModel.js'), BM = load(preparedContext, 'RunBaselineModel.js');
  const candidateTasks = [firstTask, secondTask].map(value => ({ ...value, row_ref: value.task_ref, batch_ref: value.batch_id,
    batch_label: value.batch_id, machine: { ref: 'machine', label: '设备' }, operator: null,
    occupied_machine_refs: ['machine'], occupied_operator_refs: [], occupied_segments: [], data_gaps: [] }));
  const candidateFacts = CM.prepare({ tasks: candidateTasks, unplanned_operations: [], gantt_graph: { ...unavailableGraph(), scope: 'full_candidate' }, task_span: { start: stamp(8), end: stamp(12) },
    time_scope: { range_start: null, range_end: null } });
  // 原安排段按后端真实形状（core/services/workbench/facts/candidate_baseline.py 的 segment）：区间、资源、来源与实占，没有候选独有的字段。
  const baselineSegment = (side, rowRef, startHour, endHour) => ({ row_ref: rowRef, start: stamp(startHour), end: stamp(endHour), elapsed_hours: endHour - startHour,
    machine: side.machine, operator: side.operator, source: 'internal', supplier: null, effective_processing_hours: null,
    occupied_machine_refs: side.occupied_machine_refs, occupied_operator_refs: side.occupied_operator_refs, occupied_segments: side.occupied_segments });
  // 比较行按后端真实三层（core/models/workbench_run_baseline.py 的 RunBaselineComparison.to_dict）：外层是工序标签、状态、差异与缺口，
  // 候选一侧按 run/candidate_baseline.py 的 candidate_interval 投影（原安排段的字段之外带锁定标记与自己的缺口列表）。同一道工序两侧都在，是可对照行。
  const first = candidateTasks[0];
  const baselineFacts = BM.prepare({ comparisons: [{ operation_ref: first.operation_ref, row_ref: first.row_ref, batch_ref: first.batch_ref, batch_label: first.batch_label,
    piece_id: first.piece_id, sequence: first.sequence, process_label: first.process_label, data_gaps: [], status: 'matched', comparison_available: true,
    delta: { start_hours: 1, end_hours: 1, elapsed_hours: 0, machine_changed: false, operator_changed: false, supplier_changed: false, effective_processing_hours: null },
    candidate: { ...baselineSegment(first, first.row_ref, 8, 10), locked: false, data_gaps: [] }, baseline_segment: baselineSegment(first, 'baseline-first', 7, 9) }] });
  const candidateTimes = timeReads, candidateGroups = CM.groupPrepared(candidateFacts, 'machine'), baselineGroups = BM.groupPrepared(baselineFacts, 'machine');
  const selectedCandidate = CM.selectPrepared(candidateGroups, 'first', null, null), withBaseline = BM.selectPrepared(selectedCandidate, baselineGroups, 'first', null, true);
  assert.equal(graphBuilds, 0); assert.strictEqual(selectedCandidate.taskIndex, candidateFacts.taskIndex);
  const narrowCandidate = BM.layoutPrepared(withBaseline, 640), wideCandidate = BM.layoutPrepared(withBaseline, 2000);
  assert.strictEqual(narrowCandidate.barLocations.get(SL.barKey('first', null)).item, wideCandidate.barLocations.get(SL.barKey('first', null)).item);
  CM.matching(candidateFacts, 'second', null); CM.selectPrepared(candidateGroups, 'second', null, null);
  const hiddenBaseline = BM.layoutPrepared(BM.selectPrepared(selectedCandidate, baselineGroups, 'first', null, false), 640);
  const baselineBar = SL.barKey('baseline-first', null, true);
  assert.equal(hiddenBaseline.barLocations.has(baselineBar), false); assert.equal(BM.layoutPrepared(withBaseline, 640).barLocations.has(baselineBar), true);
  assert.equal(timeReads, candidateTimes, 'Candidate filters, baseline hide/show and width consume the same parsed facts');

  // Canvas listeners belong to the mount; redraws reuse the buffer and consume the latest paint.
  const paintHooks = hooks(), paintFrames = new Map(), paintEvents = new Map(); let frameId = 0, themes = 0, resizes = 0, disconnects = 0, buffers = 0, paints = [];
  let canvasWidth = 100, pixelRatio = 1, paintVersion = 1, dependency = 1, paintPrinting = false, visualScale = 1, canvasBufferWidth = 0, canvasBufferHeight = 0;
  const paintCanvas = { get clientWidth() { return canvasWidth; }, clientHeight: 20, getBoundingClientRect: () => ({ width: canvasWidth * visualScale, height: 20 * visualScale }), getContext: () => ({ setTransform() {}, clearRect() {} }),
    get width() { return canvasBufferWidth; }, set width(value) { buffers++; canvasBufferWidth = value; },
    get height() { return canvasBufferHeight; }, set height(value) { buffers++; canvasBufferHeight = value; } };
  const paintWindow = { get devicePixelRatio() { return pixelRatio; }, addEventListener(name, fn) { paintEvents.set(name, fn); }, removeEventListener(name) { paintEvents.delete(name); },
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }) };
  const paintContext = vm.createContext({ window: paintWindow, React: paintHooks.React, document: { documentElement: {} },
    MutationObserver: class { constructor(fn) { themes++; this.update = fn; } observe() {} disconnect() { disconnects++; } },
    ResizeObserver: class { constructor(fn) { resizes++; this.update = fn; } observe() {} disconnect() { disconnects++; } },
    requestAnimationFrame(fn) { const id = ++frameId; paintFrames.set(id, fn); return id; }, cancelAnimationFrame(id) { paintFrames.delete(id); } });
  const PaintPresentation = load(paintContext, 'GanttPresentation.js'), paintRef = { current: paintCanvas }, palette = () => ({});
  const renderPaint = () => paintHooks.render(() => PaintPresentation.useCanvasPaint(paintRef, () => paints.push(paintVersion), palette, [dependency], paintPrinting));
  const drawFrames = () => { const queued = Array.from(paintFrames.values()); paintFrames.clear(); queued.forEach(fn => fn()); };
  renderPaint(); paintHooks.flush(); assert.equal(paintFrames.size, 1); drawFrames(); assert.equal(buffers, 2);
  paintVersion = 2; renderPaint(); paintHooks.flush(); assert.equal(paintFrames.size, 0, 'Hover-only renders do not request a canvas repaint');
  dependency = 2; renderPaint(); paintHooks.flush(); dependency = 3; paintVersion = 3; renderPaint(); paintHooks.flush();
  assert.equal(paintFrames.size, 1); drawFrames(); assert.equal(paints.at(-1), 3); assert.equal(buffers, 2); assert.deepEqual([themes, resizes], [1, 1]);
  canvasWidth = 120; pixelRatio = 2; paintEvents.get('resize')(); drawFrames(); assert.equal(canvasBufferWidth, 240); assert.equal(canvasBufferHeight, 40);
  dependency = 4; paintVersion = 4; renderPaint(); paintHooks.flush(); assert.equal(paintFrames.size, 1);
  paintPrinting = true; visualScale = .5; paintVersion = 5; renderPaint(); paintHooks.flush();
  assert.equal(paints.at(-1), 5, 'The beforeprint flushSync update paints its print content before returning');
  assert.equal(paintFrames.size, 0, 'Print painting cancels the pending screen frame');
  assert.equal(canvasBufferWidth, 240); assert.equal(canvasBufferHeight, 40, 'Print pagination scale cannot halve the layout-sized drawing buffer');
  paintHooks.unmount(); assert.equal(disconnects, 2); assert.equal(paintEvents.size, 0);
  const printMountHooks = hooks(); paintContext.React = printMountHooks.React; const beforePrintMount = paints.length;
  printMountHooks.render(() => PaintPresentation.useCanvasPaint(paintRef, () => paints.push('new-print-row'), palette, [], true)); printMountHooks.flush();
  assert.equal(paints.length, beforePrintMount + 1, 'A row newly mounted by the print layout is painted in its layout effect');
  assert.equal(paints.at(-1), 'new-print-row'); assert.equal(paintFrames.size, 0); printMountHooks.unmount();

  // The handler hint reads on mount, then consumes the actual local write result.
  const hintHooks = hooks(), hintStorage = memoryStorage([['aps_workbench_handler_v1', '甲']]); let hintReads = 0;
  hintStorage.onAccess = (method, _key, phase) => { if (method === 'getItem' && phase === 'before') hintReads++; };
  const hintWindow = { localStorage: hintStorage, addEventListener() {}, removeEventListener() {} };
  const hintContext = vm.createContext({ window: hintWindow, React: hintHooks.React });
  const hintMemory = load(hintContext, 'WorkbenchHandlerMemory.js'), renderHint = value => hintHooks.render(() => hintMemory.useHint(value));
  assert(renderHint('甲').includes('预填')); hintHooks.flush(); assert.equal(renderHint('乙'), ''); assert.equal(hintReads, 1);
  assert.equal(hintMemory.write('乙').saved, true); assert(renderHint('乙').includes('预填')); assert.equal(hintReads, 1);
  hintStorage.failSet = new Error('disk'); assert.equal(hintMemory.write('丙').saved, false); assert(renderHint('丙').includes('无法写入')); assert.equal(hintReads, 1); hintHooks.unmount();

  }

  {
    // 工序搜索按正整数工序号、名称、工种共同过滤；搜“0”命中工序号 10 与 20。
    const stageHooks = hooks();
    const stageContext = vm.createContext({ window: {}, React: stageHooks.React, AbortController, Date, Intl, Number, Map, Set, __wbStubs: {
      'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues', Search: 'search' },
      'ResourceTables.jsx': { Pager: 'pager' }, 'WorkbenchReferences.jsx': { WorkbenchReference: 'reference' } } });
    for (const name of ['shared/contract/kit.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'resource-contract.js', 'ProcessContract.js']) load(stageContext, name);
    const Stage = load(stageContext, 'ProcessStageEditor.jsx');
    const stageRows = [{ ref: 'r5', sequence: 5, label: '车削', op_type_label: '车床' }, { ref: 'r10', sequence: 10, label: '铣削', op_type_label: null },
      { ref: 'r20', sequence: 20, label: '下料', op_type_label: '锯切' }];
    const renderStage = () => stageHooks.render(() => Stage.usePage(stageRows));
    let paging = renderStage(); stageHooks.flush();
    assert.deepEqual(paging.rows.map(row => row.ref), ['r5', 'r10', 'r20']);
    paging.setQuery('0'); paging = renderStage(); stageHooks.flush();
    assert.deepEqual(paging.rows.map(row => row.ref), ['r10', 'r20'], '搜“0”命中工序号 10 与 20');
    paging.setQuery('锯'); paging = renderStage();
    assert.deepEqual(paging.rows.map(row => row.ref), ['r20']);
    const wfConfirmed = { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00Z' };
    const reviewTree = stageHooks.render(() => Stage.Review({
      before: { operations: [], external_groups: [], workflow: { stage: 'hours', ready: false, route: wfConfirmed, source: wfConfirmed, hours: { state: 'unconfirmed', confirmed_at: null } } },
      after: { operations: [], external_groups: [], workflow: { stage: 'ready', ready: true, route: wfConfirmed, source: wfConfirmed, hours: wfConfirmed } },
      onAccept() {}, disabled: false,
    }), 'stage-review');
    const reviewTbody = find(reviewTree, 'tbody');
    assert.deepEqual(reviewTbody.children.flat(Infinity).map(tr => tr.props.children[0].props.children[0]),
      ['当前阶段', '工时定额 · 确认状态', '工时定额 · 确认时间']);
  }

  {
    // 路线草稿与最新资料在同一道工序上冲突：没逐项选完就继续，拦下并提示中文原因；选完才合并。
    const RouteDraft = load(vm.createContext({ window: {} }), 'ProcessRouteDraft.js');
    const merged = RouteDraft.merge([{ seq: '10', op_type_name: '车削' }], [{ seq: '10', op_type_name: '铣削' }], [{ seq: '10', op_type_name: '磨削' }]);
    assert.deepEqual(Array.from(merged.conflicts, row => row.seq), ['10']);
    assert.throws(() => RouteDraft.resolve(merged, {}), error => error.message === '请逐项选择冲突工序要保留的内容。');
    assert.deepEqual(Array.from(RouteDraft.resolve(merged, { 10: 'latest' }), row => row.op_type_name), ['磨削']);

    // 录入窗口把这条 kit 错误原样交给错误框，不再二次包装；界面显示的就是它的中文原文。
    const entryHooks = hooks(), entryContext = vm.createContext({ window: {}, React: entryHooks.React, AbortController, DOMException, __wbStubs: {
      'resource-contract.js': {}, 'ProcessContract.js': { previewBody: (mode, routeRaw) => ({ mode, route_raw: routeRaw }) },
      'shared/session/query.js': { useQuery: () => ({ result: null, error: null, loading: false }) },
      'ProcessStageEditor.jsx': { usePage: rows => ({ rows, page: { number: 1, size: 50 }, setNumber() {} }), advancedDetail: (a, b) => a !== b, Pager: 'pager', Review: 'review', Groups: 'groups' },
      'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error', Issues: 'issues' },
      'ResourceForms.jsx': { Feedback: 'feedback' }, 'WorkbenchTerms.js': { refresh_latest: '刷新最新资料' } } });
    browser(entryContext, routeFetch({ 'POST /api/workbench/v1/process/*/route-preview': () => envelope({ operations: [{ sequence: 10, op_type_name: '铣削' }], diagnostics: [] }) }));
    const References = load(entryContext, 'WorkbenchReferences.jsx'), RouteEntry = load(entryContext, 'ProcessRouteEntry.jsx');
    const { useWriteBasis } = load(entryContext, 'shared/session/write-basis.js');
    const part = (label, snapshot) => ({ data: { ref: '7'.repeat(48), business_code: 'P-1', fields: { route_raw: '10: ' + label },
      operations: [{ sequence: 10, label, status: 'active' }] }, meta: { snapshot_ref: snapshot } });
    // 宿主（ProcessDetail）持有零件详情读取，录入窗口经 basis 读当前资料；宿主发布新读取就是最新资料到达。
    const entryRead = part('车削', 'snapshot-1');
    const entryProps = { guardOwner: 'entry-g', active: true, disabled: false, reloadingPart: false, refreshState: {}, subjectRetired: false, command: commandStub({ locked: false, phase: 'idle', error: null, isUnconfirmed: () => false, frozen: () => null, runRefresh: fn => fn(), abandon() {}, clearRejection() {} }), onClose() {}, onDirty() {}, onReloadPart: async () => null, onRefresh() {} };
    let entryBasis = null;
    const renderEntry = () => entryHooks.render(() => { entryBasis = useWriteBasis(entryProps.command.ledger, entryRead); return RouteEntry({ ...entryProps, basis: entryBasis }); });
    let entryTree = renderEntry(); entryHooks.flush();
    find(entryTree, 'textarea').onChange({ target: { value: '10: 铣削' } }); renderEntry(); entryHooks.flush();
    entryBasis.publish(part('磨削', 'snapshot-2')); renderEntry(); entryHooks.flush(); entryTree = renderEntry();
    find(entryTree, 'review').onAccept(); await answered(); renderEntry(); entryHooks.flush(); entryTree = renderEntry();
    assert(find(entryTree, 'input', props => props.name === 'route-conflict-10'), '本地与最新资料都改了工序 10，要求逐项选择');
    find(entryTree, 'review').onAccept(); entryTree = renderEntry();
    const conflictError = find(entryTree, 'error', props => props.error).error;
    assert(mod(entryContext, 'shared/contract/kit.js').isFailure(conflictError));
    const box = References.WorkbenchError({ error: conflictError });
    assert.deepEqual(box.props.children.flat(Infinity).filter(node => node && node.type === 'div').map(node => node.props.children.join('')),
      ['请逐项选择冲突工序要保留的内容。']);
    entryHooks.unmount();
  }

  {
    // 各领域错误框都经 WorkbenchError：kit 错误显示原文，程序内部错误（TypeError 等）只显示本领域的中文兜底句，原文进折叠区。
    const internal = new TypeError("Cannot read properties of undefined (reading 'data')");
    const visibleText = element => {
      if (!element || typeof element !== 'object') return element ? [String(element)] : [];
      if (typeof element.type === 'function') return visibleText(element.type(element.props));
      if (element.props.className === 'wb-ref') return [];
      return element.props.children.flat(Infinity).flatMap(visibleText);
    };
    const fresh = (React, stubs) => vm.createContext({ window: {}, React, AbortController, DOMException, __wbStubs: stubs });
    const displayHooks = hooks();
    const candidateContext = fresh(displayHooks.React, { 'ResourceControls.jsx': { default: { Button: 'button' }, Pager: 'pager' }, 'RunCandidateModel.js': {},
      'RunGenerationContract.js': {}, 'WorkbenchFormat.js': {}, 'WorkbenchTerms.js': {}, 'RunOperationEffort.jsx': 'effort', 'RunReasons.jsx': { Reasons: 'reasons' }, 'GanttRouteList.jsx': 'route-list' });
    const CandidateControls = load(candidateContext, 'RunCandidateControls.jsx'), candidateKit = mod(candidateContext, 'shared/contract/kit.js');
    assert.deepEqual(visibleText(CandidateControls.ErrorBox({ error: internal })), ['候选方案读取失败，请刷新后重试。']);
    assert.deepEqual(visibleText(CandidateControls.ErrorBox({ error: candidateKit.failure('候选方案已经不在本次排产里。') })), ['候选方案已经不在本次排产里。']);
    assert(!CandidateControls.ErrorBox({ error: null }).type(CandidateControls.ErrorBox({ error: null }).props), '没有错误时候选错误框不渲染内容');
    const historyContext = fresh(displayHooks.React, { 'ResourceControls.jsx': { default: { Button: 'button' }, Pager: 'pager' }, 'RunHistoryAPI.js': {},
      'WorkbenchTerms.js': {}, 'WorkbenchFormat.js': {}, 'RunGenerationContract.js': {} });
    const HistoryControls = load(historyContext, 'RunHistoryControls.jsx'), historyKit = mod(historyContext, 'shared/contract/kit.js');
    assert.deepEqual(visibleText(HistoryControls.ErrorBox({ error: internal })), ['排产记录读取失败，请重新查询。']);
    assert.deepEqual(visibleText(HistoryControls.ErrorBox({ error: historyKit.failure('数据已更新，请刷新后重试。', { code: 'snapshot_stale' }) })),
      ['数据已更新。', '数据已更新，请刷新后重试。']);
    assert(!HistoryControls.ErrorBox({ error: null }), '没有错误时历史错误框不渲染');
    // 历史走势经公开页挂载（真实 React 元素交共享树宿主展开）：读取边界分别以程序内部错误和快照过期结束，页面错误框给出同样的文案。
    let decisionReadError = null;
    const decisionContext = fresh(null, { 'DecisionHistoryAPI.js': { read: () => Promise.reject(decisionReadError) }, 'ResourceControls.jsx': { default: { Button: 'button' }, EmptyState: 'empty', Pager: 'pager' },
      'WorkbenchFormat.js': {}, 'WorkbenchTerms.js': { run_statuses: {} }, 'WorkbenchDatePickerModel.js': {}, 'shared/network/transport.js': {},
      'WorkbenchPageContext.jsx': { useSnapshot() {} }, 'DecisionHistoryChart.jsx': { Chart: 'chart' }, 'DecisionHistoryDetails.jsx': { Details: 'details', Sources: 'sources' } });
    decisionContext.self = decisionContext; vm.runInContext(fs.readFileSync(path.join(root, 'static/workbench/vendor/react-18.3.1.production.min.js'), 'utf8'), decisionContext);
    const { createTreeHost, walk } = require('../_support/hook_host.cjs'), decisionTree = createTreeHost(decisionContext.React);
    decisionContext.React = { ...decisionContext.React, ...decisionTree.hooks };
    const DecisionHistory = load(decisionContext, 'DecisionHistoryWorkspace.jsx').DecisionHistoryWorkspace, decisionKit = mod(decisionContext, 'shared/contract/kit.js');
    const shownError = node => typeof node === 'string' ? [node] : !node || typeof node !== 'object' ? [] : Array.isArray(node) ? node.flatMap(shownError) : node.props.className === 'wb-ref' ? [] : shownError(node.children);
    for (const [error, shown] of [[internal, ['历史资料读取失败，请重新查询。']],
      [decisionKit.failure('历史资料已更新，请刷新后重试。', { code: 'snapshot_stale' }), ['历史资料已更新。', '历史资料已更新，请刷新后重试。']]]) {
      decisionReadError = error;
      const decisionPage = decisionTree.mount(DecisionHistory, { initialContext: { query: { snapshot_ref: 'h'.repeat(32) } }, pageContext: {}, onNavigate() {}, renderTopics: () => null });
      await decisionPage.settle();
      assert.deepEqual(walk(decisionPage.tree).filter(node => node.type === 'strong' || node.props.role === 'alert').flatMap(shownError), shown);
      decisionPage.unmount();
    }
    // 恢复维护全屏页把状态查询错误交给系统维护的 ErrorBox（经 WorkbenchError），不再自己上屏 message。
    const restoreContext = vm.createContext({ window: {}, document: { body: {} }, React: displayHooks.React, ReactDOM: { createPortal: tree => tree }, AbortController, DOMException, __wbStubs: {
      'SystemMaintenanceControls.jsx': { Button: 'button', ErrorBox: 'error' }, 'SystemMaintenanceAPI.js': {}, 'WorkbenchReferences.jsx': { WorkbenchReference: 'reference' },
      'SystemRestoreStatus.js': { describe: () => ({ title: '系统维护', state: '维护停止', guidance: '请查询状态。', origin: '维护记录', uncertain: true }), hostLabels: { restart_required: '需要重启' } },
      'WorkbenchFormat.js': {}, 'WorkbenchTerms.js': { download_started: name => name } } });
    const RestorePanel = load(restoreContext, 'SystemRestorePanel.jsx');
    const restoreTree = displayHooks.render(() => RestorePanel({ command: { host: { state: 'restart_required', job_ref: null }, intent: null, hostError: internal,
      error: null, result: null, busy: false, hostBusy: false, selection: null, inspectHost() {} }, theme: 'light', onSetTheme() {} }));
    assert.strictEqual(find(restoreTree, 'error').error, internal);
    assert(!JSON.stringify(restoreTree).includes(internal.message), 'The restore screen never puts the raw message on screen itself');
    const baselineContext = fresh(displayHooks.React, { 'RunCandidateModel.js': {}, 'RunBaselineModel.js': {}, 'ResourceControls.jsx': { Button: 'button' },
      'WorkbenchControls.jsx': {}, 'shared/session/query.js': { useQuery() {} }, 'RunBaselineAPI.js': {}, 'WorkbenchFormat.js': {} });
    const BaselineControls = load(baselineContext, 'RunBaselineControls.jsx');
    const baselinePanel = displayHooks.render(() => BaselineControls.Panel({ state: { enabled: true, busy: false, error: internal, result: null, retry() {} }, rows: [] }));
    assert.deepEqual(visibleText(baselinePanel).filter(text => text !== '刷新原安排'), ['排产时的原安排读取失败，请点「刷新原安排」重试。']);

    // 保存已确认、随后刷新失败：原错误对象原样交给错误框，“已保存”这层意思由调用侧固定的中文说明给出，不把原文拼进新错误。
    const detailHooks = hooks(), detailCommand = commandStub({ phase: 'idle', intent: null, busy: false, result: null, error: null, isUnconfirmed: () => false, frozen: () => null, reset: () => true });
    const detailEntity = { ref: '7'.repeat(48), business_code: 'P-07', label: '测试零件', fields: { route_raw: '', route_parsed: 'yes', remark: '' },
      operations: [], external_groups: [], issues: [], relationships: { batch_count: 0, operation_count: 0 },
      workflow: { stage: 'route', ready: false, route: { state: 'missing', confirmed_at: null }, source: { state: 'locked', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null } } };
    // 提交已确认、随后回读零件详情失败：程序内部错误原样交给错误框。
    // 主查询结果是同一个读取对象（与 useQuery 一致），宿主据它建写入依据持有者。
    const detailRead = { data: detailEntity, meta: { source: 'production', snapshot_ref: 's'.repeat(32) }, warnings: [] };
    const detailContext = fresh(detailHooks.React, { 'ProcessContract.js': { workflowStateLabel: () => '待确认', groupIndex: () => new Map(), sourceLabel: String, groupCycle: () => '' },
      'shared/network/transport.js': { read: async () => { throw internal; } },
      'shared/session/command-session.js': { useCommand: () => detailCommand },
      'shared/session/query.js': { useQuery: () => ({ result: detailRead, error: null, loading: false, reload() {} }) },
      'ProcessStageEditor.jsx': { location: () => ({}), usePage: () => ({ rows: [], page: { number: 1 } }), useFocus() {}, Search: 'search', Pager: 'pager', Confirmation: 'confirmation', Groups: 'groups', value: String },
      'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error', Issues: 'issues' }, 'WorkbenchReferences.jsx': { WorkbenchReference: 'reference' },
      'ProcessControls.jsx': 'file-buttons', 'WorkbenchTerms.js': {},
      'WorkbenchGuards.js': { useDirtyGuard() {} }, 'ResourceForms.jsx': { Feedback: 'feedback' }, 'ProcessSourceEditor.jsx': 'source-editor', 'ProcessHoursEditor.jsx': 'hours-editor',
      'ProcessRouteEntry.jsx': 'route-entry', 'ProcessFileActions.jsx': 'file-actions' });
    browser(detailContext, routeFetch({}));
    const ProcessDetail = load(detailContext, 'ProcessDetail.jsx');
    const detailProps = { partRef: '7'.repeat(48), onClose() {}, onCommitted() {} };
    const renderDetail = () => detailHooks.render(() => { const session = ProcessDetail(detailProps); return session.type(session.props); });
    renderDetail(); detailHooks.flush(); let detailTree = renderDetail();
    const routeSection = find(detailTree, 'div', props => props.role === 'tabpanel' && props.id && props.id.endsWith('-route'));
    const routeView = routeSection.children[0].type(routeSection.children[0].props);
    const parsedFieldValue = view => find(view, 'dl', props => props.className === 'process-fields').children.flat(Infinity)[1].props.children[1].props.children[0];
    assert.equal(parsedFieldValue(routeView), '已解析');
    const unparsedView = routeSection.children[0].type({ ...routeSection.children[0].props, entity: { ...detailEntity, fields: { ...detailEntity.fields, route_parsed: 'no' } } });
    assert.equal(parsedFieldValue(unparsedView), '未解析');
    find(routeView, 'file-buttons').onAction('route', 'import');
    detailTree = renderDetail(); detailHooks.flush(); detailTree = renderDetail();
    find(detailTree, 'file-actions').onCommitted({ receipt_ref: 'r'.repeat(32) }); await answered(); detailTree = renderDetail();
    assert.strictEqual(find(detailTree, 'error', props => props.error).error, internal);
    assert(find(detailTree, 'p', props => props.role === 'alert' && props.children.join('').startsWith('文件已保存，但刷新零件详情失败。')));
    detailHooks.unmount();
  }

  {
  // Column typing stays local until Enter or the existing search button submits it.
  const filterHooks = hooks(), facetRequests = [], filterModel = { rule: () => ({ mode: 'exclude', values: [] }), ruleSet: rule => new Set(rule.values), signature: JSON.stringify,
    toolbarScope: () => ({}), facets: value => value, selection: value => value, groupState: () => ({ all: false, mixed: false }) };
  // 设备列的列值走真实资源 API 与 transport，只替换网络应答。
  const facetPath = 'POST /api/workbench/v1/entities/machine/facets', keysPath = 'POST /api/workbench/v1/entities/machine/facet-selection';
  const filterRoutes = { [facetPath]: call => { facetRequests.push(call.body); return envelope({ options: [], page: { number: 1, pages: 1, total: 0 } }, { snapshot_ref: 'f'.repeat(32) }); },
    [keysPath]: () => envelope({ keys: [] }) };
  const filterStubs = { 'ResourceTableFilterModel.js': filterModel, 'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error' } };
  const filterContext = vm.createContext({ window: {}, __wbStubs: filterStubs, React: { ...filterHooks.React, useLayoutEffect() {} }, ReactDOM: { createPortal: tree => tree }, document: { body: {} }, AbortController });
  browser(filterContext, routeFetch(filterRoutes)); const ResourceTableFilter = load(filterContext, 'ResourceTableFilter.jsx');
  const makePreparedRule = value => { const base = value || { mode: 'exclude', values: [] }; return { rule: { ...base, keys: new Set(base.values) }, error: null }; };
  const filterProps = { column: { key: 'label', title: '名称' }, kind: 'machine', baseScope: {}, scopeKey: '{}', preparedRule: makePreparedRule(null), owner: { closest: () => null }, onFilter() {}, onClose() {} };
  const renderFilter = () => filterHooks.render(() => ResourceTableFilter(filterProps));
  let filterTree = renderFilter(); filterHooks.flush(); await answered(); filterTree = renderFilter();
  assert.equal(facetRequests.length, 1);
  find(filterTree, 'input', props => props['aria-label'] === '搜索名称列值').onChange({ target: { value: '待提交' } });
  filterTree = renderFilter(); filterHooks.flush(); await answered(); assert.equal(facetRequests.length, 1);
  for (const composition of [{ isComposing: true }, { keyCode: 229 }, { nativeEvent: { isComposing: true } }, { nativeEvent: { keyCode: 229 } }]) {
    find(filterTree, 'input', props => props['aria-label'] === '搜索名称列值').onKeyDown({ key: 'Enter', ...composition,
      preventDefault() { assert.fail('IME confirmation keeps its default input behavior'); }, stopPropagation() { assert.fail('IME confirmation is not intercepted as search submission'); } });
    filterTree = renderFilter(); filterHooks.flush(); await answered(); assert.equal(facetRequests.length, 1, 'IME confirmation does not submit the unconfirmed query');
  }
  find(filterTree, 'input', props => props['aria-label'] === '搜索名称列值').onKeyDown({ key: 'Enter', preventDefault() {}, stopPropagation() {} });
  filterTree = renderFilter(); filterHooks.flush(); await answered(); filterTree = renderFilter();
  assert.equal(facetRequests.length, 2); assert.equal(facetRequests.at(-1).query, '待提交');
  find(filterTree, 'input', props => props['aria-label'] === '搜索名称列值').onChange({ target: { value: '按钮提交' } }); filterTree = renderFilter();
  find(filterTree, 'button', props => props['aria-label'] === '搜索列值').onClick(); renderFilter(); filterHooks.flush(); await answered();
  assert.equal(facetRequests.length, 3); assert.equal(facetRequests.at(-1).query, '按钮提交'); filterHooks.unmount();

  // 列值和全部匹配值都走真实 useQuery，只替换数据来源的应答：换查询时中止旧读取、丢弃晚到的应答；读取出错后重试期间不闪回旧列值；
  // 同一份全部匹配值在勾选让它暂时用不上、再用上时沿用已读结果，不重读。
  const heldHooks = hooks(), heldFacets = [], heldKeys = [];
  const held = (list, call) => new Promise(done => list.push({ query: call.body, signal: call.signal, resolve: value => done(json(value)),
    reject: message => done(json(failure('read_failed', message), 500)) }));
  const heldRoutes = { [facetPath]: call => held(heldFacets, call), [keysPath]: call => held(heldKeys, call) };
  const heldModel = { ...filterModel, rule: value => value || { mode: 'exclude', values: [] } };
  const heldContext = vm.createContext({ window: {}, __wbStubs: { ...filterStubs, 'ResourceTableFilterModel.js': heldModel },
    React: { ...heldHooks.React, useLayoutEffect() {} }, ReactDOM: { createPortal: tree => tree }, document: { body: {} }, AbortController });
  browser(heldContext, routeFetch(heldRoutes)); const HeldFilter = load(heldContext, 'ResourceTableFilter.jsx');
  let heldProps = { ...filterProps, preparedRule: makePreparedRule(null) };
  const renderHeld = () => { const tree = heldHooks.render(() => HeldFilter(heldProps)); heldHooks.flush(); return tree; };
  // 列值应答落地后的那一轮渲染才发出全部匹配值读取，再等一轮它的请求才到网络桩。
  const settleHeld = async () => { for (let i = 0; i < 2; i++) { renderHeld(); await answered(); } return renderHeld(); };
  const facetPage = (key, snapshot) => envelope({ options: [{ key, label: key, count: 1 }], page: { number: 1, pages: 1, total: 1 } }, { snapshot_ref: snapshot.padEnd(32, '0') });
  const heldOption = (tree, key) => find(tree, 'label', props => props['data-facet-key'] === key);
  const heldSearch = async text => {
    const tree = renderHeld(); find(tree, 'input', props => props['aria-label'] === '搜索名称列值').onChange({ target: { value: text } });
    find(renderHeld(), 'button', props => props['aria-label'] === '搜索列值').onClick(); return settleHeld();
  };
  let heldTree = await settleHeld(); assert.equal(heldFacets.length, 1);
  heldTree = await heldSearch('新'); assert.equal(heldFacets.length, 2);
  assert.equal(heldFacets[0].signal.aborted, true, '换查询中止上一轮列值读取');
  heldFacets[0].resolve(facetPage('旧值', 'facet-old')); heldTree = await settleHeld();
  assert(!heldOption(heldTree, '旧值'), '晚到的上一轮列值不上屏');
  assert(find(heldTree, 'p', props => props.role === 'status' && props.children.includes('正在读取列值…')));
  heldFacets[1].resolve(facetPage('新值', 'facet-new')); heldTree = await settleHeld();
  assert(heldOption(heldTree, '新值')); assert.equal(heldKeys.length, 1, '有搜索词时读全部匹配值');
  heldTree = await heldSearch('出错'); heldFacets[2].reject('列值读取失败'); heldTree = await settleHeld();
  assert(!heldOption(heldTree, '新值'), '列值读取失败后不显示新值'); assert.equal(find(heldTree, 'error', props => props.error).error.message, '列值读取失败');
  find(heldTree, 'button', props => props.children.flat(Infinity).includes('回到第 1 页重新查询')).onClick(); heldTree = await settleHeld();
  assert.equal(heldFacets.length, 4); assert(!heldOption(heldTree, '新值'), '重试期间不闪回出错前的列值');
  assert(!find(heldTree, 'error', props => props.error), '重试时清掉上次的失败提示');
  heldHooks.unmount(); assert.equal(heldFacets[3].signal.aborted, true);
  const keyHooks = hooks(); heldFacets.length = 0; heldKeys.length = 0;
  heldContext.React = { ...keyHooks.React, useLayoutEffect() {} };
  const renderKeys = () => { const tree = keyHooks.render(() => HeldFilter(heldProps)); keyHooks.flush(); return tree; };
  const settleKeys = async () => { for (let i = 0; i < 2; i++) { renderKeys(); await answered(); } return renderKeys(); };
  const picked = { mode: 'include', values: ['甲'] }, pickedPrepared = makePreparedRule(picked), emptyPrepared = makePreparedRule(null);
  heldProps = { ...heldProps, preparedRule: pickedPrepared }; await settleKeys(); heldFacets[0].resolve(facetPage('甲', 'facet-keys')); await settleKeys();
  assert.equal(heldKeys.length, 1, '勾了值才读全部匹配值'); heldKeys[0].resolve(envelope({ keys: ['甲'] })); await settleKeys();
  heldProps = { ...heldProps, preparedRule: emptyPrepared }; await settleKeys();
  heldProps = { ...heldProps, preparedRule: pickedPrepared }; let keyTree = await settleKeys();
  assert.equal(heldKeys.length, 1, '同一份全部匹配值暂时用不上再用上，沿用已读结果不重读');
  assert(!find(keyTree, 'span', props => props.role === 'status' && props.children.includes('正在读取全部匹配值…')), '沿用已读的全部匹配值时不显示读取中');
  keyHooks.unmount();

  // Choice search typing reuses original relation labels, selection sets and option catalog indices until submitted.
  const choiceHooks = hooks(); let choiceOriginalReads = 0, choiceEntityMaps = 0, choiceRequests = 0;
  const choiceRefA = 'a'.repeat(48), choiceRefB = 'b'.repeat(48), choiceMissingRef = 'c'.repeat(48);
  const choiceEntities = [
    { ref: choiceRefA, label: '车削', status: null, fields: { category: 'internal' } },
    { ref: choiceRefB, label: '铣削', status: null, fields: { category: 'both' } }
  ];
  choiceEntities.map = function (...args) { choiceEntityMaps++; return Array.prototype.map.apply(this, args); };
  const choiceOriginal = {
    relationships: {
      skill_refs: [choiceRefA, choiceMissingRef],
      get skills() { choiceOriginalReads++; return [{ ref: choiceRefA, label: '车削' }, { ref: choiceMissingRef, label: '历史工种' }]; }
    }
  };
  const choiceStubs = {
    'resource-contract.js': { object: value => value !== null && typeof value === 'object' && !Array.isArray(value), fieldErrors: () => [] },
    'shared/ui/icons.jsx': { iconNodes: { search: [['circle', { cx: 11, cy: 11, r: 8 }]] } },
    'shared/ui/Button.jsx': { TransferIcon: 'transfer-icon' },
    'WorkbenchReferences.jsx': { WorkbenchError: 'workbench-error' }, 'WorkbenchFormat.js': { number: String }
  };
  const choiceContext = vm.createContext({ window: {}, __wbStubs: choiceStubs, React: choiceHooks.React, AbortController, DOMException, queueMicrotask });
  // 选项读取走真实资源 API 与 transport；应答体沿用 choiceEntities 这个数组本身，才能数出输入时有没有从应答重建选项。
  browser(choiceContext, routeFetch({ 'GET /api/workbench/v1/entities/op_type': () => {
    choiceRequests++;
    const response = json({}); response.json = async () => envelope({ entities: choiceEntities, page: { number: 1, pages: 1, total: 2, size: 50 } }, { snapshot_ref: 'c'.repeat(32) });
    return response;
  } }));
  load(choiceContext, 'shared/session/query.js'); const ChoiceResourceControls = load(choiceContext, 'ResourceControls.jsx');
  const choiceProps = {
    field: { key: 'skill_refs', label: '可做工种', kind: 'op_type', category: 'internal', multiple: true },
    value: [choiceRefA, choiceMissingRef],
    original: choiceOriginal,
    onChange() {}
  };
  let choiceTree;
  for (let i = 0; i < 4; i++) {
    choiceTree = choiceHooks.render(() => ChoiceResourceControls.Choice(choiceProps));
    choiceHooks.flush();
    await answered();
  }
  assert.equal(choiceRequests, 1);
  const originalReadsBeforeTyping = choiceOriginalReads, entityMapsBeforeTyping = choiceEntityMaps;
  for (const text of ['车', '车削', '车削精']) {
    find(choiceTree, 'input', props => props['aria-label'] === '搜索可做工种').onChange({ target: { value: text } });
    choiceTree = choiceHooks.render(() => ChoiceResourceControls.Choice(choiceProps));
    choiceHooks.flush();
  }
  assert.equal(choiceOriginalReads - originalReadsBeforeTyping, 0, 'Typing in Choice search box does not rebuild originalByRef');
  assert.equal(choiceEntityMaps - entityMapsBeforeTyping, 0, 'Typing in Choice search box does not rebuild options from response entities');
  assert.equal(choiceRequests, 1, 'Typing in Choice search box does not query the server before Enter or button click');
  choiceHooks.unmount();

  // New operation types read the saved entity only; the create context was already loaded.
  const createHooks = hooks(); let savedDetails = 0, savedLists = 0, committed = 0;
  const createCommand = commandStub({ phase: 'done', locked: false, reset: () => true, intent: { kind: 'op_type', action: 'create' }, result: { result: 'committed', receipt_ref: 'created' } });
  const newTypeRef = '5'.repeat(48);
  // 新增窗自己读的新增列表：useQuery 每轮返回同一个读取对象。
  const createList = { result: { data: { create_context: {} }, meta: {} } };
  const createStubs = { 'resource-contract.js': { resultRef: () => newTypeRef },
    'shared/session/command-session.js': { useCommand: () => createCommand },
    'shared/session/query.js': { useQuery: () => createList },
    'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error' }, 'ResourceForms.jsx': 'resource-form' };
  const createContext = vm.createContext({ window: {}, __wbStubs: createStubs, React: createHooks.React, AbortController });
  browser(createContext, routeFetch({ 'GET /api/workbench/v1/entities/op_type/*': call => { savedDetails++; return envelope({ ref: call.path.split('/').at(-1) }); },
    'GET /api/workbench/v1/entities/op_type': () => { savedLists++; return envelope({ entities: [], page: { number: 1, size: 20, total: 0 } }); } }));
  const ProcessOpTypeCreate = load(createContext, 'ProcessOpTypeCreate.jsx');
  const createProps = { onClose() {}, onCommitted() { committed++; } };
  const renderCreate = () => createHooks.render(() => ProcessOpTypeCreate(createProps));
  renderCreate(); createHooks.flush(); renderCreate(); createHooks.flush(); await answered();
  const created = renderCreate(); assert.equal(created.props.refreshState.done, true); assert.deepEqual([savedDetails, savedLists, committed], [1, 0, 1]); createHooks.unmount();
  }

  {
  // Actual read failures retain the existing range form and its selected resource.
  const actualHooks = hooks(), rangeHooks = hooks(), actualReads = [], actualPlan = '4'.repeat(48), actualResource = '5'.repeat(48), otherResource = '6'.repeat(48);
  let actualGraphBuilds = 0;
  const actualFailure = Object.assign(Error('现场实际甘特数据超过读取容量，请缩小范围。'), { code: 'query_too_large', status: 413 });
  const actualWindow = {};
  const actualStubs = { 'FieldContract.js': { quantityReasons: {}, states: { partial: '部分报工' }, date: String, quantity: value => String(value) },
    'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Modal: 'modal' }, 'PlanAPI.js': {}, 'ActualGanttAPI.js': {},
    'WorkbenchTerms.js': { current_official: '当前正式计划', data_as_of: String, plan_version: String }, 'WorkbenchPageContext.jsx': { useSnapshot() {} }, 'WorkbenchCaption.jsx': { useCaption() {} },
    'WorkbenchControls.jsx': { EmptyState: 'empty' }, 'GanttPresentation.js': { axis: () => ({ ticks: [] }) }, 'GanttPresentationUI.jsx': { Axis: 'axis' },
    'GanttGraph.js': { create: () => { actualGraphBuilds++; return { nodes: new Map() }; }, selection: () => ({ critical: new Set(), related: new Set() }), locationIndex: () => ({}), paths: () => ({}) },
    'GanttGraphLayer.jsx': { Controls: 'graph-controls', Lines: 'graph-lines' }, 'ActualGanttRows.jsx': 'actual-rows' };
  const actualContext = vm.createContext({ window: actualWindow, __wbStubs: actualStubs, React: actualHooks.React, AbortController, cancelAnimationFrame() {} });
  for (const name of ['WorkbenchFormat.js', 'PointContract.js', 'PointGanttModel.js', 'PlanGanttModel.js', 'ActualGanttModel.js', 'ActualGanttWindow.js', 'ActualGanttContract.js', 'ActualGanttControls.jsx']) load(actualContext, name);
  const ActualModel = mod(actualContext, 'ActualGanttModel.js'), ActualControls = mod(actualContext, 'ActualGanttControls.jsx'), ActualHours = mod(actualContext, 'shared/hours.js');
  {
    let gapArrayGets = 0, gapElementReads = 0;
    const rawGaps = ['缺开工时间', '缺完成数量', '缺有效工时'].map(text => ({ get message() { gapElementReads++; return text; } }));
    const gapLabels = new Map([[actualResource, '当前设备'], [otherResource, '备用设备']]);
    const gapReportA = { report_ref: 'a'.repeat(48), report_no: 'RG-01', actual_start: '2026-10-12T08:00:00', actual_end: '2026-10-12T09:00:00',
      completed_quantity: 4, effective_processing_hours: 1, actual_machine_ref: actualResource, actual_operator_ref: null, remark: '首报' };
    const gapReportB = { report_ref: 'b'.repeat(48), report_no: 'RG-02', actual_start: '2026-10-12T09:00:00', actual_end: '2026-10-12T10:00:00',
      completed_quantity: 6, effective_processing_hours: 1, actual_machine_ref: otherResource, actual_operator_ref: null, remark: '次报' };
    const gapItem = {
      task: { task_ref: 'c'.repeat(48), batch_id: 'B-GAP', sequence: 1, process_label: '精车', piece_id: null,
        quantity: 10, batch_quantity: 10, start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', machine_ref: actualResource, operator_ref: null },
      deviation: { complete: false, finish_late: false, unclosed: false },
      execution: { execution_state: 'partial', known_completed_quantity: 4, remaining_quantity: 6, confirmed_finish: null,
        get data_gaps() { gapArrayGets++; return rawGaps; }, reports: [gapReportA, gapReportB] }
    };
    const markA = { key: gapReportA.report_ref, kind: 'actual', report: gapReportA }, markB = { key: gapReportB.report_ref, kind: 'actual', report: gapReportB };
    const firstTitle = ActualModel.markTitle(markA, gapItem, gapLabels);
    for (let i = 1; i < 30; i++) assert.equal(ActualModel.markTitle(markA, gapItem, gapLabels), firstTitle);
    const linesA = ActualModel.describe(gapItem, gapLabels, gapReportA);
    const linesB = ActualModel.describe(gapItem, gapLabels, gapReportB);
    const secondTitle = ActualModel.markTitle(markB, gapItem, gapLabels);
    assert.equal(gapArrayGets, 1, 'ActualGanttModel.describe/markTitle reads execution.data_gaps once per (item, labels)');
    assert.equal(gapElementReads, rawGaps.length, 'ActualGanttModel.describe/markTitle traverses data_gaps once across repeated hover and report switches');
    assert(firstTitle.includes('本次报工：RG-01') && secondTitle.includes('本次报工：RG-02'));
    assert(linesA.some(line => line.includes('RG-01')) && linesB.some(line => line.includes('RG-02')));
  }
  {
    const ActualContract = mod(actualContext, 'ActualGanttContract.js');
    const contractQuery = ActualContract.scope({
      plan_ref: actualPlan, range_start: '2026-10-12T08:00:00', range_end: '2026-10-12T16:00:00',
      plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13',
      resource_type: 'machine', resource_ref: actualResource, batch_ids: [' B1 ', 'B1，B2', 'B3'],
    });
    const makeWorkspacePayload = scopePatch => ({
      meta: { snapshot_ref: 'actual-scope-snap' },
      data: {
        plan: { plan_ref: actualPlan },
        scope: {
          kind: 'actual_gantt', source: 'production', plan_ref: actualPlan,
          range_start: '2026-10-12T08:00:00', range_end: '2026-10-12T16:00:00',
          plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13',
          resource_type: 'machine', resource_ref: actualResource,
          batch_ids: ['B3', 'B1，B2', ' B1 '],
          task_ref: null,
          ...scopePatch,
        },
        items: [],
      },
    });
    const validPayload = makeWorkspacePayload({});
    assert.equal(JSON.stringify(ActualContract.workspace(validPayload, contractQuery)), JSON.stringify(validPayload),
      'Unordered batch_ids preserving whitespace and fullwidth commas must pass ActualGanttContract.workspace');
    // The contract admits each report's exact hours text once into a new result; the response itself is not rewritten.
    const hoursPayload = text => ({ ...validPayload, data: { ...validPayload.data, items: [
      { task: {}, execution: { reports: [{ report_ref: 'r'.repeat(48), effective_processing_hours_exact: text }] } }] } });
    const sent = hoursPayload('0.5'), admitted = ActualContract.workspace(sent, contractQuery);
    assert.deepEqual([admitted.data.items[0].execution.reports[0].effective_processing_hours_exact.coefficient, admitted.data.items[0].execution.reports[0].effective_processing_hours_exact.scale], [BigInt(5), 1]);
    assert.equal(sent.data.items[0].execution.reports[0].effective_processing_hours_exact, '0.5');
    assert.strictEqual(ActualContract.workspace(hoursPayload(null), contractQuery).data.items[0].execution.reports[0].effective_processing_hours_exact, null);
    for (const text of ['1.50', '1e-7']) assert.throws(() => ActualContract.workspace(hoursPayload(text), contractQuery), /读到的报工工时格式不对/);
    const singleTaskRef = 'c'.repeat(48);
    const singleTaskQuery = ActualContract.scope({ plan_ref: actualPlan, task_ref: singleTaskRef });
    const singleTaskPayload = {
      meta: { snapshot_ref: 'actual-task-snap' },
      data: {
        plan: { plan_ref: actualPlan },
        scope: {
          kind: 'actual_gantt', source: 'production', plan_ref: actualPlan,
          range_start: null, range_end: null, plan_finish_date_from: null, plan_finish_date_to: null,
          resource_type: null, resource_ref: null, batch_ids: [], task_ref: singleTaskRef,
        },
        items: [],
      },
    };
    assert.equal(JSON.stringify(ActualContract.workspace(singleTaskPayload, singleTaskQuery)), JSON.stringify(singleTaskPayload));
    assert.throws(() => ActualContract.scope({ plan_ref: actualPlan, task_ref: 'bad-task' }), /来源任务编号无效/);
    assert.throws(() => ActualContract.scope({ plan_ref: actualPlan, format: 'csv', snapshot_ref: 's'.repeat(32) }), /查询范围里有不认识的项/);
  }
  let ActualWorkspace = load(actualContext, 'ActualGanttWorkspace.jsx');
  // Workspace-ownership check: ActualGanttAPI's own validation is covered by the actual Gantt contracts; the workspace hands it the scope state.
  const actualProps = { initialContext: { plan_ref: actualPlan, scope: { resource_type: 'machine', resource_ref: actualResource, batch_ids: ['OLD'] } } };
  actualStubs['ActualGanttAPI.js'].load = async input => {
      actualReads.push(JSON.parse(JSON.stringify(input)));
      if (!input.plan_finish_date_from) throw actualFailure;
      return { meta: { as_of: '2026-10-12T12:00:00', snapshot_ref: 'actual-range' }, data: { scope: input,
        plan: { plan_ref: actualPlan, display_name: '正式计划', kind: 'official', is_current_official: true, version: 1 },
        resources: [{ ref: otherResource, kind: 'machine', label: 'M1' }, ...((input.batch_ids || []).includes('ONLY-M1') ? [] : [{ ref: actualResource, kind: 'machine', label: 'M2' }])], items: [], task_count: 0,
        axis_span: { start: '2026-10-12T08:00:00', end: '2026-10-12T16:00:00' },
        execution_summary: { complete: 0, reported: 0, pending: 0, average_finish_deviation_minutes: null }, gantt_graph: {} } };
  };
  let actualTree, rangeTree;
  const renderActual = async () => {
    for (let index = 0; index < 4; index++) {
      actualContext.React = actualHooks.React;
      actualTree = actualHooks.render(() => ActualWorkspace.ActualGanttSession(actualProps)); actualHooks.flush(); await turns();
    }
    const props = find(actualTree, ActualControls.Range);
    assert(props, 'A selected plan keeps its range form after the first read fails');
    actualContext.React = rangeHooks.React;
    rangeTree = rangeHooks.render(() => ActualControls.Range(props)); rangeHooks.flush();
  };
  await renderActual(); assert.equal(actualReads.length, 1); assert.equal(actualGraphBuilds, 0);
  assert.strictEqual(find(actualTree, 'error').error, actualFailure); assert(!find(actualTree, 'actual-rows'), '实绩读取失败时不显示实绩行');
  let resourceSelect = find(rangeTree, 'select');
  assert.equal(resourceSelect.disabled, true); assert.equal(resourceSelect.value, actualResource);
  assert.equal(find(rangeTree, 'option').value, actualResource);
  assert(find(rangeTree, 'option').children.join('').includes('已选资源'));
  find(rangeTree, 'input', props => props['aria-label'] === '计划完工开始日').onChange({ target: { value: '2026-10-12' } });
  find(rangeTree, 'input', props => props['aria-label'] === '计划完工结束日').onChange({ target: { value: '2026-10-13' } });
  // Batch ids are an exact list: each entry is one complete id, never split on commas or trimmed.
  const batchEntry = () => find(rangeTree, 'input', props => props['aria-label'] === '批次号');
  const rangeButton = label => find(rangeTree, 'button', props => props['aria-label'] === label || props.children.join('') === label);
  assert.equal(find(rangeTree, 'summary').children.join(''), '已选 1 个批次');
  find(rangeTree, 'details').onToggle({ currentTarget: { open: true } }); await renderActual();
  assert.equal(find(rangeTree, 'span', props => props.className === 'fg-batch-id').children.join(''), 'OLD', 'The open list shows each id as written');
  rangeButton('移除批次 OLD').onClick(); await renderActual(); assert(!find(rangeTree, 'details'), 'Removing the last id hides the list');
  batchEntry().onChange({ target: { value: 'B1，B2' } }); await renderActual(); rangeButton('添加批次').onClick();
  batchEntry().onChange({ target: { value: ' B1 ' } }); await renderActual(); batchEntry().onKeyDown({ key: 'Enter', preventDefault() {} });
  batchEntry().onChange({ target: { value: 'B1，B2' } }); await renderActual(); rangeButton('添加批次').onClick();
  batchEntry().onChange({ target: { value: '   ' } }); await renderActual(); assert.equal(rangeButton('添加批次').disabled, true, 'A blank entry is not a batch id');
  batchEntry().onChange({ target: { value: 'B,1' } }); await renderActual();
  assert.equal(find(rangeTree, 'summary').children.join(''), '已选 2 个批次', 'An id already in the list is not added twice');
  assert.equal(actualReads.length, 1, 'Editing dates and batches does not read or retry');
  find(rangeTree, 'form').onSubmit({ preventDefault() {} }); await renderActual();
  assert.equal(actualReads.length, 2, 'Applying the manual scope performs one new read'); assert.equal(actualGraphBuilds, 1);
  assert.deepEqual(actualReads[1], { plan_ref: actualPlan, resource_type: 'machine', resource_ref: actualResource,
    batch_ids: ['B1，B2', ' B1 ', 'B,1'], plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13' }, 'The typed but not yet added id is applied as one more exact id');
  assert.equal(find(actualTree, 'error').error, null); assert(find(actualTree, 'actual-rows'));
  resourceSelect = find(rangeTree, 'select'); assert.equal(resourceSelect.disabled, false); assert.equal(resourceSelect.value, actualResource);
  find(rangeTree, 'input', props => props['aria-label'] === '计划完工开始日').onChange({ target: { value: '2026-10-13' } });
  find(rangeTree, 'input', props => props['aria-label'] === '计划完工结束日').onChange({ target: { value: '2026-10-14' } });
  rangeButton('清空批次').onClick(); batchEntry().onChange({ target: { value: 'ONLY-M1' } });
  await renderActual(); assert.equal(actualReads.length, 2);
  find(rangeTree, 'form').onSubmit({ preventDefault() {} }); await renderActual(); assert.equal(actualReads.length, 3); assert.equal(actualGraphBuilds, 2);
  const narrowedResources = find(actualTree, ActualControls.Range).resources;
  assert.deepEqual(Array.from(narrowedResources, row => row.ref), [otherResource]);
  resourceSelect = find(rangeTree, 'select'); assert.equal(resourceSelect.disabled, false); assert.equal(resourceSelect.value, actualResource);
  const selectedOption = find(rangeTree, 'option', props => props.value === resourceSelect.value);
  assert(selectedOption, 'A resource absent from a successful narrowed result remains a real selected option');
  assert.equal(selectedOption.children.join(''), '已选资源（当前范围无记录）');
  find(rangeTree, 'form').onSubmit({ preventDefault() {} }); await renderActual(); assert.equal(actualReads.length, 4); assert.equal(actualGraphBuilds, 3);
  assert.deepEqual(actualReads[3], { plan_ref: actualPlan, resource_type: 'machine', resource_ref: actualResource,
    batch_ids: ['ONLY-M1'], plan_finish_date_from: '2026-10-13', plan_finish_date_to: '2026-10-14' });
  // The applied id is listed again; clearing the list also empties the typed id, so the next apply carries no batch scope at all.
  assert.equal(find(rangeTree, 'summary').children.join(''), '已选 1 个批次'); assert.equal(batchEntry().value, '');
  batchEntry().onChange({ target: { value: 'NEW' } }); await renderActual();
  rangeButton('清空批次').onClick(); await renderActual();
  assert.equal(batchEntry().value, '', 'Clearing batches also empties the typed id');
  assert(!find(rangeTree, 'details'), '清空批次后收起批次列表'); assert.equal(actualReads.length, 4);
  find(rangeTree, 'form').onSubmit({ preventDefault() {} }); await renderActual(); assert.equal(actualReads.length, 5);
  assert.deepEqual(actualReads[4], { plan_ref: actualPlan, resource_type: 'machine', resource_ref: actualResource,
    plan_finish_date_from: '2026-10-13', plan_finish_date_to: '2026-10-14' }, 'A cleared list never re-applies the typed id');
  assert.equal(batchEntry().value, '');
  actualHooks.unmount(); rangeHooks.unmount();
  {
    const catalogScopes = [], resolvedLoads = [];
    actualStubs['ActualGanttAPI.js'].load = async input => {
      resolvedLoads.push(JSON.parse(JSON.stringify(input)));
      return { meta: { as_of: '2026-10-12T12:00:00', snapshot_ref: 'actual-default-plan' }, data: { scope: input,
        plan: { plan_ref: actualPlan, display_name: '正式采用方案', kind: 'official', is_current_official: true, version: 1 },
        resources: [], items: [], task_count: 0, axis_span: { start: '2026-10-12T08:00:00', end: '2026-10-12T16:00:00' },
        execution_summary: { complete: 0, reported: 0, pending: 0, average_finish_deviation_minutes: null }, gantt_graph: {} } };
    };
    actualStubs['PlanAPI.js'].catalog = async scope => {
      catalogScopes.push(JSON.parse(JSON.stringify(scope)));
      return { data: { plans: catalogScopes.length > 1 ? [{ plan_ref: actualPlan, is_current_official: true }] : [] } };
    };
    const noCurrentHooks = hooks(); let noCurrentTree;
    for (let index = 0; index < 4; index++) {
      actualContext.React = noCurrentHooks.React;
      noCurrentTree = noCurrentHooks.render(() => ActualWorkspace.ActualGanttSession({ initialContext: {}, onNavigate() {} }));
      noCurrentHooks.flush(); await turns();
    }
    assert.deepEqual(catalogScopes, [{ collection: 'history', size: 1 }]);
    assert.equal(resolvedLoads.length, 0);
    assert.equal(find(noCurrentTree, 'error').error.message, '没有可读取的当前正式计划，请先选择计划。');
    noCurrentHooks.unmount();
    const currentHooks = hooks();
    for (let index = 0; index < 5; index++) {
      actualContext.React = currentHooks.React;
      currentHooks.render(() => ActualWorkspace.ActualGanttSession({ initialContext: {}, onNavigate() {} }));
      currentHooks.flush(); await turns();
    }
    assert.deepEqual(catalogScopes, [{ collection: 'history', size: 1 }, { collection: 'history', size: 1 }]);
    assert.deepEqual(resolvedLoads, [{ plan_ref: actualPlan }]);
    currentHooks.unmount();
  }

  // Field navigation carries a locator only when the current cohort and field query can contain it.
  let navigationHooks = hooks(); const navigationEvents = [], navigationSnapshots = [], selectedRef = '7'.repeat(48);
  const plannedOperator = '9'.repeat(48), reportedMachine = 'a'.repeat(48), reportedOperator = 'b'.repeat(48);
  actualStubs['WorkbenchPageContext.jsx'].useSnapshot = value => { if (value) navigationSnapshots.push(value); };
  const navigationTask = { task_ref: selectedRef, operation_ref: '8'.repeat(48), batch_id: 'B1', sequence: 10, process_label: '加工', piece_id: 27,
    start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', machine_ref: actualResource, operator_ref: plannedOperator, quantity: 10, batch_quantity: 10 };
  const navigationItem = { task: navigationTask, deviation: { complete: false, finish_late: false, unclosed: false },
    execution: { execution_state: 'partial', known_completed_quantity: 0, remaining_quantity: 10, confirmed_finish: null, data_gaps: [],
      reports: [{ report_ref: 'e'.repeat(48), report_no: 'RG-SEARCH-42', actual_start: navigationTask.start, actual_end: navigationTask.end,
        actual_machine_ref: reportedMachine, actual_operator_ref: reportedOperator, effective_processing_hours: 1, effective_processing_hours_exact: ActualHours.parseHours('1') }] } };
  actualStubs['ActualGanttAPI.js'].load = async input => ({ meta: { as_of: '2026-10-12T12:00:00', snapshot_ref: 'navigation-snapshot' }, data: {
      scope: input, plan: { plan_ref: actualPlan, display_name: '正式计划', kind: 'official', is_current_official: true, version: 1 },
      resources: [{ ref: actualResource, label: '当前设备' }, { ref: plannedOperator, label: '计划人员' }, { ref: otherResource, label: '其他设备专名' },
        { ref: reportedMachine, label: '实报设备' }, { ref: reportedOperator, label: '实报人员' }],
      items: input.batch_ids.includes('NONE') ? [] : [navigationItem], task_count: input.batch_ids.includes('NONE') ? 0 : 1,
      axis_span: { start: navigationTask.start, end: '2026-10-12T16:00:00' }, execution_summary: { complete: 0, reported: 1, pending: 0, average_finish_deviation_minutes: null }, gantt_graph: {} } });
  const navigationProps = { initialContext: { plan_ref: actualPlan, task_ref: selectedRef, scope: { batch_ids: [], plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13' } },
    onNavigate: (target, context) => navigationEvents.push({ target, context }) };
  const renderNavigation = async () => {
    let tree;
    for (let index = 0; index < 4; index++) {
      actualContext.React = navigationHooks.React;
      tree = navigationHooks.render(() => ActualWorkspace.ActualGanttSession(navigationProps)); navigationHooks.flush(); await turns();
    }
    return tree;
  };
  let navigationTree = await renderNavigation();
  const goField = () => { find(navigationTree, 'button', props => props.children.includes('现场记录')).onClick(); return navigationEvents.at(-1).context; };
  let fieldTarget = goField(); assert.equal(fieldTarget.task_ref, selectedRef); assert.equal(fieldTarget.operation_ref, navigationTask.operation_ref);
  // 有可定位的工序时现场记录按（计划、任务、工序）在整份计划里定位，范围只带计划：按计划基准筛的完工日期不带过去，
  // 免得把按排程行定位的这道工序筛掉；原实际甘特的完整筛选留在 return_to 里，返回时照原样恢复。
  assert.equal(JSON.stringify(fieldTarget.scope), JSON.stringify({ plan_ref: actualPlan }), 'A located task is opened by its plan alone, without a search or the plan-basis filters');
  assert.deepEqual(Array.from(fieldTarget.return_to.context.scope.batch_ids), []);
  assert.equal(fieldTarget.return_to.context.scope.plan_finish_date_from, '2026-10-12', 'The return context keeps the actual gantt filters');
  find(navigationTree, ActualControls.Toolbar).patch({ late: 'finishLate' }); navigationTree = await renderNavigation();
  assert.equal(find(navigationTree, 'actual-rows').model.items.length, 0); assert.equal(goField().task_ref, selectedRef,
    'A local late-only filter is not sent to field and must not discard a valid locator');
  // A search the selected task's field text does not contain leaves it out of the field query, so no locator is carried.
  find(navigationTree, ActualControls.Toolbar).patch({ query: '其他设备专名', late: 'all' }); navigationTree = await renderNavigation();
  assert.equal(find(navigationTree, 'actual-rows').model.items.length, 0);
  fieldTarget = goField();
  assert.equal(Object.prototype.hasOwnProperty.call(fieldTarget, 'task_ref'), false); assert.equal(Object.prototype.hasOwnProperty.call(fieldTarget, 'operation_ref'), false);
  assert.equal(fieldTarget.scope.query, '其他设备专名'); assert.equal(fieldTarget.return_to.context.task_ref, selectedRef);
  assert.equal(fieldTarget.scope.plan_finish_date_from, '2026-10-12', 'Without a locator field lists the full actual gantt scope');
  // R9 MINOR 7：不匹配搜索词下点击「计划甘特」不带旧选中工序定位，也不提示「定位所选工序」。
  find(navigationTree, 'button', props => props.children.includes('计划甘特')).onClick(); navigationTree = await renderNavigation();
  const queryNotice = find(navigationTree, 'p', props => props.className === 'fg-note' && props.role === 'status').children.join('');
  assert(!queryNotice.includes('定位所选工序'), queryNotice);
  find(navigationTree, 'button', props => props.children.includes('确认打开计划甘特')).onClick(); navigationTree = await renderNavigation();
  assert.equal(navigationEvents.at(-1).target, 'gantt');
  assert.equal(Object.prototype.hasOwnProperty.call(navigationEvents.at(-1).context, 'selected_task_ref'), false, '不匹配搜索词下跳计划甘特不携带旧选中定位');
  assert.equal(navigationEvents.at(-1).context.query, '其他设备专名');
  // 定位与搜索词只带一样：所选工序落在搜索里就只带定位，现场记录按整份计划定位它，不因两页搜索分词不同而找不到。
  for (const query of [' B1 ', '10', '加工', '27', '当前设备', '计划人员', '实报设备', '实报人员', ' rg-search-42 ']) {
    find(navigationTree, ActualControls.Toolbar).patch({ query }); navigationTree = await renderNavigation();
    assert.equal(find(navigationTree, 'actual-rows').model.items.length, 1, query + ' matches the selected task');
    fieldTarget = goField();
    assert.equal(fieldTarget.task_ref, selectedRef, query + ' preserves the task locator');
    assert.equal(fieldTarget.operation_ref, navigationTask.operation_ref, query + ' preserves the operation locator');
    assert.equal(JSON.stringify(fieldTarget.scope), JSON.stringify({ plan_ref: actualPlan }), query + ' is not sent with the locator');
    assert.equal(fieldTarget.return_to.context.scope.query, query, 'The return context keeps the actual gantt search');
  }
  // 没有选中工序时没有定位可带，搜索词照常带到现场记录。
  find(navigationTree, ActualControls.Toolbar).patch({ selected: null, query: '加工' }); navigationTree = await renderNavigation();
  fieldTarget = goField();
  assert.equal(Object.prototype.hasOwnProperty.call(fieldTarget, 'task_ref'), false); assert.equal(fieldTarget.scope.query, '加工', 'Without a selected task the search is carried to field');
  find(navigationTree, ActualControls.Toolbar).patch({ selected: selectedRef, query: ' rg-search-42 ' }); navigationTree = await renderNavigation();
  assert.equal(goField().task_ref, selectedRef);
  {
    // 换范围的读取进行中屏上是上一范围的过渡图：跳现场记录和计划甘特只按新范围打开，不带旧图上的选中工序。
    const loadActual = actualStubs['ActualGanttAPI.js'].load; let releaseLoad;
    actualStubs['ActualGanttAPI.js'].load = input => new Promise(resolve => { releaseLoad = () => resolve(loadActual(input)); });
    find(navigationTree, ActualControls.Range).onApply({ plan_ref: actualPlan, batch_ids: [], plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-14' }); navigationTree = await renderNavigation();
    const pendingField = goField();
    assert.equal(Object.prototype.hasOwnProperty.call(pendingField, 'task_ref'), false, 'A range read in flight does not carry the old picture selection to field');
    assert.equal(pendingField.scope.plan_finish_date_to, '2026-10-14');
    find(navigationTree, 'button', props => props.children.includes('计划甘特')).onClick(); navigationTree = await renderNavigation();
    // 确认提示连同跳转目标在点击时算定：读取完成后再确认，打开的仍是提示里说的目标，不在确认时按新读到的结果重算定位。
    releaseLoad(); navigationTree = await renderNavigation(); actualStubs['ActualGanttAPI.js'].load = loadActual;
    const pendingNotice = find(navigationTree, 'p', props => props.className === 'fg-note' && props.role === 'status').children.join('');
    assert(pendingNotice.includes('计划完工日期 2026-10-12 至 2026-10-14') && !pendingNotice.includes('定位所选工序'), pendingNotice);
    find(navigationTree, 'button', props => props.children.includes('确认打开计划甘特')).onClick();
    assert.equal(navigationEvents.at(-1).target, 'gantt'); assert.equal(Object.prototype.hasOwnProperty.call(navigationEvents.at(-1).context, 'selected_task_ref'), false,
      'A plan-gantt notice raised while a range read is in flight opens the target it announced, without the old picture selection');
    assert.equal(goField().task_ref, selectedRef, 'Once the new range is read the selection is located again');
  }
  find(navigationTree, ActualControls.Range).onApply({ plan_ref: actualPlan, batch_ids: ['NONE'],
    plan_finish_date_from: '2026-10-13', plan_finish_date_to: '2026-10-14' }); navigationTree = await renderNavigation();
  fieldTarget = goField(); assert.equal(Object.prototype.hasOwnProperty.call(fieldTarget, 'task_ref'), false);
  assert.equal(Object.prototype.hasOwnProperty.call(fieldTarget, 'operation_ref'), false);
  assert.equal(fieldTarget.return_to.context.task_ref, selectedRef); assert.equal(fieldTarget.scope.plan_finish_date_from, '2026-10-13');
  // R9 MINOR 7：0 结果新筛选下点击「计划甘特」不得穿透旧选中任务。
  find(navigationTree, 'button', props => props.children.includes('计划甘特')).onClick(); navigationTree = await renderNavigation();
  const emptyFilterNotice = find(navigationTree, 'p', props => props.className === 'fg-note' && props.role === 'status').children.join('');
  assert(!emptyFilterNotice.includes('定位所选工序'), emptyFilterNotice);
  find(navigationTree, 'button', props => props.children.includes('确认打开计划甘特')).onClick(); navigationTree = await renderNavigation();
  assert.equal(navigationEvents.at(-1).target, 'gantt');
  assert.equal(Object.prototype.hasOwnProperty.call(navigationEvents.at(-1).context, 'selected_task_ref'), false, '0 结果筛选下跳计划甘特不携带旧 selected_task_ref');
  navigationHooks.unmount(); navigationHooks = hooks();
  navigationProps.initialContext = fieldTarget.return_to.context;
  ActualWorkspace = load(actualContext, 'ActualGanttWorkspace.jsx');
  navigationTree = await renderNavigation();
  assert.equal(navigationSnapshots.at(-1).task_ref, selectedRef, 'A page reload drops the session cache but preserves the original return selection');
  assert.equal(goField().return_to.context.task_ref, selectedRef); navigationHooks.unmount();
  {
    // 浏览器里记住的旧查看状态还带着已退役的“剩余安排预计晚完成”筛选：按全部工序恢复，不卡住首屏；其他未知筛选照常拒绝。
    const remembered = fieldTarget.return_to.context;
    const rememberedLate = late => ({ ...remembered, actual_view: { ...remembered.actual_view, view: { ...remembered.actual_view.view, late } } });
    navigationHooks = hooks(); navigationProps.initialContext = rememberedLate('forecastLate'); navigationTree = await renderNavigation();
    assert.equal(find(navigationTree, 'error').error, null);
    assert.equal(find(navigationTree, ActualControls.Toolbar).view.late, 'all', 'A remembered forecastLate filter restores as every task');
    navigationHooks.unmount(); navigationHooks = hooks(); navigationProps.initialContext = rememberedLate('remainingLate'); navigationTree = await renderNavigation();
    assert.equal(find(navigationTree, 'error').error.message, '现场实际甘特的查看状态无效，没有改选其他工序。'); navigationHooks.unmount();
  }
  {
    // 值班台 / 现场 / 报表不带 report_ref 的单任务跳转：
    // 1) 未传其他窄化条件时自动在读台账前绑定 scope.task_ref，Range 显示“仅看来源任务”，点清除恢复整份计划；
    // 2) 不带 report_ref 也完成首屏横纵滚动定位；
    // 3) 非法 task_ref、找不到目标任务或 operation_ref 不一致都给出明确错误。
    const savedLoad = actualStubs['ActualGanttAPI.js'].load;
    const singleReads = [];
    const targetMachine = '1'.repeat(48), earlyMachine = '2'.repeat(48);
    const makeTask = (ref, opRef, batch, machine, start, end) => ({
      task: { task_ref: ref, operation_ref: opRef, batch_id: batch, sequence: 10, process_label: '加工', piece_id: null,
        start, end, machine_ref: machine, operator_ref: plannedOperator, quantity: 10, batch_quantity: 10 },
      deviation: { complete: false, finish_late: false, unclosed: false },
      execution: { execution_state: 'unreported', known_completed_quantity: 0, remaining_quantity: 10, confirmed_finish: null, data_gaps: [], reports: [] },
    });
    const fillerItems = Array.from({ length: 12 }, (_, idx) => makeTask(
      (0x100 + idx).toString(16).padStart(48, '0'), (0x200 + idx).toString(16).padStart(48, '0'),
      'B-FILL-' + idx, (0x300 + idx).toString(16).padStart(48, '0'), '2026-10-12T08:00:00', '2026-10-12T09:00:00'));
    const lateTargetRef = 'd'.repeat(48), lateTargetOp = 'f'.repeat(48);
    const lateItem = makeTask(lateTargetRef, lateTargetOp, 'B-TARGET', targetMachine, '2026-10-18T10:00:00', '2026-10-18T14:00:00');
    const resources = fillerItems.map((it, idx) => ({ ref: it.task.machine_ref, kind: 'machine', label: 'A-M' + String(idx).padStart(2, '0') }))
      .concat([{ ref: earlyMachine, kind: 'machine', label: 'A-M99' }, { ref: targetMachine, kind: 'machine', label: 'Z-TARGET' }, { ref: plannedOperator, kind: 'operator', label: '计划人员' }]);
    const responseFor = (input, items) => ({
      meta: { as_of: '2026-10-12T12:00:00', snapshot_ref: 'single-snap-' + singleReads.length },
      data: {
        scope: input, plan: { plan_ref: actualPlan, display_name: '正式计划', kind: 'official', is_current_official: true, version: 1 },
        resources, items, task_count: items.length,
        axis_span: { start: '2026-10-12T08:00:00', end: '2026-10-20T18:00:00' },
        execution_summary: { complete: 0, reported: 0, pending: items.length, average_finish_deviation_minutes: null }, gantt_graph: {},
      },
    });
    actualStubs['ActualGanttAPI.js'].load = async input => {
      singleReads.push(JSON.parse(JSON.stringify(input)));
      const items = input.plan_finish_date_from === '2026-10-25'
        ? []
        : input.task_ref === lateTargetRef ? [lateItem] : [...fillerItems, lateItem];
      return responseFor(input, items);
    };
    const dashHooks = hooks(), dashRangeHooks = hooks();
    let dashTree, dashRangeTree;
    const renderDash = async (props, boardNode = null) => {
      for (let index = 0; index < 5; index++) {
        actualContext.React = dashHooks.React;
        dashTree = dashHooks.render(() => ActualWorkspace.ActualGanttSession(props));
        const board = find(dashTree, 'div', p => p.className === 'fg-board');
        if (board && boardNode) board.ref.current = boardNode;
        dashHooks.flush(); await turns();
      }
      const rangeProps = find(dashTree, ActualControls.Range);
      if (rangeProps) {
        actualContext.React = dashRangeHooks.React;
        dashRangeTree = dashRangeHooks.render(() => ActualControls.Range(rangeProps)); dashRangeHooks.flush();
      }
    };
    const dashProps = { initialContext: { plan_ref: actualPlan, task_ref: lateTargetRef, operation_ref: lateTargetOp }, onNavigate() {} };
    await renderDash(dashProps);
    assert.deepEqual(singleReads, [{ plan_ref: actualPlan, task_ref: lateTargetRef }],
      'Dashboard task_ref navigation binds scope.task_ref before reading the ledger');
    assert(find(dashRangeTree, 'span', p => p.className === 'fg-muted' && Array.isArray(p.children) && p.children.includes('仅看来源任务')),
      'Range displays single-task source hint when scope.task_ref is active');
    // 单任务跳转成功后，用户主动应用排除该任务的完工日期筛选，正常展示 0 道工序空筛选态，不再误报找不到来源任务。
    find(dashRangeTree, 'input', p => p['aria-label'] === '计划完工开始日').onChange({ target: { value: '2026-10-25' } });
    find(dashRangeTree, 'input', p => p['aria-label'] === '计划完工结束日').onChange({ target: { value: '2026-10-26' } });
    await renderDash(dashProps);
    find(dashRangeTree, 'form').onSubmit({ preventDefault() {} });
    await renderDash(dashProps);
    assert.deepEqual(singleReads.at(-1), {
      plan_ref: actualPlan, task_ref: lateTargetRef, plan_finish_date_from: '2026-10-25', plan_finish_date_to: '2026-10-26',
    });
    assert.equal(find(dashTree, 'error').error, null, 'Empty result after user date filter on a single-task jump must not raise initial-jump error');
    assert.equal(find(dashTree, 'actual-rows').model.items.length, 0);
    find(dashRangeTree, 'button', p => p['aria-label'] === '清除来源范围').onClick();
    await renderDash(dashProps);
    assert.deepEqual(singleReads.at(-1), { plan_ref: actualPlan }, 'Clearing source scope drops task_ref to load the full plan');
    dashHooks.unmount(); dashRangeHooks.unmount();

    // 不带 report_ref 的 task_ref 跳转（在多行多日宽轴上）首屏自动横纵滚动定位到目标工序。
    const savedResizeObserver = actualContext.ResizeObserver;
    actualContext.ResizeObserver = class { observe() {} disconnect() {} };
    const scrollHooks = hooks();
    const scrollBoard = { scrollLeft: 0, scrollTop: 0, clientWidth: 1000, clientHeight: 240 };
    actualStubs['ActualGanttAPI.js'].load = async input => responseFor(input, [...fillerItems, lateItem]);
    const scrollProps = { initialContext: { plan_ref: actualPlan, task_ref: lateTargetRef, scope: { plan_ref: actualPlan, batch_ids: [] } }, onNavigate() {} };
    for (let index = 0; index < 6; index++) {
      actualContext.React = scrollHooks.React;
      const tree = scrollHooks.render(() => ActualWorkspace.ActualGanttSession(scrollProps));
      const board = find(tree, 'div', p => p.className === 'fg-board');
      if (board) board.ref.current = scrollBoard;
      scrollHooks.flush(); await turns();
    }
    assert(scrollBoard.scrollTop > 0, 'Initial task_ref navigation without report_ref scrolls vertically to the target row: ' + scrollBoard.scrollTop);
    assert(scrollBoard.scrollLeft > 0, 'Initial task_ref navigation without report_ref scrolls horizontally to the target start: ' + scrollBoard.scrollLeft);
    scrollHooks.unmount();
    actualContext.ResizeObserver = savedResizeObserver;

    // 非法 task_ref 入口直接报错，不发起后端读取。
    singleReads.length = 0;
    const badRefHooks = hooks();
    actualContext.React = badRefHooks.React;
    let badTree = badRefHooks.render(() => ActualWorkspace.ActualGanttSession({ initialContext: { plan_ref: actualPlan, task_ref: 'bad-task' }, onNavigate() {} }));
    badRefHooks.flush(); await turns();
    badTree = badRefHooks.render(() => ActualWorkspace.ActualGanttSession({ initialContext: { plan_ref: actualPlan, task_ref: 'bad-task' }, onNavigate() {} }));
    assert.equal(singleReads.length, 0);
    assert.equal(find(badTree, 'error').error.message, '来源任务编号无效，请从来源页面重新打开。');
    badRefHooks.unmount();

    // 按 scope.task_ref 读取但返回为空或 operation_ref 不一致时给出明确错误。
    for (const [items, expectedMessage] of [
      [[], '当前范围里找不到来源任务'],
      [[makeTask(lateTargetRef, '9'.repeat(48), 'B-TARGET', targetMachine, '2026-10-18T10:00:00', '2026-10-18T14:00:00')], '来源工序与所选计划任务不一致'],
    ]) {
      actualStubs['ActualGanttAPI.js'].load = async input => responseFor(input, items);
      const errHooks = hooks();
      let errTree;
      for (let index = 0; index < 4; index++) {
        actualContext.React = errHooks.React;
        errTree = errHooks.render(() => ActualWorkspace.ActualGanttSession({ initialContext: { plan_ref: actualPlan, task_ref: lateTargetRef, operation_ref: lateTargetOp }, onNavigate() {} }));
        errHooks.flush(); await turns();
      }
      assert(find(errTree, 'error').error && find(errTree, 'error').error.message.includes(expectedMessage), expectedMessage);
      errHooks.unmount();
    }
    actualStubs['ActualGanttAPI.js'].load = savedLoad;
  }

  {
  // The real 计划甘特 button feeds the real formal-plan boundary (APSPlanNavigation → PlanCenterWorkspace → PlanWorkspace):
  // with a selected task and range_start/range_end, openPlan lists the plan-basis range as uncarried and confirms opening the full plan
  // so cross-day execution seeds are never clipped out; without a selection it carries the exact half-open microsecond range directly.
  const micro = { range_start: '2026-10-12T08:00:00.123456', range_end: '2026-10-12T16:00:00.654321' };
  const upstreamReturn = { view: 'dashboard', context: { scope: { category: 'delivery', status: 'all', query: '', sort: 'subject', direction: 'asc', size: 20 }, tab: 'items', item_ref: 'd'.repeat(48), history_page: 1 } };
  const toPlanHooks = hooks(), toPlanEvents = [];
  const toPlanProps = { initialContext: { plan_ref: actualPlan, task_ref: selectedRef, scope: { ...micro, batch_ids: [] }, return_to: upstreamReturn }, onNavigate: (target, context) => toPlanEvents.push({ target, context }) };
  let toPlanTree;
  const renderToPlan = async () => {
    for (let index = 0; index < 4; index++) {
      actualContext.React = toPlanHooks.React;
      toPlanTree = toPlanHooks.render(() => ActualWorkspace.ActualGanttSession(toPlanProps)); toPlanHooks.flush(); await turns();
    }
  };
  const actualButton = label => find(toPlanTree, 'button', props => props.children.includes(label));
  const planNotice = () => { const notice = find(toPlanTree, 'p', props => props.className === 'fg-note' && props.role === 'status'); return notice && notice.children.join(''); };
  await renderToPlan();
  assert(find(toPlanTree, 'small', props => props.className === 'fg-muted' && props.children.join('').includes('计划条按原计划安排对照报工，工序路线与关键链对应当前所选正式版本的保存排程时刻')),
    'ActualGanttWorkspace heading clarifies baseline vs selected-plan route/critical-chain time basis');
  actualButton('计划甘特').onClick(); await renderToPlan();
  assert(planNotice() && planNotice().includes('当前计划时段 ' + micro.range_start + ' 至 ' + micro.range_end) && planNotice().includes('完整计划') && planNotice().includes('定位所选工序'),
    'Selected task with range_start asks confirmation to open the full plan without clipping cross-day seeds: ' + planNotice());
  assert.equal(toPlanEvents.length, 0);
  actualButton('确认打开计划甘特').onClick();
  assert.equal(toPlanEvents.length, 1); const toPlan = toPlanEvents[0];
  assert.equal(toPlan.target, 'gantt');
  assert.deepEqual(Object.keys(toPlan.context), ['plan_ref', 'selected_task_ref', 'return_to']);
  assert.deepEqual([toPlan.context.plan_ref, toPlan.context.selected_task_ref], [actualPlan, selectedRef]);
  assert.equal(toPlan.context.return_to.view, 'fieldgantt');

  const formalReads = [], formalSnapshots = [], formalLinks = []; let formalCatalog = null;
  const formalStubs = { 'RunJobAPI.js': {}, 'RunJobControls.jsx': { Button: 'button' },
    'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues' }, 'PlanCatalogUI.jsx': { Catalog: 'catalog', useCatalog: options => { formalCatalog = options; return {}; } },
    'PlanDetailsUI.jsx': { TaskDetail: 'task-detail', ProjectionTables: 'projection-tables', Conflicts: 'conflicts', Facts: 'facts' },
    'PlanGantt.jsx': { default: 'plan-gantt', PlanGantt: 'plan-gantt', PlanGanttSource: 'plan-source' }, 'PlanExportUI.jsx': 'plan-export',
    'WorkbenchReferences.jsx': { default: 'reference', WorkbenchReference: 'reference' },
    'WorkbenchTerms.js': { current_official: '当前正式计划', plan_version: String }, 'FieldContract.js': { quantityReasons: {} },
    'WorkbenchPageContext.jsx': { useSnapshot: (value, ready) => { if (ready) formalSnapshots.push(value); } }, 'WorkbenchCaption.jsx': { useCaption() {} }, 'WorkbenchControls.jsx': { EmptyState: 'empty' } };
  const formalContext = vm.createContext({ window: {}, __wbStubs: formalStubs, React: null, AbortController, DOMException });
  loadTransport(formalContext);
  for (const name of ['resource-contract.js', 'shared/session/query.js', 'shared/session/result-slice.js', 'WorkbenchFormat.js', 'WorkbenchDatePickerModel.js', 'PointContract.js', 'GanttGraph.js',
    'PlanContract.js', 'PlanGanttModel.js', 'PlanNavigation.js', 'RunHistoryAPI.js', 'DecisionHistoryAPI.js', 'SchedulingWorkspace.jsx']) load(formalContext, name);
  const FormalScheduling = mod(formalContext, 'SchedulingWorkspace.jsx'), FormalPlanContract = mod(formalContext, 'PlanContract.js');
  const FormalPlanWorkspace = load(formalContext, 'PlanWorkspace.jsx');
  const formalRef = number => number.toString(16).padStart(48, '0');
  const formalTask = (taskRef, operationRef, batchId) => ({ task_ref: taskRef, operation_ref: operationRef, batch_id: batchId, piece_id: null, sequence: 1,
    process_label: '加工', machine_ref: null, operator_ref: null, start: '2026-10-12T09:00:00', end: '2026-10-12T10:00:00', occupied_segments: [] });
  const deliveryRow = (batchRef, batchId, extra = {}) => ({ batch_ref: batchRef, batch_id: batchId, part_no: 'P-01', part_label: '轴', due_date: null, completion_state: 'complete',
    risk: 'on_time', unscheduled_operation_count: 0, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, issues: [], ...extra });
  let formalPlan = null;
  const planFor = (tasks, items) => ({ plan: { plan_ref: actualPlan, display_name: '正式计划', kind: 'official', version: 1, is_current_official: true },
    plan_span: { start: '2026-10-12T00:00:00', end: '2026-10-13T00:00:00', end_inclusive: true }, task_count: tasks.length, tasks_complete: true, tasks,
    resources: [], provenance: {}, gantt_graph: unavailableGraph(), projections: { calendar: { resources: [] }, occupancy: { resources: [] },
      baseline: { state: 'unavailable' }, delivery_risks: { state: 'available', issues: [], items } } });
  // Workspace-ownership check: the response validation runs in plan_transport_probe, fed real backend DTOs by plan_transport_support.run_probe; the read scope goes through the real workspaceScope.
  stub(formalContext, { 'PlanAPI.js': { async workspace(planRef, scope) {
    formalReads.push(JSON.parse(JSON.stringify(FormalPlanContract.workspaceScope(planRef, scope))));
    return { warnings: [], meta: { snapshot_ref: 'formal-' + formalReads.length, as_of: '2026-10-12T12:00:00' }, data: { ...formalPlan,
      scope: { source: 'production', kind: 'plan_workspace', plan_ref: planRef, range_start: scope.range_start || null, range_end: scope.range_end || null },
      time_scope: scope.range_start ? { range_start: scope.range_start, range_end: scope.range_end } : { range_start: '2026-10-12T00:00:00', range_end: '2026-10-13T00:00:00' } } };
  } } });
  const openFormal = async initialContext => {
    const formalHooks = hooks(), formalPage = planPage(formalContext, FormalPlanWorkspace); let center, work, session = null;
    WorkbenchNavigation.admit(ruleBoot, 'gantt', initialContext);
    for (let index = 0; index < 4; index++) {
      formalContext.React = formalHooks.React;
      center = FormalScheduling.PlanCenterWorkspace({ view: 'gantt', variant: WorkbenchNavigation.variant(ruleBoot, 'gantt', initialContext), initialContext, onNavigate: (target, context) => formalLinks.push({ target, context }) });
      work = find(center, FormalPlanWorkspace.PlanWorkspace);
      if (work) { session = formalPage.render(work); formalPage.flush(); }
      await turns();
    }
    if (work) formalPage.unmount();
    return { center, work, session };
  };
  const formalButton = (work, label) => find(work.navigation, 'button', props => props.children.includes(label));
  // history.state keeps a structured clone, so the destination receives a copy of what the actual gantt sent.
  const restored = JSON.parse(JSON.stringify(toPlan.context));
  formalPlan = planFor([formalTask(formalRef(0x21), formalRef(0x31), 'B0'), formalTask(selectedRef, navigationTask.operation_ref, 'B1')], [deliveryRow(formalRef(0xb0), 'B0'), deliveryRow(formalRef(0xb1), 'B1')]);
  const opened = await openFormal(restored);
  assert.strictEqual(opened.work.initialContext, restored, 'The boundary hands the accepted context itself to the plan page');
  assert.deepEqual(formalReads, [{}], 'Locating a selected task opens the full plan so cross-day seeds are always found');
  const openedGantt = find(opened.session, 'plan-gantt');
  assert.equal(openedGantt.selected.task.task_ref, selectedRef); assert.equal(openedGantt.selected.locate, true); assert.equal(openedGantt.query, '');
  formalButton(opened.work, '返回').onClick();
  assert.equal(formalLinks.at(-1).target, 'fieldgantt');
  assert.strictEqual(formalLinks.at(-1).context, restored.return_to.context, '返回 hands back the received return context without rebuilding it');
  assert.equal(JSON.stringify(formalLinks.at(-1).context), JSON.stringify(toPlan.context.return_to.context), 'Key order stays the actual gantt session key');
  const backToActualHooks = hooks(), backToOriginEvents = [];
  let backToActualTree;
  for (let index = 0; index < 4; index++) {
    actualContext.React = backToActualHooks.React;
    backToActualTree = backToActualHooks.render(() => ActualWorkspace.ActualGanttSession({ initialContext: formalLinks.at(-1).context, onNavigate: (target, context) => backToOriginEvents.push({ target, context }) }));
    backToActualHooks.flush(); await turns();
  }
  find(backToActualTree, 'button', props => props.children.includes('返回')).onClick();
  backToActualHooks.unmount();
  assert.deepEqual(backToOriginEvents, [{ target: 'dashboard', context: upstreamReturn.context }], 'Returning from formal plan to actual gantt preserves the upstream return_to back to dashboard');
  const planSnapshot = formalSnapshots.at(-1);
  assert.deepEqual(Object.keys(planSnapshot).sort(), ['gantt_mode', 'plan_ref', 'projection_page', 'projection_tab', 'query', 'return_to', 'selected_task_ref', 'selected_task_side']);
  assert.equal(planSnapshot.gantt_mode, 'machine', 'The gantt snapshot records the grouping axis it shows');
  assert.equal(planSnapshot.selected_task_side, 'current'); assert.strictEqual(planSnapshot.return_to, restored.return_to);
  const reopened = await openFormal(planSnapshot);
  assert.strictEqual(reopened.work.initialContext, planSnapshot, 'A remembered plan snapshot passes the same boundary on tab switch or Back');
  assert.equal(find(reopened.session, 'plan-gantt').selected.task.task_ref, selectedRef); assert.deepEqual(formalReads.at(-1), {});

  // Conditions the formal plan cannot express (or range_start when locating a task) are listed first; only explicit confirmation opens the plan.
  for (const [limit, text] of [[{ batch_ids: ['B1'] }, '指定的 1 个批次'], [{ resource_type: 'machine', resource_ref: actualResource, batch_ids: [] }, '指定设备'],
    [{ plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13', batch_ids: [] }, '计划完工日期 2026-10-12 至 2026-10-13']]) {
    find(toPlanTree, ActualControls.Range).onApply({ plan_ref: actualPlan, ...micro, ...limit }); await renderToPlan();
    const before = toPlanEvents.length;
    actualButton('计划甘特').onClick(); await renderToPlan();
    assert.equal(toPlanEvents.length, before, text + ' is not silently widened');
    assert(planNotice().includes(text) && planNotice().includes('当前计划时段 ' + micro.range_start + ' 至 ' + micro.range_end), planNotice());
    actualButton('确认打开计划甘特').onClick();
    assert.equal(toPlanEvents.length, before + 1);
    assert.deepEqual(Object.keys(toPlanEvents.at(-1).context), ['plan_ref', 'selected_task_ref', 'return_to'], text);
  }
  actualButton('计划甘特').onClick(); await renderToPlan(); assert(planNotice());
  find(toPlanTree, ActualControls.Toolbar).patch({ query: '换个搜索词' }); await renderToPlan();
  assert.equal(planNotice(), null, 'Changing the search clears the plan-gantt notice computed for the old search');
  actualButton('计划甘特').onClick(); await renderToPlan(); assert(planNotice());
  find(toPlanTree, ActualControls.Range).onApply({ plan_ref: actualPlan, ...micro, batch_ids: [] }); await renderToPlan();
  assert.equal(planNotice(), null, 'Applying a new range clears the plan-gantt notice');
  // Locating wins over a matching search (the plan page clears its search whenever it locates); a search excluding the selected task or no selection carries the search and microsecond range directly.
  find(toPlanTree, ActualControls.Toolbar).patch({ query: '加工' }); await renderToPlan();
  actualButton('计划甘特').onClick(); await renderToPlan(); actualButton('确认打开计划甘特').onClick();
  assert.equal(Object.prototype.hasOwnProperty.call(toPlanEvents.at(-1).context, 'query'), false, 'A selected task matching the search is located without the search');
  assert.equal(toPlanEvents.at(-1).context.selected_task_ref, selectedRef);
  find(toPlanTree, ActualControls.Toolbar).patch({ query: '其他设备专名' }); await renderToPlan(); actualButton('计划甘特').onClick();
  assert.equal(planNotice(), null, 'A search excluding the selected task opens by range and search directly without carrying the old selection');
  assert.deepEqual(Object.keys(toPlanEvents.at(-1).context), ['plan_ref', 'range_start', 'range_end', 'query', 'return_to']);
  assert.equal(toPlanEvents.at(-1).context.query, '其他设备专名');
  find(toPlanTree, ActualControls.Toolbar).patch({ selected: null }); await renderToPlan(); actualButton('计划甘特').onClick();
  assert.equal(planNotice(), null, 'Without a selection and with empty batch_ids, opening by range navigates directly without a notice');
  assert.deepEqual(Object.keys(toPlanEvents.at(-1).context), ['plan_ref', 'range_start', 'range_end', 'query', 'return_to']);
  assert.equal(toPlanEvents.at(-1).context.query, '其他设备专名');
  await openFormal(JSON.parse(JSON.stringify(toPlanEvents.at(-1).context)));
  assert.deepEqual(formalReads.at(-1), micro, 'Without a selected task the plan reads the exact actual gantt microsecond range');
  toPlanHooks.unmount();

  // A dashboard batch focus resolves its exact batch_ref through delivery_risks: B-1 never selects B-10 and the search stays empty.
  const batchOne = formalRef(0xb1), deferredBatch = formalRef(0xb2);
  formalPlan = planFor([formalTask(formalRef(0x10), formalRef(0x40), 'B-10'), formalTask(formalRef(0x11), formalRef(0x41), 'B-1')],
    [deliveryRow(formalRef(0xb10), 'B-10'), deliveryRow(batchOne, 'B-1'), deliveryRow(deferredBatch, 'B-2', { completion_state: 'deferred', deferred_operation_count: 1 })]);
  const batchGantt = find((await openFormal({ plan_ref: actualPlan, selected_batch_ref: batchOne })).session, 'plan-gantt');
  assert.equal(batchGantt.selected.task.batch_id, 'B-1'); assert.equal(batchGantt.selected.locate, true); assert.equal(batchGantt.query, '');
  const deferred = await openFormal({ plan_ref: actualPlan, selected_batch_ref: deferredBatch });
  assert.equal(find(deferred.session, 'plan-gantt').selected, null, 'A batch without scheduled tasks selects nothing else');
  assert.equal(find(deferred.session, 'error', props => props.error).error.message, '该批次在这份计划里没有已排工序，没有改选其他工序。');
  assert(!('selected_task_ref' in formalSnapshots.at(-1)) && !('selected_batch_ref' in formalSnapshots.at(-1)));

  // DashboardWorkspace.openTarget(n, current) opens a source no longer evaluated with only { return_to } because the server returns context: {}.
  const overviewReturn = { view: 'dashboard', context: { scope: { category: 'delivery', status: 'all', query: '', sort: 'subject', direction: 'asc', size: 20 }, tab: 'items', item_ref: formalRef(0xd1), history_page: 1 } };
  const readsBeforeOverview = formalReads.length, overview = await openFormal({ return_to: overviewReturn });
  assert.equal(formalCatalog.autoSelect, false, 'The overview entry does not auto-select the current official plan');
  assert.equal(formalReads.length, readsBeforeOverview);
  formalButton(overview.work, '返回').onClick(); assert.equal(formalLinks.at(-1).target, 'dashboard'); assert.strictEqual(formalLinks.at(-1).context, overviewReturn.context);

  // The pre-fix actual gantt shape (task_ref + nested scope) may still sit in browser history: the navigation admission refuses it loudly, not half-read.
  const readsBeforeLegacy = formalReads.length;
  await assert.rejects(openFormal({ plan_ref: actualPlan, task_ref: selectedRef, operation_ref: navigationTask.operation_ref, scope: { ...micro, batch_ids: [], query: '' }, return_to: toPlan.context.return_to }), invalidRestore);
  assert.equal(formalReads.length, readsBeforeLegacy);
  // Admitted keys with an invalid value still stop at the formal plan's value check, inside the plan page.
  const badValue = await openFormal({ plan_ref: actualPlan, selected_task_ref: 'invalid' });
  assert.equal(badValue.work, null); assert.equal(formalReads.length, readsBeforeLegacy);
  // 定位错误经 WorkbenchError 显示：它是 kit 错误，界面显示的就是这句中文原文。
  const { WorkbenchError: FormalErrorBox } = mod(formalContext, 'WorkbenchReferences.jsx'), formalError = find(badValue.center, FormalErrorBox);
  assert(mod(formalContext, 'shared/contract/kit.js').isFailure(formalError.error));
  assert.deepEqual(FormalErrorBox(formalError).props.children.flat(Infinity).filter(node => node && node.type === 'div').map(node => node.props.children.join('')),
    ['打开计划的定位信息无效，没有改选其他计划或工序。请从来源页面重新打开。']);
  }

  // Hovering on ActualGanttWorkspace with 1,000 reports and details open reuses report options with 0 report_no reads.
  let hoverHooks = hooks(), hoverReportNoReads = 0;
  const hoverReports = Array.from({ length: 1000 }, (_, index) => {
    const ref = (index + 1).toString(16).padStart(48, '0'), no = 'RG-HOVER-' + String(index + 1).padStart(4, '0');
    return {
      report_ref: ref,
      get report_no() { hoverReportNoReads++; return no; },
      actual_start: '2026-10-12T08:00:00',
      actual_end: '2026-10-12T08:05:00',
      completed_quantity: 1,
      effective_processing_hours: 0.1,
      effective_processing_hours_exact: ActualHours.parseHours('0.1'),
      actual_machine_ref: actualResource,
      actual_operator_ref: plannedOperator,
      recorded_at: '2026-10-12T08:05:00',
      remark: ''
    };
  });
  const hoverItem = {
    task: navigationTask,
    deviation: { complete: false, finish_late: false, unclosed: false },
    execution: {
      execution_state: 'partial',
      known_completed_quantity: 100,
      remaining_quantity: 0,
      confirmed_finish: null,
      data_gaps: [{ report_ref: hoverReports[0].report_ref, message: '待核对数量' }],
      reports: hoverReports
    }
  };
  actualStubs['ActualGanttAPI.js'].load = async input => ({
    meta: { as_of: '2026-10-12T12:00:00', snapshot_ref: 'hover-1000-snapshot' },
    data: {
      scope: input,
      plan: { plan_ref: actualPlan, display_name: '正式计划', kind: 'official', is_current_official: true, version: 1 },
      resources: [{ ref: actualResource, label: '当前设备' }, { ref: plannedOperator, label: '计划人员' }],
      items: [hoverItem],
      task_count: 1,
      axis_span: { start: navigationTask.start, end: '2026-10-12T16:00:00' },
      execution_summary: { complete: 0, reported: 1, pending: 0, average_finish_deviation_minutes: null },
      gantt_graph: { state: 'unavailable', reason: '无', scope: 'full_plan', nodes: [], critical_task_refs: [], critical_edges: [] }
    }
  });
  Object.assign(actualWindow, { innerWidth: 1280, innerHeight: 800 });
  stub(actualContext, { 'GanttRouteList.jsx': 'gantt-route-list' });
  ActualWorkspace = load(actualContext, 'ActualGanttWorkspace.jsx');
  const hoverProps = {
    initialContext: { plan_ref: actualPlan, task_ref: selectedRef, scope: { plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13' } },
    onNavigate() {}
  };
  const renderHoverActual = async () => {
    let tree;
    for (let index = 0; index < 4; index++) {
      actualContext.React = hoverHooks.React;
      tree = hoverHooks.render(() => ActualWorkspace.ActualGanttSession(hoverProps));
      hoverHooks.flush();
      await turns();
    }
    return tree;
  };
  let hoverTree = await renderHoverActual();
  find(hoverTree, ActualControls.Toolbar).patch({ details: true });
  hoverTree = await renderHoverActual();
  const reportSelectBefore = find(hoverTree, 'select', props => props['aria-label'] === '选择报工详情');
  assert.equal(reportSelectBefore.children[1].length, 1000);
  const readsBeforeHover = hoverReportNoReads;
  const rowsProps = find(hoverTree, 'actual-rows');
  rowsProps.onHover({ item: hoverItem, report: hoverReports[0], title: '报工提示', x: 200, y: 120 });
  actualContext.React = hoverHooks.React;
  hoverTree = hoverHooks.render(() => ActualWorkspace.ActualGanttSession(hoverProps));
  hoverHooks.flush();
  assert(find(hoverTree, 'div', props => props.role === 'tooltip'));
  rowsProps.onHover({ item: hoverItem, report: null, title: '原计划提示', x: 240, y: 120 });
  hoverTree = hoverHooks.render(() => ActualWorkspace.ActualGanttSession(hoverProps));
  hoverHooks.flush();
  rowsProps.onHover(null);
  hoverTree = hoverHooks.render(() => ActualWorkspace.ActualGanttSession(hoverProps));
  hoverHooks.flush();
  assert.equal(hoverReportNoReads - readsBeforeHover, 0, 'Hovering with 1,000 reports and details open performs 0 extra report_no reads');
  assert.strictEqual(find(hoverTree, 'select', props => props['aria-label'] === '选择报工详情').children[1], reportSelectBefore.children[1]);
  hoverHooks.unmount();
  }

  // R19's actual parent retains overview facts while print/fit unmount the child.
  // The plan Gantt and its Overview child are two instances on one host; a pass that no longer renders Overview unmounts it.
  const overviewPage = hooks(), overviewThemes = [], overviewResizes = [], fills = [], pointXs = [], planWidths = [], overviewSteps = [];
  let cssWidth = 200.2, cssHeight = 16, binBuilds = 0, overviewTimeReads = 0, printChange, primary = 'light', printing = false;
  const overviewCtx = { clearRect() {}, setTransform() {}, fillRect(...args) { fills.push({ args, color: this.fillStyle }); }, strokeRect() {} };
  const canvas = { get clientWidth() { return Math.round(cssWidth); }, get clientHeight() { return Math.round(cssHeight); }, getBoundingClientRect: () => ({ width: cssWidth, height: cssHeight }), getContext: () => overviewCtx };
  const overviewWindow = { addEventListener() {}, removeEventListener() {}, devicePixelRatio: 1,
    matchMedia: () => ({ matches: false, addEventListener(_, fn) { printChange = fn; }, removeEventListener() {} }) };
  const overviewPalette = () => ({ primary: { edge: primary }, plan: {}, gold: 'gold' });
  // 工厂本地时刻解析归 PointGanttModel.instant：桩只数计划读取时刻以外的解析次数。
  const overviewInstant = value => Date.parse(value + 'Z');
  const overviewStubs = { 'FieldContract.js': { quantityReasons: {} }, 'PointContract.js': { isPoint: task => task.event_kind === 'point' },
    'PointGanttModel.js': { paint: (_, x) => pointXs.push(x), instant: value => { if (value !== planAsOf) overviewTimeReads++; return overviewInstant(value); } } };
  const overviewContext = vm.createContext({ window: overviewWindow, __wbStubs: overviewStubs, React: overviewPage.React, document: { documentElement: {} },
    Float64Array: class extends Float64Array { constructor(length) { binBuilds++; super(length); } },
    MutationObserver: class { constructor(fn) { this.draw = fn; overviewThemes.push(this); } observe() {} disconnect() {} },
    ResizeObserver: class { constructor(fn) { this.draw = fn; overviewResizes.push(this); } observe() {} disconnect() {} },
    requestAnimationFrame(fn) { fn(); return 1; }, cancelAnimationFrame() {} });
  const OverviewPlanModel = load(overviewContext, 'PlanGanttModel.js');
  const planAsOf = '2026-10-10T00:00:00';
  const OverviewPresentation = load(overviewContext, 'GanttPresentation.js'); OverviewPresentation.palette = overviewPalette;
  const OverviewCanvas = load(overviewContext, 'PlanGanttCanvas.jsx');
  const overviewTasks = [{ start: '2026-10-12T08:00:00', end: '2026-10-12T09:00:00' },
    { start: '2026-10-12T08:30:00', end: '2026-10-12T09:30:00' },
    { start: '2026-10-12T10:00:00', end: '2026-10-12T10:00:00', event_kind: 'point' }];
  const planStart = overviewInstant(overviewTasks[0].start), planEnd = overviewInstant(overviewTasks[2].end);
  const planBoard = { scrollLeft: 0, scrollTop: 0, clientWidth: 1000, clientHeight: 440 };
  Object.assign(OverviewPlanModel, { prepareTasks: () => ({ items: overviewTasks.map(task => ({ task, point: overviewStubs['PointContract.js'].isPoint(task), start: overviewInstant(task.start), end: overviewInstant(task.end) })) }), groupPrepared: value => value, selectPrepared: value => value, layoutPrepared(_, width) { planWidths.push(width); return { start: planStart, end: planEnd, rows: [], tasks: [],
    groupCount: 0, height: 0, barLocations: new Map(), conflicts: new Set(), labels: {}, taskOrder: new Map() }; }, visibleRows: rows => rows });
  stub(overviewContext, { 'ResourceControls.jsx': { Button: 'button', Icon: 'icon', TimelineZoom: 'plan-zoom', timelineZoomKey: () => null },
    'WorkbenchFormat.js': { compactDateTime: String }, 'WorkbenchControls.jsx': { usePrintLayout: () => printing, EmptyState: 'empty' },
    'GanttPresentationUI.jsx': { useExpanded: () => ({ expanded: false }), Axis: 'axis' }, 'GanttGraphLayer.jsx': { Controls: 'graph-controls', Lines: 'graph-lines' },
    'GanttGraph.js': { create: () => ({}), selection: () => ({ related: new Set(), critical: new Set() }), locations: () => new Map(), locationIndex: () => ({}), paths: () => ({}) } });
  OverviewPresentation.axis = () => ({ ticks: [] });
  const OverviewPlanGantt = load(overviewContext, 'PlanGantt.jsx');
  const OverviewGraph = mod(overviewContext, 'GanttGraph.js');
  let overviewParentData = { tasks: overviewTasks, task_count: overviewTasks.length, gantt_graph: {}, projections: { baseline: { state: 'unavailable' }, delivery_risks: { items: [] }, occupancy: { state: 'available', resources: [], issues: [] } } };
  let overviewProps, overviewMounts = 0;
  const idleSlice = { value: null, loading: false, error: null, request() {} };
  const overviewMounted = () => overviewPage.instance('overview') !== undefined;
  const planRender = () => overviewPage.pass(() => {
    const tree = overviewPage.render(() => {
      const prepared = overviewPage.React.useMemo(() => OverviewPlanModel.prepareTasks(overviewParentData), [overviewParentData]);
      const graph = overviewPage.React.useMemo(() => OverviewGraph.create(overviewParentData.gantt_graph), [overviewParentData]);
      return OverviewPlanGantt({ data: overviewParentData, prepared, graph, asOf: planAsOf, selected: null, onSelect() {}, query: '', onQuery() {}, mode: 'machine', onModeChange() {}, baselineSlice: idleSlice, graphSlice: idleSlice });
    }, 'plan');
    find(tree, 'div', props => props.className === 'plan-board').ref.current = planBoard; overviewPage.flush();
    overviewProps = find(tree, OverviewCanvas.Overview);
    if (overviewProps) {
      if (!overviewMounted()) overviewMounts++;
      const child = overviewPage.render(() => OverviewCanvas.Overview(overviewProps), 'overview');
      find(child, 'canvas').ref.current = canvas; overviewPage.flush();
    }
    return tree;
  });
  let overviewParentTree = planRender(); assert(!overviewProps, '首屏不挂载总览画布'); assert.equal(overviewTimeReads, 0); assert.equal(binBuilds, 0);
  find(overviewParentTree, 'plan-zoom').onZoom(2); overviewParentTree = planRender(); const parentOverviewCache = overviewProps.cache;
  assert.equal(binBuilds, 1); assert.equal(overviewTimeReads, 0); assert.equal(pointXs.at(-1), canvas.clientWidth);
  overviewSteps.push({ phase: 'first_display', date_reads: overviewTimeReads, histogram_builds: binBuilds });
  planBoard.scrollLeft += 20; find(overviewParentTree, 'div', props => props.className === 'plan-board').onScroll();
  overviewParentTree = planRender(); primary = 'dark'; overviewThemes.at(-1).draw(); printChange();
  assert.equal(overviewProps.left, planBoard.scrollLeft);
  overviewWindow.devicePixelRatio = 2; printChange(); find(overviewParentTree, 'plan-zoom').onZoom(4); overviewParentTree = planRender();
  assert.equal(binBuilds, 1); assert.equal(overviewTimeReads, 0); assert.equal(fills.at(-1).color, 'dark');
  printing = true; overviewParentTree = planRender(); assert(!overviewProps, '打印时不挂载总览画布'); assert(!overviewMounted()); assert.equal(planWidths.at(-1), 640);
  printing = false; overviewParentTree = planRender(); assert.strictEqual(overviewProps.cache, parentOverviewCache);
  assert.equal(overviewMounts, 2); assert.deepEqual({ date_reads: overviewTimeReads, histogram_builds: binBuilds }, { date_reads: 0, histogram_builds: 1 },
    'A freshly mounted Overview after print reuses the parent-owned date facts and histogram');
  overviewSteps.push({ phase: 'after_print_remount', date_reads: overviewTimeReads, histogram_builds: binBuilds });
  find(overviewParentTree, 'plan-zoom').onFit(); overviewParentTree = planRender(); assert(!overviewMounted());
  find(overviewParentTree, 'plan-zoom').onZoom(2); overviewParentTree = planRender(); assert.strictEqual(overviewProps.cache, parentOverviewCache);
  assert.equal(overviewMounts, 3); assert.equal(overviewTimeReads, 0); assert.equal(binBuilds, 1);
  overviewSteps.push({ phase: 'after_fit_remount', date_reads: overviewTimeReads, histogram_builds: binBuilds });
  cssWidth = 200.8; overviewResizes.at(-1).draw(); assert.equal(binBuilds, 2); assert.equal(overviewTimeReads, 0); assert.equal(pointXs.at(-1), canvas.clientWidth);
  cssHeight = 24; overviewResizes.at(-1).draw(); assert.equal(binBuilds, 2);
  overviewSteps.push({ phase: 'after_actual_css_resize', date_reads: overviewTimeReads, histogram_builds: binBuilds });
  printing = true; planRender(); overviewParentData = { ...overviewParentData, tasks: overviewTasks.slice() }; planRender();
  assert.equal(overviewTimeReads, 0, 'Overview consumes the data preparation even while hidden');
  overviewSteps.push({ phase: 'hidden_new_tasks', date_reads: overviewTimeReads, histogram_builds: binBuilds });
  printing = false; planRender(); assert.equal(overviewMounts, 4); assert.equal(overviewTimeReads, 0); assert.equal(binBuilds, 3);
  overviewSteps.push({ phase: 'display_new_tasks', date_reads: overviewTimeReads, histogram_builds: binBuilds });
  overviewPage.unmount();

  // Conflict membership is prepared only for the displayed page, in original task order.
  const conflictHooks = hooks(); let conflictSegmentReads = 0, conflictMemberChecks = 0;
  const conflictStubs = { 'ResourceControls.jsx': { Button: 'button', Issues: 'issues', ErrorBox: 'error' }, 'WorkbenchTerms.js': { delivery_risks: {} },
    'WorkbenchFormat.js': { dateTime: String, compactRange: (start, end) => start + ' / ' + end, rangeWithTitle: (start, end) => ({ text: start + ' / ' + end, title: start + ' 至 ' + end }) },
    'WorkbenchControls.jsx': { Pager: 'pager', EmptyState: 'empty' }, 'FieldContract.js': { quantityReasons: {} }, 'PointContract.js': { isPoint: task => task.start === task.end } };
  const conflictContext = vm.createContext({ window: {}, __wbStubs: conflictStubs, React: conflictHooks.React });
  load(conflictContext, 'PointGanttModel.js'); const ConflictPlanModel = load(conflictContext, 'PlanGanttModel.js'); const ConflictDetailsUI = load(conflictContext, 'PlanDetailsUI.jsx');
  const conflictTask = (id, start, end, machine = 'machine') => ({ task_ref: id, batch_id: id, process_label: id, sequence: 1,
    machine_ref: machine, operator_ref: null, start: '2026-10-12T' + start, end: '2026-10-12T' + end, occupied_segments: [] });
  const conflictTasks = [conflictTask('late-source-first', '08:50:00', '09:02:00'), conflictTask('ends-at-start', '08:00:00', '08:30:00.125'),
    conflictTask('starts-at-end', '09:00:00.500', '09:30:00'), conflictTask('early-source-later', '08:00:00', '09:05:00'),
    conflictTask('point-inside', '08:45:00', '08:45:00'), conflictTask('other-resource', '08:00:00', '10:00:00', 'other-machine')];
  const conflictScope = { range_start: '2026-10-12T08:00:00', range_end: '2026-10-12T10:00:00', selection: 'overlap', boundary: 'half_open', time_basis: 'factory_local' };
  const conflictSegments = Array.from({ length: 25 }, (_, index) => ({ start: '2026-10-12T08:30:00.125',
    end: '2026-10-12T09:00:' + String(index).padStart(2, '0') + '.500', concurrent_operations: 2,
    task_refs: ['late-source-first', 'early-source-later'] }));
  const conflictResource = { kind: 'machine', resource_ref: 'machine', label: 'M1', metric_version: 'decision-resource-v4', has_overlap: true, segments: [],
    task_refs: ['late-source-first', 'ends-at-start', 'starts-at-end', 'early-source-later', 'point-inside'],
    get conflict_segments() { conflictSegmentReads++; return conflictSegments; } };
  const nonConflictOverlapResource = { kind: 'machine', resource_ref: 'other-machine', label: 'M2', metric_version: 'decision-resource-v4', has_overlap: false,
    task_refs: ['other-resource'],
    segments: [{ start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', concurrent_operations: 2 }], conflict_segments: [] };
  const conflictData = { plan: { plan_ref: 'plan' }, tasks: conflictTasks, resources: [{ ref: 'machine', label: 'M1' }, { ref: 'other-machine', label: 'M2' }],
    plan_span: { start: conflictScope.range_start, end: conflictScope.range_end }, time_scope: conflictScope,
    projections: { baseline: { state: 'unavailable' }, calendar: { resources: [] }, occupancy: { state: 'available', basis: 'selected_plan_only', plan_ref: 'plan', time_scope: conflictScope, resources: [conflictResource, nonConflictOverlapResource], issues: [] } } };
  const conflictTaskFacts = ConflictPlanModel.prepareTasks(conflictData);
  const conflictOccupancyFacts = ConflictPlanModel.prepareOccupancy(conflictData, null);
  const conflictFacts = ConflictPlanModel.combinePrepared(conflictTaskFacts, ConflictPlanModel.prepareBaseline(conflictData, conflictTaskFacts), conflictOccupancyFacts);
  assert.equal(conflictSegmentReads, 1, 'Plan occupancy preparation reads calendar-bound conflict_segments once');
  const groupedConflicts = ConflictPlanModel.groupPrepared(conflictFacts, 'machine');
  assert.equal(groupedConflicts.conflicts.has('other-resource'), false, 'Outside-calendar raw span overlap does not mark Gantt tasks as resource conflicts');
  assert.equal(groupedConflicts.conflicts.has('late-source-first'), true);
  const taskIndexGet = conflictFacts.taskIndex.get.bind(conflictFacts.taskIndex);
  conflictFacts.taskIndex.get = ref => { conflictMemberChecks++; return taskIndexGet(ref); };
  const renderConflicts = () => conflictHooks.render(() => ConflictDetailsUI.Conflicts({ data: conflictData, prepared: conflictFacts }));
  let conflictTree = renderConflicts(); assert.equal(conflictMemberChecks, 20 * 2); assert.equal(conflictSegmentReads, 2);
  const conflictRows = find(conflictTree, 'tbody').children.flat(Infinity), firstConflictTasks = conflictRows[0].props.children[1].props.children.flat(Infinity);
  assert.deepEqual(Array.from(firstConflictTasks, node => node.props.key), ['late-source-first', 'early-source-later'],
    'Conflict membership directly consumes segment task_refs in source order without physical-envelope point pollution');
  renderConflicts(); assert.equal(conflictMemberChecks, 20 * 2, 'Unchanged conflict pages reuse their members');
  find(conflictTree, 'pager').onPage(2); conflictTree = renderConflicts();
  assert.equal(find(conflictTree, 'tbody').children.flat(Infinity).length, 5); assert.equal(conflictMemberChecks, 25 * 2);
  conflictHooks.unmount();

  // The dashboard picker reuses all labels and options while the timeline scrolls or zooms.
  const timelineHooks = hooks(); let timelineLabels = 0, timelineSelected = 'batch-first';
  const timelineData = { tasks: [{ task_ref: 'first', batch_ref: 'batch-first', batch_id: 'B1', sequence: 1, process_label: '加工', start: 'start-one' },
    { task_ref: 'second', batch_ref: 'batch-second', batch_id: 'B2', sequence: 2, process_label: '检查', start: 'start-two', point: true }], deliveries: [] };
  const timelineStubs = { 'ResourceControls.jsx': { TimelineZoom: 'zoom', EmptyState: 'empty' },
    'GanttPresentation.js': { axis: () => ({ ticks: [] }) }, 'GanttPresentationUI.jsx': { Axis: 'axis' },
    'PointContract.js': { isPoint: task => !!task.point }, 'WorkbenchFormat.js': { dateTime: String, compactRange: () => 'range', rangeWithTitle: () => ({ text: 'range', title: 'range' }) },
    'WorkbenchTerms.js': { is_actual_delivery: () => false },
    'DashboardTimelineModel.js': { prepare: value => value, groupPrepared: value => value,
      layoutPrepared: value => ({ tasks: value.tasks, rows: [], start: 0, end: 3600000, height: 100, barLocations: new Map(), deliveries: new Map() }),
      visibleRows: () => [], wire: String, timeLabel: value => { timelineLabels++; return value; } } };
  const timelineContext = vm.createContext({ window: {}, __wbStubs: timelineStubs, React: timelineHooks.React }); const DashboardTimeline = load(timelineContext, 'DashboardTimeline.jsx');
  const renderTimeline = () => timelineHooks.render(() => DashboardTimeline({ data: timelineData, selectedBatch: timelineSelected, onSelect: batch => { timelineSelected = batch; } }));
  let timelineTree = renderTimeline(), timelinePicker = find(timelineTree, 'select'), timelineOptions = timelinePicker.children[1];
  assert.equal(timelineLabels, 2); assert.deepEqual(timelineOptions.map(option => option.props.value), ['first', 'second']);
  const timelineBoard = find(timelineTree, 'div', props => props.className === 'dy-timeline-board');
  timelineBoard.ref.current = { scrollLeft: 100, scrollTop: 50, clientWidth: 900, clientHeight: 330 };
  timelineBoard.onScroll(); timelineTree = renderTimeline(); assert.equal(timelineLabels, 2);
  assert.strictEqual(find(timelineTree, 'select').children[1], timelineOptions);
  find(timelineTree, 'zoom').onZoom(2); timelineTree = renderTimeline(); assert.equal(timelineLabels, 2);
  assert.strictEqual(find(timelineTree, 'select').children[1], timelineOptions);
  find(timelineTree, 'select').onChange({ target: { value: 'second' } }); timelineTree = renderTimeline();
  assert.equal(timelineSelected, 'batch-second'); assert.equal(find(timelineTree, 'select').value, 'second');
  timelineSelected = 'batch-first'; timelineTree = renderTimeline(); assert.equal(find(timelineTree, 'select').value, '');
  timelineData.tasks = timelineData.tasks.map(task => ({ ...task, process_label: task.process_label + '更新' }));
  // A new source data identity restarts model preparation, as the real workspace does after refresh.
  const refreshedTimelineData = { ...timelineData };
  timelineTree = timelineHooks.render(() => DashboardTimeline({ data: refreshedTimelineData, selectedBatch: timelineSelected, onSelect() {} }));
  assert.equal(timelineLabels, 4); assert.notStrictEqual(find(timelineTree, 'select').children[1], timelineOptions);
  assert.equal(find(timelineTree, 'select').children[1][0].props.children[4], '加工更新'); timelineHooks.unmount();

  // A selected batch resolves its original timeline page; manual paging leaves that page.
  const sectionHooks = hooks(), sectionRequests = [], sectionStubs = { 'resource-contract.js': {}, 'WorkbenchTerms.js': { delivery_risks: {} },
    'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues' }, 'DashboardPanels.jsx': { Pager: 'pager' },
    'DashboardCandidatePanels.jsx': { number: String, risk: String }, 'DashboardTimeline.jsx': { default: 'timeline-data' } };
  const sectionRef = n => n.toString(16).padStart(48, '0');
  const sectionPlanRef = '1'.repeat(48), inPageBatchRef = '2'.repeat(48), laterBatchRef = '3'.repeat(48), anotherBatchRef = '4'.repeat(48), sectionMachineRef = '5'.repeat(48);
  const sectionTasks = Array.from({ length: 60 }, (_, index) => ({
    task_ref: sectionRef(200 + index),
    batch_ref: (index === 5 || index === 25) ? inPageBatchRef : index === 40 ? laterBatchRef : index === 52 ? anotherBatchRef : sectionRef(100 + index),
    source: 'internal', machine_ref: sectionMachineRef
  }));
  const timelineSnapshot = size => ('timeline_size_' + size + '_').padEnd(32, '0');
  const sectionContext = vm.createContext({ window: {}, __wbStubs: sectionStubs, React: sectionHooks.React, AbortController, DOMException });
  load(sectionContext, 'shared/session/query.js');
  const sectionAnalysisAPI = load(sectionContext, 'DashboardAnalysisAPI.js');
  stub(sectionContext, { 'DashboardAnalysisAPI.js': { read: async (plan, signal, query) => {
    sectionRequests.push({ ...query });
    const snapshot_ref = query.snapshot_ref || timelineSnapshot(query.size);
    const matched = query.locate_batch_ref
      ? sectionTasks.findIndex(task => task.batch_ref === query.locate_batch_ref && sectionAnalysisAPI.isMachineTask(task))
      : -1;
    const number = matched >= 0 ? Math.floor(matched / query.size) + 1 : query.page;
    const tasks = sectionTasks.slice((number - 1) * query.size, number * query.size);
    const response = {
      meta: { snapshot_ref },
      data: {
        plan: { plan_ref: sectionPlanRef },
        issues: [],
        ...(query.locate_batch_ref ? { located_batch: matched >= 0 } : {}),
        tasks,
        pagination: { section: query.section, number, size: query.size, total: sectionTasks.length, pages: Math.ceil(sectionTasks.length / query.size) }
      }
    };
    return response;
  } } });
  const DashboardAnalysisPanels = load(sectionContext, 'DashboardAnalysisPanels.jsx');
  let sectionBatch = null;
  const timelineFromWorkspace = batch => {
    const ws = DashboardAnalysisPanels.Workspace({ data: { plan: { plan_ref: sectionPlanRef } }, category: 'delivery', selected: batch, onSelect() {}, onCompare() {}, navigate() {}, ownedIssues: [] });
    return ws.props.children.flat(Infinity).find(el => el && el.props && el.props.section === 'timeline');
  };
  const renderSection = () => sectionHooks.render(() => {
    const el = timelineFromWorkspace(sectionBatch);
    return el.type(el.props);
  });
  const settleSection = async () => { renderSection(); sectionHooks.flush(); await turns(); const node = renderSection(); sectionHooks.flush(); return node; };
  let sectionTree = await settleSection(); assert.equal(find(sectionTree, 'pager').page.number, 1);
  assert.equal(find(sectionTree, 'timeline-data').data.tasks.length, 20);
  sectionBatch = laterBatchRef; sectionTree = await settleSection();
  assert.equal(sectionRequests.at(-1).locate_batch_ref, sectionBatch); assert.equal(find(sectionTree, 'pager').page.number, 3);
  assert.equal(find(sectionTree, 'timeline-data').data.tasks.length, 20);
  find(sectionTree, 'pager').onPage(1); sectionTree = await settleSection();
  assert.equal(sectionRequests.at(-1).locate_batch_ref, undefined); assert.equal(sectionRequests.at(-1).snapshot_ref, timelineSnapshot(20));
  assert.equal(find(sectionTree, 'pager').page.number, 1, '普通翻页移除locator，沿用原snapshot并能离开定位页');
  find(sectionTree, 'pager').onPage(2); sectionTree = await settleSection();
  const inPageSource = find(sectionTree, 'timeline-data').data, inPageReads = sectionRequests.length;
  assert.equal(inPageSource.tasks.length, 20);
  sectionBatch = inPageBatchRef; sectionTree = renderSection(); sectionHooks.flush(); await turns();
  assert.strictEqual(find(sectionTree, 'timeline-data').data, inPageSource, '本页具体工序切换批次时保留原数据和已挂载时间轴，不丢具体focus');
  assert.equal(find(sectionTree, 'pager').page.number, 2); assert.equal(sectionRequests.length, inPageReads, '当前页已有目标批次，不跳到该批首工序页');
  find(sectionTree, 'pager').onSize(50); sectionTree = await settleSection();
  assert.equal(find(sectionTree, 'timeline-data').data.tasks.length, 50);
  sectionBatch = anotherBatchRef; sectionTree = await settleSection();
  assert.equal(sectionRequests.at(-1).size, 50); assert.equal(sectionRequests.at(-1).locate_batch_ref, sectionBatch);
  assert.equal(sectionRequests.at(-1).snapshot_ref, timelineSnapshot(50), '同外层快照同页大小下新定位续用当前时间轴快照票据');
  assert.equal(sectionRequests.at(-1).page, 1, '新定位携带当前页码以便未定位时保留原页');
  assert.equal(find(sectionTree, 'pager').page.number, 2); assert.equal(find(sectionTree, 'timeline-data').data.tasks.length, 10);
  const settledSectionReads = sectionRequests.length; await settleSection();
  assert.equal(sectionRequests.length, settledSectionReads, '定位范围稳定后普通重渲染不重复读取');
  find(sectionTree, 'pager').onPage(1); sectionTree = await settleSection();
  assert.equal(sectionRequests.at(-1).snapshot_ref, timelineSnapshot(50), '切换每页条数后按新范围签发不同的 32 位 snapshot_ref');
  assert.equal(find(sectionTree, 'timeline-data').data.tasks.length, 50);
  assert.notEqual(timelineSnapshot(20), timelineSnapshot(50));
  assert.equal(timelineFromWorkspace(sectionBatch).props.locateBatchRef, sectionBatch);
  sectionHooks.unmount();

  // Keep a pending selection until its task arrives, then retain user scrolling on new data/zoom/resize.
  const locateHooks = hooks(); let locateSelected = 'first-batch', onLocateResize;
  let locateData = { tasks: [{ task_ref: 'first', batch_ref: 'first-batch', batch_id: 'B1', top: 260 }], deliveries: [] };
  const locateStubs = { ...timelineStubs, 'DashboardTimelineModel.js': { ...timelineStubs['DashboardTimelineModel.js'], timeLabel: String,
    // 整道条身份就是安排行编号（SegmentLaneModel.barKey(task_ref, null)）。
    layoutPrepared: value => ({ tasks: value.tasks, rows: [], start: 0, end: 3600000, height: 800, deliveries: new Map(),
      barLocations: new Map(value.tasks.map(task => [task.task_ref, { top: task.top, item: { start: 1800000 } }])) }) } };
  const locateContext = vm.createContext({ window: {}, __wbStubs: locateStubs, React: locateHooks.React,
    ResizeObserver: class { constructor(fn) { onLocateResize = fn; } observe() {} disconnect() {} } });
  const LocateTimeline = load(locateContext, 'DashboardTimeline.jsx');
  const renderLocate = () => locateHooks.render(() => LocateTimeline({ data: locateData, selectedBatch: locateSelected, onSelect() {} }));
  let locateTree = renderLocate();
  const locateBoard = { scrollLeft: 0, scrollTop: 0, clientWidth: 900, clientHeight: 330 };
  find(locateTree, 'div', props => props.className === 'dy-timeline-board').ref.current = locateBoard;
  locateHooks.flush(); locateTree = renderLocate(); locateHooks.flush(); assert.equal(locateBoard.scrollTop, 200);
  locateSelected = 'late-batch'; locateTree = renderLocate(); locateHooks.flush(); assert.equal(locateBoard.scrollTop, 200);
  locateData = { ...locateData, tasks: [...locateData.tasks, { task_ref: 'late', batch_ref: 'late-batch', batch_id: 'B2', top: 640 }] };
  locateTree = renderLocate(); locateHooks.flush(); assert.equal(locateBoard.scrollTop, 580, '选择不变，目标页稍后到达也完成定位');
  locateBoard.scrollLeft = 123; locateBoard.scrollTop = 777;
  find(locateTree, 'div', props => props.className === 'dy-timeline-board').onScroll();
  locateData = { ...locateData, tasks: locateData.tasks.map(task => ({ ...task })) };
  locateTree = renderLocate(); locateHooks.flush();
  assert.equal(locateBoard.scrollLeft, 123); assert.equal(locateBoard.scrollTop, 777, '相同选择收到重复数据不抢滚动');
  find(locateTree, 'zoom').onZoom(2); locateTree = renderLocate(); locateHooks.flush(); assert.equal(locateBoard.scrollTop, 777);
  locateBoard.clientWidth = 1100; onLocateResize(); renderLocate(); locateHooks.flush(); assert.equal(locateBoard.scrollTop, 777, '缩放和尺寸变化保留用户垂直滚动');
  locateHooks.unmount();

  // An unrestricted trial keeps its scope, resource names, row preparation and parsed times on hover/scroll.
  const trialGanttHooks = hooks(); let trialFilters = 0, trialNames = 0, trialBatchSets = 0, trialBatchChecks = 0; const trialLineWidths = [];
  class TrialBatchSet extends Set { constructor(values) { super(values); trialBatchSets++; } has(value) { trialBatchChecks++; return super.has(value); } }
  const trialTasks = [8, 9].map((hour, index) => ({ task_ref: 'task-' + index, batch_ref: 'batch', batch_id: 'B1', sequence: index + 1, process_label: '加工',
    start: '2026-10-12T0' + hour + ':00:00', end: '2026-10-12T' + String(hour + 1).padStart(2, '0') + ':00:00', machine_ref: 'machine', operator_ref: null, issues: [], quantity: 1, batch_quantity: 1, piece_id: null }));
  trialTasks.push({ ...trialTasks[1], task_ref: 'point', start: trialTasks[1].end, event_kind: 'point', duration_seconds: 0, occupies_resources: false });
  trialTasks.forEach(task => {
    task.original = {
      start: task.start, end: task.end, machine_ref: task.machine_ref, operator_ref: task.operator_ref,
      ...(task.event_kind === 'point' ? { event_kind: 'point', duration_seconds: 0, occupies_resources: false } : {}),
    };
  });
  trialTasks.filter = function (...args) { trialFilters++; return Array.prototype.filter.apply(this, args); };
  const trialMachines = [{ ref: 'machine', business_code: 'M1', label: '机床' }];
  trialMachines.forEach = function (...args) { trialNames++; return Array.prototype.forEach.apply(this, args); };
  const trialGanttData = { tasks: trialTasks, task_count: 3, scope: { batch_refs: ['batch'] }, resources: { machines: trialMachines, operators: [] } };
  const trialValues = { mode: 'machine', baseline: false, only_changed: false, query: '' }, trialPreferencePatches = [];
  const trialGanttStubs = { 'TrialControls.jsx': { Button: 'button', Tabs: 'tabs', Pager: 'pager', timeLabel: String, number: String },
    'ResourceControls.jsx': { TimelineZoom: 'zoom' }, 'TrialViewState.js': { useView: () => ({ value: trialValues, change(patch) { trialPreferencePatches.push(patch); Object.assign(trialValues, patch); return true; } }), Notice: 'notice' },
    'GanttPresentationUI.jsx': { useExpanded: () => ({ expanded: false }), Axis: 'axis' }, 'GanttPresentation.js': { axis: () => ({ ticks: [] }), laneResource: () => '',
      taskLines: (fields, mode, width) => { trialLineWidths.push(width); return { primary: '加工', secondary: '' }; } },
    'PointGantt.jsx': { Marker: 'point' }, 'FieldContract.js': { quantityReasons: {} } };
  const trialGanttContext = vm.createContext({ window: {}, __wbStubs: trialGanttStubs, trialRowSorts: 0, trialParses: 0, React: trialGanttHooks.React, Set: TrialBatchSet, innerWidth: 1280, innerHeight: 800,
    ResizeObserver: class { observe() {} disconnect() {} } });
  load(trialGanttContext, 'PointContract.js'); load(trialGanttContext, 'PlanGanttModel.js'); const TrialGantt = load(trialGanttContext, 'TrialGantt.jsx');
  vm.runInContext(`const rowSort = Array.prototype.sort; Array.prototype.sort = function (compare) {
    if (this[0] && this[0].t) trialRowSorts++; return rowSort.call(this, compare);
  }; const parseDate = Date.parse; Date.parse = function (text) { trialParses++; return parseDate.call(this, text); };`, trialGanttContext);
  let trialSelected = 'point';
  trialBatchSets = 0; trialBatchChecks = 0;
  const trialGanttRender = () => trialGanttHooks.render(() => TrialGantt({ data: trialGanttData, selected: trialSelected, onSelect() {}, detailsOpen: false, onToggleDetails() {} }));
  let trialGanttTree = trialGanttRender();
  assert.equal(trialBatchSets, 1); assert.equal(trialBatchChecks, 3);
  find(trialGanttTree, 'div', props => props.className === 'tt-board').ref.current = { scrollLeft: 100, clientWidth: 1000, querySelector: () => ({ getBoundingClientRect: () => ({ width: 100 }) }) };
  find(trialGanttTree, 'div', props => props.className === 'tt-ticks').ref.current = { clientWidth: 1000 };
  trialGanttHooks.flush(); trialGanttTree = trialGanttRender();
  find(trialGanttTree, 'input', props => props.type === 'checkbox' && props.checked).onChange({ target: { checked: false } }); trialGanttTree = trialGanttRender();
  const preparedTrialFilters = trialFilters, preparedTrialRows = trialGanttContext.trialRowSorts;
  assert.equal(trialGanttContext.trialParses, 12, 'Each current and original start/end is parsed once for the task list');
  trialLineWidths.length = 0; find(trialGanttTree, 'point').onHover({ clientX: 200, clientY: 200 }); trialGanttTree = trialGanttRender();
  assert(find(trialGanttTree, 'div', props => props.role === 'tooltip')); const hoverWidths = trialLineWidths.splice(0); assert.equal(hoverWidths.length, 2);
  find(trialGanttTree, 'div', props => props.className === 'tt-ticks').ref.current.clientWidth = 2000;
  find(trialGanttTree, 'div', props => props.className === 'tt-board').onScroll(); trialGanttTree = trialGanttRender();
  assert.equal(trialFilters, preparedTrialFilters); assert.equal(trialGanttContext.trialRowSorts, preparedTrialRows); assert.equal(trialNames, 1);
  assert.equal(trialGanttContext.trialParses, 12, 'Hover and scroll reuse the parsed times');
  assert.deepEqual(trialLineWidths, hoverWidths.map(width => width * 2), 'Bar label density follows the newly measured chart width');
  const trialLimitLabel = find(trialGanttTree, 'label', props => props.children.includes('原显示范围'));
  trialLimitLabel.children.find(child => child && child.type === 'input').props.onChange({ target: { checked: true } }); trialGanttTree = trialGanttRender();
  assert.equal(trialBatchSets, 2); const scopedTrialChecks = trialBatchChecks;
  trialValues.query = ' 加工 '; trialGanttTree = trialGanttRender();
  assert.equal(trialBatchSets, 2, 'Typing a search reuses the batch membership set'); assert.equal(trialBatchChecks, scopedTrialChecks + 3);
  trialGanttData.scope = { batch_refs: [] }; trialGanttTree = trialGanttRender();
  assert(!find(trialGanttTree, 'div', props => props['data-trial-task'] !== undefined), 'An explicit empty batch scope still matches no task');
  assert(find(trialGanttTree, 'div', props => props.role === 'status' && props.className === 'tt-notice'), 'A selected task filtered out of the rows has explicit feedback');
  const patchesBeforeLimitReveal = trialPreferencePatches.length;
  find(trialGanttTree, 'button', props => props.children.includes('显示并定位选中工序')).onClick();
  trialGanttTree = trialGanttRender(); trialGanttHooks.flush(); trialGanttTree = trialGanttRender();
  assert.equal(trialPreferencePatches.length, patchesBeforeLimitReveal, 'Releasing only a blocking original scope does not write empty preferences');
  assert.equal(trialValues.query, ' 加工 ', 'A search which already matches the selection stays in place');
  assert(find(trialGanttTree, 'div', props => props['data-trial-task'] === trialSelected));
  trialGanttData.scope = { batch_refs: ['batch'] }; trialGanttTree = trialGanttRender();
  find(trialGanttTree, 'label', props => props.children.includes('原显示范围')).children.find(child => child && child.type === 'input').props.onChange({ target: { checked: true } });
  trialGanttTree = trialGanttRender(); trialValues.only_changed = true; trialGanttTree = trialGanttRender();
  find(trialGanttTree, 'button', props => props.children.includes('显示并定位选中工序')).onClick();
  trialGanttTree = trialGanttRender(); trialGanttHooks.flush(); trialGanttTree = trialGanttRender();
  assert.deepEqual(JSON.parse(JSON.stringify(trialPreferencePatches.at(-1))), { only_changed: false });
  assert.equal(find(trialGanttTree, 'label', props => props.children.includes('原显示范围')).children.find(child => child && child.type === 'input').props.checked, true,
    'Revealing an unchanged selected task does not discard a scope that already includes it');
  trialValues.query = 'no-match'; trialGanttTree = trialGanttRender();
  find(trialGanttTree, 'button', props => props.children.includes('显示并定位选中工序')).onClick();
  trialGanttTree = trialGanttRender(); trialGanttHooks.flush(); trialGanttTree = trialGanttRender();
  assert.deepEqual(JSON.parse(JSON.stringify(trialPreferencePatches.at(-1))), { query: '' });
  trialGanttData.tasks = Array.from({ length: 35 }, (_, index) => ({ ...trialTasks[0], task_ref: 'page-' + String(index).padStart(2, '0'), changed: index < 30 }));
  trialGanttData.task_count = 35; trialSelected = 'page-34'; trialValues.only_changed = true; trialGanttTree = trialGanttRender();
  find(trialGanttTree, 'button', props => props.children.includes('显示并定位选中工序')).onClick();
  trialGanttTree = trialGanttRender(); trialGanttHooks.flush(); trialGanttTree = trialGanttRender();
  assert.equal(find(trialGanttTree, 'pager').page.number, 2, 'The unchanged selection is located across the page boundary once filters release it');
  assert(find(trialGanttTree, 'div', props => props['data-trial-task'] === trialSelected));
  trialSelected = 'absent-task'; trialGanttTree = trialGanttRender();
  assert(!find(trialGanttTree, 'div', props => props.role === 'status' && props.className === 'tt-notice'), 'A missing task is not mislabeled as filtered out');
  // 正定额零时长结案锚：不是真零工时点事件（PointContract.isPoint 为 false），但当前轨仍渲染可见可点实绩标记，原安排保留正时长基线条。
  const zeroActualSelected = [];
  const zeroActualTask = {
    ...trialTasks[0],
    task_ref: 'zero-actual-anchor',
    start: '2026-10-12T10:00:00',
    end: '2026-10-12T10:00:00',
    original: { start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', machine_ref: 'machine', operator_ref: null },
    execution_anchor: { basis: 'completed_actuals', message: '报工零时长完工结案' },
    issues: [],
    locked: true,
  };
  assert.equal(load(vm.createContext({ window: {} }), 'PointContract.js').isPoint(zeroActualTask), false, 'Positive-standard zero-duration actual anchor is not a zero-hour point event');
  trialValues.baseline = true; trialValues.only_changed = false; trialValues.query = '';
  const zeroAnchorData = { ...trialGanttData, tasks: [trialTasks[0], zeroActualTask], task_count: 2 };
  const zeroAnchorTree = trialGanttHooks.render(() => TrialGantt({ data: zeroAnchorData, selected: null, onSelect: ref => zeroActualSelected.push(ref), detailsOpen: false, onToggleDetails() {} }));
  const zeroAnchorMarker = find(zeroAnchorTree, 'point', props => props['data-task-ref'] === 'zero-actual-anchor');
  assert(zeroAnchorMarker, 'Positive-standard zero-duration actual anchor renders a visible point marker');
  assert.equal(zeroAnchorMarker['data-actual-zero-anchor'], 'true');
  assert.equal(zeroAnchorMarker.tone, 'success');
  assert(zeroAnchorMarker.title.includes('报工零时长完工结案'), zeroAnchorMarker.title);
  zeroAnchorMarker.onSelect();
  assert.deepEqual(zeroActualSelected, ['zero-actual-anchor']);
  const zeroAnchorBaseline = find(zeroAnchorTree, 'span', props => props.className === 'tt-baseline' && props['data-baseline-ref'] === 'zero-actual-anchor');
  assert(zeroAnchorBaseline, 'Original positive-duration arrangement remains a baseline bar');
  // 范围左边界含实绩锚：恰好落在 scope.range_start 上的正定额零时长实绩锚及其原安排对照条可见，落在右边界 range_end 上按半开区间排除。
  const boundaryData = { ...zeroAnchorData, scope: { range_start: '2026-10-12T10:00:00', range_end: '2026-10-12T18:00:00' } };
  const boundaryTree = trialGanttHooks.render(() => TrialGantt({ data: boundaryData, selected: null, onSelect() {}, detailsOpen: false, onToggleDetails() {} }));
  assert(find(boundaryTree, 'point', props => props['data-task-ref'] === 'zero-actual-anchor'), 'Zero-duration actual anchor at scope.range_start stays visible');
  assert(find(boundaryTree, 'span', props => props.className === 'tt-baseline' && props['data-baseline-ref'] === 'zero-actual-anchor'), 'Baseline bar stays visible alongside zero-duration actual anchor at scope.range_start');
  const rightBoundaryData = { ...zeroAnchorData, scope: { range_start: '2026-10-12T08:00:00', range_end: '2026-10-12T10:00:00' } };
  const rightBoundaryTree = trialGanttHooks.render(() => TrialGantt({ data: rightBoundaryData, selected: null, onSelect() {}, detailsOpen: false, onToggleDetails() {} }));
  assert(!find(rightBoundaryTree, 'point', props => props['data-task-ref'] === 'zero-actual-anchor'), 'Zero-duration actual anchor at exclusive scope.range_end is excluded');
  // 原零工时点事件 + 当前正时长实绩锚：原安排轨按 PointContract.isPoint(r.t.original) 独立渲染可见点标记，当前轨渲染正时长条。
  const origPointActualTask = {
    ...trialTasks[0],
    task_ref: 'orig-point-pos-actual',
    start: '2026-10-12T08:00:00',
    end: '2026-10-12T09:30:00',
    original: {
      start: '2026-10-12T08:00:00', end: '2026-10-12T08:00:00',
      machine_ref: 'machine', operator_ref: null,
      event_kind: 'point', duration_seconds: 0, occupies_resources: false,
    },
    execution_anchor: { basis: 'completed_actuals', message: '报工正时长完工' },
    issues: [],
    locked: true,
  };
  const origPointTree = trialGanttHooks.render(() => TrialGantt({
    data: { ...trialGanttData, scope: {}, tasks: [origPointActualTask], task_count: 1 },
    selected: null, onSelect() {}, detailsOpen: false, onToggleDetails() {},
  }));
  assert(find(origPointTree, 'button', props => props['data-task-ref'] === 'orig-point-pos-actual'), 'Positive-duration actual anchor renders a bar');
  const origPointBaselineMarker = find(origPointTree, 'point', props => props['data-baseline-ref'] === 'orig-point-pos-actual');
  assert(origPointBaselineMarker, 'Original zero-duration point arrangement renders a visible baseline point marker even when current anchor has positive duration');
  assert.equal(origPointBaselineMarker.tone, 'before');
  assert(!find(origPointTree, 'span', props => props.className === 'tt-baseline' && props['data-baseline-ref'] === 'orig-point-pos-actual'), '零时长原安排不画成区间条');
  // W4 R12 MINOR 3：7 天跨度下 1 分钟正时长试调条与正时长原安排基线条均保底 minWidth='1px'，文字阈值仍读真实比例宽度。
  trialLineWidths.length = 0;
  const shortTrialTask = {
    ...trialTasks[0],
    task_ref: 'short-minute-trial',
    start: '2026-10-12T08:00:00',
    end: '2026-10-12T08:01:00',
    original: { start: '2026-10-12T08:00:00', end: '2026-10-12T08:01:00', machine_ref: 'machine', operator_ref: null },
  };
  const farTrialTask = {
    ...trialTasks[0],
    task_ref: 'far-week-trial',
    start: '2026-10-18T23:00:00',
    end: '2026-10-19T00:00:00',
    original: { start: '2026-10-18T23:00:00', end: '2026-10-19T00:00:00', machine_ref: 'machine', operator_ref: null },
  };
  const shortTrialTree = trialGanttHooks.render(() => TrialGantt({
    data: { ...trialGanttData, scope: {}, tasks: [shortTrialTask, farTrialTask], task_count: 2 },
    selected: null, onSelect() {}, detailsOpen: false, onToggleDetails() {},
  }));
  const shortTrialBtn = find(shortTrialTree, 'button', props => props['data-task-ref'] === 'short-minute-trial');
  assert.equal(shortTrialBtn.style.minWidth, '1px', 'TrialGantt 正时长短条保底 minWidth=1px');
  const shortTrialBase = find(shortTrialTree, 'span', props => props.className === 'tt-baseline' && props['data-baseline-ref'] === 'short-minute-trial');
  assert.equal(shortTrialBase.style.minWidth, '1px', 'TrialGantt 正时长原安排短条保底 minWidth=1px');
  assert(trialLineWidths[0] > 0 && trialLineWidths[0] < 1, 'TrialGantt 条内文字阈值仍按真实比例宽度计算');
  trialGanttHooks.unmount();

  // The overdue flags share one pass and remain frozen with the data identity.
  const toolbarHooks = hooks(); let deadlineVisits = 0;
  const toolbarData = { task_count: 3, items: [{ task: { task_ref: 'one' }, deviation: { finish_late: true, unclosed: false } },
    { task: { task_ref: 'two' }, deviation: { finish_late: false, unclosed: true } },
    { task: { task_ref: 'three' }, deviation: { finish_late: false, unclosed: true } }] };
  const toolbarStubs = { 'ResourceControls.jsx': { Button: 'button', Icon: 'icon', TimelineZoom: 'zoom' }, 'WorkbenchTerms.js': { overdue: '超期' },
    'ActualGanttModel.js': { ...ActualGanttModel.default, deadlines(item) { deadlineVisits++; return ActualGanttModel.deadlines(item); },
      wire() { assert.fail('Deadlines no longer convert an unused date'); }, tickStep: () => 1, tickLabel: String } };
  const toolbarContext = vm.createContext({ window: {}, __wbStubs: toolbarStubs, React: toolbarHooks.React }); const ToolbarActualControls = load(toolbarContext, 'ActualGanttControls.jsx');
  const toolbarProps = { data: toolbarData, model: { groups: [], items: toolbarData.items, shownRefs: new Set(toolbarData.items.map(item => item.task.task_ref)) }, view: { mode: 'machine', query: '', late: 'all', collapsed: {}, selected: null }, width: 640, zoom: 1, exportReady: true };
  const toolbar = toolbarHooks.render(() => ToolbarActualControls.Toolbar(toolbarProps));
  toolbarHooks.render(() => ToolbarActualControls.Toolbar({ ...toolbarProps, width: 1000 })); assert.equal(deadlineVisits, 3);
  assert.deepEqual(find(toolbar, 'select').children.flat().map(option => option.props.children.join('')), ['全部工序 (3)', '已晚完成 (1)', '到期未确认完成 (2)']);
  assert.equal(find(toolbar, 'button', props => props.transfer === 'export').disabled, false);
  const refreshingToolbar = toolbarHooks.render(() => ToolbarActualControls.Toolbar({ ...toolbarProps, exportReady: false }));
  assert.equal(find(refreshingToolbar, 'button', props => props.transfer === 'export').disabled, true, '当前结果还没读回时导出不可点');
  // A first historical supplement preserves the selected original scope's
  const fieldContext = vm.createContext({ window: {}, __wbStubs: {
    'WorkbenchTerms.js': { execution_states: {}, report_actions: {} }, 'WorkbenchFormat.js': {} } });
  load(fieldContext, 'WorkbenchFormat.js'); const contract = load(fieldContext, 'FieldContract.js'), field = load(fieldContext, 'FieldDraftModel.js');
  const currentTask = { task_ref: 'current-task', operation_ref: 'current-operation', plan_ref: 'current-plan',
    start: '2026-09-08T08:00:00', end: '2026-09-09T10:00:00', machine_ref: 'original-machine', operator_ref: 'original-operator',
    execution: { write_context: { write_token: null, capabilities: {}, blocked_reasons: [] }, first_actual_start: '2026-09-01T00:00:00',
      known_completed_quantity: 10, target_quantity: 10, remaining_quantity: 0, unknown_record_count: 0, data_gaps: [],
      reports: [{ recorded_against_task_ref: 'current-task', report_no: 'R1', actual_start: '2026-09-08T08:00:00', actual_end: '2026-09-09T10:00:00' }] } };
  const initialized = field.initialize({ record: null, action: 'create', previousReport: field.previous(currentTask), now: new Date('2030-01-01T00:00:00Z') });
  assert.equal(initialized.draft.actual_start, '2026-09-09T10:00:00');
  assert.equal(initialized.draft.actual_end, '2030-01-01T08:00:00');
  assert.equal(initialized.draft.actual_machine_ref, '');
  assert.equal(initialized.draft.actual_operator_ref, '');
  assert.equal(contract.input(initialized.draft, null).actual_end, '2030-01-01T08:00:00');
  // 有效工时提交前只确认能解析成有限数（D6-6）；取值范围归后端，422 带字段路径标红。解析不了的才在本地标红。
  const enteredHours = hours => contract.input({ ...initialized.draft, actual_start: '', actual_end: '', effective_processing_hours: hours }, null);
  assert.equal(enteredHours('9007199254740992').effective_processing_hours, 9007199254740992);
  assert.equal(enteredHours('-1').effective_processing_hours, -1);
  for (const hours of ['abc', '1e309']) assert.throws(() => enteredHours(hours), /请核对标红的项/);
  const fieldHooks = hooks(); fieldContext.React = fieldHooks.React;
  stub(fieldContext, { 'FieldControls.jsx': { Button: 'button', ErrorBox: 'error', Feedback: 'feedback' }, 'ResourceControls.jsx': { Field: 'field', Choice: 'choice' } });
  const FieldEditorFields = load(fieldContext, 'FieldEditorFields.jsx'); load(fieldContext, 'FieldEditor.jsx');
  const renderFieldInputs = (overrides = {}) => fieldHooks.render(() => FieldEditorFields({
    task: currentTask, record: null, action: 'create', draft: initialized.draft, suggestions: {}, disabled: false, first: {}, change() {}, ...overrides
  }));
  const fieldInput = (tree, label) => find(tree, 'input', props => props['aria-label'] === label);
  const regularRecord = { completed_quantity: 0, actual_start: initialized.draft.actual_start, actual_end: initialized.draft.actual_end,
    effective_processing_hours: 1, actual_machine_ref: 'original-machine', actual_operator_ref: 'original-operator', remark: '原备注' };
  assert.equal(fieldInput(renderFieldInputs({ record: regularRecord, action: 'correct', draft: contract.draft(regularRecord) }), '本次完成数量').disabled, false);
  assert.equal(fieldInput(renderFieldInputs({ record: regularRecord, action: 'supplement', draft: contract.draft(regularRecord) }), '本次完成数量').disabled, true,
    'Supplement still protects an ordinary report whose known quantity is zero');
  // 已结案批次的原报工只开放有效工时和备注；数量、实际起止和设备人员保持原值。
  const closedOutTask = { ...currentTask, execution: { ...currentTask.execution, closed_out_maintenance: true } };
  const closedOutInputs = renderFieldInputs({ task: closedOutTask, record: regularRecord, action: 'correct', draft: contract.draft(regularRecord) });
  assert.deepEqual(['本次完成数量', '实际开工', '本次实际完工', '有效工时（小时）'].map(label => fieldInput(closedOutInputs, label).disabled), [true, true, true, false]);
  assert.equal(find(closedOutInputs, 'textarea', props => props['aria-label'] === '作业备注').disabled, false);
  assert.deepEqual(['actual_machine_ref', 'actual_operator_ref'].map(key => find(closedOutInputs, 'choice', props => props.field.key === key).disabled), [true, true]);
  // 外协工序不展示实际设备与人员下拉框，固定给出不占用本厂设备人员的说明。
  const externalInputs = renderFieldInputs({ task: { ...currentTask, source: 'external' }, record: null, action: 'create' });
  assert(!find(externalInputs, 'choice'), 'External operation never renders machine/operator choice inputs');
  assert.equal(find(externalInputs, 'p', props => props.role === 'note').children.join(''),
    '外协工序不占用本厂设备和人员，不用填实际设备和人员；跟进人请填在经办人里。');
  fieldHooks.unmount();

  // Closing a completed file command consumes it once and refreshes without the old snapshot.
  const fieldWorkspaceHooks = hooks(), fieldWorkspaceReads = []; let fieldResets = 0;
  const fileCommand = commandStub({ phase: 'idle', locked: false, reset() { fieldResets++; this.phase = 'idle'; return true; } });
  const fieldWorkspaceStubs = { 'resource-contract.js': {}, 'FieldControls.jsx': { Button: 'button', ErrorBox: 'error', Feedback: 'feedback' },
    'WorkbenchGuards.js': { useDirtyGuard: () => ({}), confirmLeave: async () => true }, 'WorkbenchPageContext.jsx': { useSnapshot() {} }, 'WorkbenchCaption.jsx': { useCaption() {} },
    'WorkbenchTerms.js': { current_official: '当前正式计划', plan_version: String }, 'FieldContract.js': { quantityReasons: {} }, 'ResourceControls.jsx': { Pager: 'field-pager' },
    'FieldFilters.jsx': 'field-filters', 'FieldTable.jsx': 'field-table', 'FieldDetail.jsx': 'field-detail', 'FieldFiles.jsx': 'field-files',
    'resource-api.js': { create: () => ({}) } };
  const fieldWorkspaceContext = vm.createContext({ window: {}, __wbStubs: fieldWorkspaceStubs, React: fieldWorkspaceHooks.React, AbortController, DOMException });
  // FieldAPI binds its execution namespace at load; this workspace check replaces only its readView answer.
  load(fieldWorkspaceContext, 'shared/session/command-session.js'); load(fieldWorkspaceContext, 'FieldAPI.js');
  stub(fieldWorkspaceContext, {
    'shared/session/command-session.js': { useCommand: () => fileCommand },
    'FieldAPI.js': {
      readView: async input => {
        fieldWorkspaceReads.push({ ...input });
        const { page, size, task_ref, operation_ref, snapshot_ref, ...scope } = input;
        return { meta: { snapshot_ref: 'field-snapshot' }, data: { scope,
          plan: { plan_ref: scope.plan_ref, display_name: '正式计划', kind: 'official', is_current_official: true, version: 1 },
          tasks: [{ task_ref: 'field-task', operation_ref: 'field-operation' }], page: { number: page || 1, size, total: 30, pages: 2 }, summary: {},
          // 查看当前正式计划搜到已结案退出的批次时，后端指出它最后排入的那版；其余读取给空列表。
          closed_out_batches: scope.plan_ref === 'field-plan' && scope.query === 'B9'
            ? [{ batch_id: 'B9', last_version: 3, last_plan_ref: 'last-plan' }] : [] } };
      },
    },
  });
  const FieldWorkspace = load(fieldWorkspaceContext, 'FieldWorkspace.jsx');
  const fieldWorkspaceProps = { initialContext: { plan_ref: 'field-plan', task_ref: 'field-task', operation_ref: 'field-operation', scope: { query: 'old-query' } } };
  const renderFieldWorkspace = () => fieldWorkspaceHooks.render(() => FieldWorkspace(fieldWorkspaceProps));
  const settleFieldWorkspace = async () => {
    let tree;
    for (let index = 0; index < 4; index++) { tree = renderFieldWorkspace(); fieldWorkspaceHooks.flush(); await turns(); }
    return tree;
  };
  let fieldWorkspaceTree = await settleFieldWorkspace();
  find(fieldWorkspaceTree, 'field-pager').onPage(2); fieldWorkspaceTree = await settleFieldWorkspace();
  assert.equal(fieldWorkspaceReads.at(-1).snapshot_ref, 'field-snapshot');
  find(fieldWorkspaceTree, 'button', props => props.children.includes('报工文件')).onClick(); fieldWorkspaceTree = renderFieldWorkspace();
  assert(find(fieldWorkspaceTree, 'field-files'));
  fileCommand.phase = 'done'; fileCommand.result = { result: 'committed' }; fieldWorkspaceTree = renderFieldWorkspace();
  const readsBeforeFileClose = fieldWorkspaceReads.length, resetsBeforeFileClose = fieldResets;
  find(fieldWorkspaceTree, 'field-files').onClose(); fieldWorkspaceTree = await settleFieldWorkspace();
  assert.equal(fieldResets, resetsBeforeFileClose + 1); assert.equal(fieldWorkspaceReads.length, readsBeforeFileClose + 1);
  assert.equal(fieldWorkspaceReads.at(-1).snapshot_ref, undefined); assert(!find(fieldWorkspaceTree, 'field-files'), '关闭文件窗后不再显示报工文件');
  find(fieldWorkspaceTree, 'button', props => props.children.includes('报工文件')).onClick(); fieldWorkspaceTree = renderFieldWorkspace();
  const readsBeforeFileCancel = fieldWorkspaceReads.length;
  find(fieldWorkspaceTree, 'field-files').onClose(); fieldWorkspaceTree = await settleFieldWorkspace();
  assert.equal(fieldWorkspaceReads.length, readsBeforeFileCancel, 'Closing an uncommitted file dialog does not refresh');
  find(fieldWorkspaceTree, 'field-filters').onChange({ plan_ref: 'field-plan', query: 'new-query', task_ref: 'stale-task', operation_ref: 'stale-operation' });
  fieldWorkspaceTree = await settleFieldWorkspace();
  assert.equal(fieldWorkspaceReads.at(-1).task_ref, undefined); assert.equal(fieldWorkspaceReads.at(-1).operation_ref, undefined);
  assert.equal(fieldWorkspaceReads.at(-1).page, 1); assert.equal(fieldWorkspaceReads.at(-1).query, 'new-query'); assert.equal(find(fieldWorkspaceTree, 'field-table').opened, null);
  find(fieldWorkspaceTree, 'field-table').onClear(); fieldWorkspaceTree = await settleFieldWorkspace();
  assert.equal(fieldWorkspaceReads.at(-1).query, undefined, 'Clearing field filters still replaces the old filter scope');
  assert.equal(fieldWorkspaceReads.at(-1).task_ref, undefined); assert.equal(fieldWorkspaceReads.at(-1).operation_ref, undefined);
  const nodeText = node => node === null || node === undefined || node === false ? '' : typeof node !== 'object' ? String(node)
    : node.props.children.flat(Infinity).map(nodeText).join('');
  assert(!find(fieldWorkspaceTree, 'div', props => props.className === 'field-note field-closed-out'), 'No closed-out hint without a match');
  find(fieldWorkspaceTree, 'field-filters').onChange({ plan_ref: 'field-plan', query: 'B9' }); fieldWorkspaceTree = await settleFieldWorkspace();
  const closedOutHint = find(fieldWorkspaceTree, 'p', props => props['data-field-closed-out'] === 'B9');
  assert.equal(closedOutHint.children.flat(Infinity).map(nodeText).join(''), '批次 B9 已结案，可查看最后排程 v3查看最后排程 v3');
  find(fieldWorkspaceTree, 'button', props => nodeText({ props }) === '查看最后排程 v3').onClick(); fieldWorkspaceTree = await settleFieldWorkspace();
  assert.deepEqual(JSON.parse(JSON.stringify(fieldWorkspaceReads.at(-1))), { plan_ref: 'last-plan', batch_ids: ['B9'], page: 1, size: 20 },
    'The hint opens the closed-out batch in its last official plan with an exact batch_ids scope');
  assert(!find(fieldWorkspaceTree, 'p', props => props['data-field-closed-out'] === 'B9'), '打开已结案批次后不再显示这条提示'); fieldWorkspaceHooks.unmount();

  // 现场记录跳实际甘特按（计划、任务、工序）在整份计划里定位这一道工序，范围只带计划：现场按排程行筛的完工日期、资源等条件
  // 和实际甘特按计划基准筛的口径不同，带过去会把要定位的工序筛到范围外；现场原筛选完整留在 return_to 里，返回时照原样恢复。
  {
    const detailHooks = hooks(), detailEvents = [];
    const detailTask = { task_ref: 'field-task', operation_ref: 'field-operation', plan_ref: 'field-plan', batch_id: 'B1', operation_label: '加工', quantity: 1, batch_quantity: 1,
      execution: { execution_state: 'partial', closed_out_maintenance: false, write_context: {}, data_gaps: [], reports: [], voided_reports: [] } };
    const fieldFilter = { plan_ref: 'field-plan', query: 'B1', state: 'partial', plan_finish_date_from: '2026-09-10', plan_finish_date_to: '2026-09-10', resource_type: 'machine', resource_ref: 'm2' };
    const fieldReturn = { plan_ref: 'field-plan', scope: fieldFilter, table: { page: 1, size: 20 }, task_ref: 'field-task', operation_ref: 'field-operation' };
    const detailContext = vm.createContext({ window: {}, React: detailHooks.React, __wbStubs: {
      'FieldContract.js': { pieceLabel: () => '共同工序', quantity: String, quantityReasons: {}, blocked: () => '', display: String, date: String, hours: String },
      'FieldAPI.js': {}, 'FieldControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues', State: 'state' }, 'WorkbenchControls.jsx': {},
      'GanttPresentation.js': {}, 'PlanGanttModel.js': {}, 'PointContract.js': {}, 'PointGanttModel.js': {}, 'GanttPresentationUI.jsx': {}, 'PointGantt.jsx': {},
      'WorkbenchReferences.jsx': { WorkbenchReference: 'reference' }, 'ResourceControls.jsx': { EmptyState: 'empty' }, 'FieldVoidEditor.jsx': 'void-editor', 'FieldEditor.jsx': 'editor',
      'shared/session/query.js': { useQuery: () => ({ loading: false, error: null, result: { data: { task: detailTask } } }) } } });
    const FieldDetail = load(detailContext, 'FieldDetail.jsx').FieldDetail;
    const detailTree = detailHooks.render(() => FieldDetail({ taskRef: 'field-task', scope: fieldFilter, returnContext: fieldReturn, snapshot: 'field-snapshot', revision: 0,
      command: commandStub({ locked: false }), editor: null, taskOutOfScope: false, reportRetired: false, onTaskStatus() {}, onNavigate: (target, context) => detailEvents.push({ target, context }) }));
    find(detailTree, 'button', props => props.children.includes('现场实际甘特')).onClick();
    const [{ target: detailTarget, context: detailTargetContext }] = detailEvents;
    assert.equal(detailTarget, 'fieldgantt');
    assert.deepEqual([detailTargetContext.plan_ref, detailTargetContext.task_ref, detailTargetContext.operation_ref], ['field-plan', 'field-task', 'field-operation']);
    assert.equal(JSON.stringify(detailTargetContext.scope), JSON.stringify({ plan_ref: 'field-plan', task_ref: 'field-task' }), 'The actual gantt binds the single source task scope');
    assert.equal(detailTargetContext.return_to.view, 'field');
    assert.strictEqual(detailTargetContext.return_to.context, fieldReturn, 'Returning restores the full field filter');
    detailHooks.unmount();
  }

  // Only the actual CSV export gets the longer transport deadline; other downloads keep 20 seconds.
  // Every download runs through APSWorkbenchTransport.download: attachment, CSV magic bytes and a backend filename with its .csv suffix.
  const downloadDeadlines = [], downloadTimers = new Map(); let downloadTimerId = 0, actualScopeCalls = 0;
  const actualCsvName = '现场实际甘特-2026-10-26T101500.csv', csvBytes = [0xef, 0xbb, 0xbf, 0x61];
  const downloadContext = vm.createContext({ window: {}, __wbStubs: {
      'ActualGanttContract.js': { scope: value => { actualScopeCalls++; return value; } },
    },
    setTimeout(fn, delay) { downloadDeadlines.push(delay); const id = ++downloadTimerId; downloadTimers.set(id, fn); return id; },
    clearTimeout(id) { downloadTimers.delete(id); } });
  const downloadFetch = withTransport(downloadContext, call => file(Uint8Array.from(csvBytes), 'text/csv',
    { 'Content-Disposition': "attachment; filename*=UTF-8''" + encodeURIComponent(call.path.endsWith('/actual-gantt/export') ? actualCsvName : 'export.csv') }));
  load(downloadContext, 'resource-contract.js'); const DownloadResourceAPI = load(downloadContext, 'resource-api.js'); const DownloadActualAPI = load(downloadContext, 'ActualGanttAPI.js');
  const resourceDownloads = DownloadResourceAPI.forNamespace('resources'), exportController = new AbortController();
  await resourceDownloads.download('plans/plan/export', {}, exportController.signal);
  await resourceDownloads.download('execution/files/export', {}, exportController.signal, { timeout: 35000 });
  const exportPlanRef = 'a'.repeat(48);
  const actualExport = await DownloadActualAPI.export({ plan_ref: exportPlanRef }, { snapshot_ref: 'snap-1', format: 'csv', local_query: '', late_filter: 'all' }, exportController.signal);
  assert.equal(actualScopeCalls, 0, 'ActualGanttAPI.export must not re-run full ActualGanttContract.scope on an already admitted scope');
  assert.equal(actualExport.filename, actualCsvName, 'The saved name is the backend Content-Disposition name');
  assert.deepEqual([...new Uint8Array(await actualExport.blob.arrayBuffer())], csvBytes);
  assert.deepEqual(downloadDeadlines, [20000, 35000, 60000]); assert.equal(downloadTimers.size, 0);
  // The actual export scope travels in a POST body like its read, never in the query string.
  const actualCall = downloadFetch.calls.at(-1);
  assert.equal(actualCall.method, 'POST'); assert.equal(actualCall.url.href, 'http://127.0.0.1:8080/api/workbench/v1/actual-gantt/export');
  assert.deepEqual(actualCall.body, { plan_ref: exportPlanRef, snapshot_ref: 'snap-1', format: 'csv', local_query: '', late_filter: 'all' }); assert.equal(actualCall.headers.Accept, 'text/csv,application/json');
  assert.equal(downloadFetch.calls.some(call => call.signal.aborted), false);

  // Collapsible Gantt route groups construct node cards on demand per open group and reset across piece/batch switches.
  {
    // The route list and each group card it renders are separate instances on one host, identified by component and key;
    // a group no longer rendered in a pass unmounts with its open state.
    const routeListPage = hooks(), detailReads = new Map(), selectedRefs = [];
    let dateFormats = 0;
    const ref = number => number.toString(16).padStart(48, '0');
    const detailKeys = new Set(['process_label', 'start', 'end']);
    const makeNode = (id, batch_id, piece_id, sequence, predIds = []) => {
      const task_ref = ref(id);
      detailReads.set(task_ref, 0);
      return new Proxy({
        task_ref, operation_ref: ref(id + 100), batch_id, piece_id, sequence,
        process_label: '工序-' + id, start: '2026-10-12T08:00:00', end: '2026-10-12T09:00:00',
        predecessor_operation_refs: predIds.map(pred => ref(pred + 100))
      }, {
        get(target, prop, receiver) {
          if (detailKeys.has(prop)) detailReads.set(task_ref, detailReads.get(task_ref) + 1);
          return Reflect.get(target, prop, receiver);
        }
      });
    };
    const nodes = [
      makeNode(1, 'B1', null, 10),
      makeNode(2, 'B1', 'P1', 20, [1]),
      makeNode(3, 'B1', 'P1', 30, [2]),
      makeNode(4, 'B1', 'P2', 20, [1]),
      makeNode(5, 'B1', 'P3', 20, [1]),
      makeNode(6, 'B2', null, 10),
      makeNode(7, 'B2', 'P2', 20, [6]),
      makeNode(8, 'B2', 'P3', 20, [6])
    ];
    const routeListStubs = {
      'ResourceControls.jsx': { Button: 'button' },
      'WorkbenchFormat.js': { dateTime: value => { dateFormats++; return String(value); } }
    };
    const routeListContext = vm.createContext({ window: {}, __wbStubs: routeListStubs, React: routeListPage.React, Date, Map, Set, Number });
    const RouteListGraph = load(routeListContext, 'GanttGraph.js'); const GanttRouteList = load(routeListContext, 'GanttRouteList.jsx');
    const graphIndex = RouteListGraph.create({
      state: 'available', reason: null, scope: 'full_plan', nodes, critical_task_refs: [], critical_edges: []
    });
    const loadedRefs = new Set(nodes.map(node => node.task_ref));
    const expandRouteTree = node => {
      if (!node || typeof node !== 'object') return node;
      if (Array.isArray(node)) return node.map(expandRouteTree);
      if (typeof node.type === 'function') return expandRouteTree(routeListPage.render(() => node.type(node.props), node.type.name + ':' + node.props.key));
      if (!node.props || !node.props.children) return node;
      return { ...node, props: { ...node.props, children: expandRouteTree(node.props.children) } };
    };
    const collectNodes = (node, match, out = []) => {
      if (!node || typeof node !== 'object') return out;
      if (Array.isArray(node)) { node.forEach(child => collectNodes(child, match, out)); return out; }
      if (match(node)) out.push(node);
      if (node.props && node.props.children) collectNodes(node.props.children, match, out);
      return out;
    };
    const renderRouteList = (targetRef, collapsible = true) => routeListPage.pass(() => expandRouteTree(routeListPage.render(() => GanttRouteList({
      index: graphIndex, targetRef, loadedRefs, onSelect: taskRef => selectedRefs.push(taskRef), collapsible
    }))));
    const renderedTaskRefs = tree => collectNodes(tree, node => node.type === 'li' && node.props && node.props['data-gantt-route-node'])
      .map(node => node.props['data-gantt-route-node']);
    const groupDetail = (tree, label) => collectNodes(tree, node => node.type === 'details' && node.props && node.props.className === 'gantt-route-group')
      .find(node => JSON.stringify(node.props.children).includes(label));

    let tree = renderRouteList(ref(2), true);
    assert.deepEqual(renderedTaskRefs(tree), [ref(1), ref(2), ref(3)]);
    assert.equal(groupDetail(tree, '共同工序').props.open, true);
    assert.equal(groupDetail(tree, '分件 P1').props.open, true);
    assert.equal(groupDetail(tree, '分件 P2').props.open, false);
    assert.equal(groupDetail(tree, '分件 P3').props.open, false);
    assert(detailReads.get(ref(1)) > 0 && detailReads.get(ref(2)) > 0 && detailReads.get(ref(3)) > 0);
    assert.equal(detailReads.get(ref(4)), 0, 'Collapsed sibling group P2 performs 0 detail property reads');
    assert.equal(detailReads.get(ref(5)), 0, 'Collapsed sibling group P3 performs 0 detail property reads');
    assert.equal(dateFormats, 12, 'Only the 3 open nodes format start/end timestamps');

    groupDetail(tree, '分件 P2').props.onToggle({ currentTarget: { open: true } });
    tree = renderRouteList(ref(2), true);
    assert.equal(groupDetail(tree, '分件 P1').props.open, true);
    assert.equal(groupDetail(tree, '分件 P2').props.open, true);
    assert.equal(groupDetail(tree, '分件 P3').props.open, false);
    assert.deepEqual(renderedTaskRefs(tree), [ref(1), ref(2), ref(3), ref(4)]);
    assert(detailReads.get(ref(4)) > 0);
    assert.equal(detailReads.get(ref(5)), 0);
    find(tree, 'button', props => props['aria-label'] && props['aria-label'].includes('分件 P2 · 20 工序-4')).onClick();
    assert.deepEqual(selectedRefs, [ref(4)]);
    tree = renderRouteList(ref(3), true);
    assert.equal(groupDetail(tree, '分件 P1').props.open, true);
    assert.equal(groupDetail(tree, '分件 P2').props.open, true, 'Switching operations within the same piece P1 retains manually opened P2');
    assert.equal(groupDetail(tree, '分件 P3').props.open, false);
    assert.deepEqual(renderedTaskRefs(tree), [ref(1), ref(2), ref(3), ref(4)]);
    groupDetail(tree, '共同工序').props.onToggle({ currentTarget: { open: false } });
    tree = renderRouteList(ref(2), true);
    assert.equal(groupDetail(tree, '共同工序').props.open, false, 'Manually closed group stays closed across same-piece operation switches');
    assert.deepEqual(renderedTaskRefs(tree), [ref(2), ref(3), ref(4)]);

    const readsP1BeforeSwitch = detailReads.get(ref(2)), readsP2BeforeSwitch = detailReads.get(ref(4));
    tree = renderRouteList(ref(5), true);
    assert.equal(groupDetail(tree, '共同工序').props.open, true);
    assert.equal(groupDetail(tree, '分件 P1').props.open, false);
    assert.equal(groupDetail(tree, '分件 P2').props.open, false);
    assert.equal(groupDetail(tree, '分件 P3').props.open, true);
    assert.deepEqual(renderedTaskRefs(tree), [ref(1), ref(5)]);
    assert.equal(detailReads.get(ref(2)), readsP1BeforeSwitch);
    assert.equal(detailReads.get(ref(4)), readsP2BeforeSwitch);
    assert(detailReads.get(ref(5)) > 0);
    groupDetail(tree, '分件 P2').props.onToggle({ currentTarget: { open: true } });
    tree = renderRouteList(ref(5), true);
    assert.equal(groupDetail(tree, '分件 P2').props.open, true);
    tree = renderRouteList(ref(8), true);
    assert.equal(groupDetail(tree, '共同工序').props.open, true);
    assert.equal(groupDetail(tree, '分件 P2').props.open, false, 'Switching to another batch with the same piece IDs resets manual open state');
    assert.equal(groupDetail(tree, '分件 P3').props.open, true);
    assert.deepEqual(renderedTaskRefs(tree), [ref(6), ref(8)]);
    assert.equal(detailReads.get(ref(7)), 0);

    tree = renderRouteList(ref(2), false);
    assert.equal(collectNodes(tree, node => node.type === 'details').length, 0);
    assert.deepEqual(renderedTaskRefs(tree), [ref(1), ref(2), ref(3), ref(4), ref(5)]);
  }
  {
    // R4 UI 契约：候选交付结案实绩文案、决策工序 closed_out 状态、试调原计划对照锚详情。
    const textOf = node => {
      if (node == null || typeof node === 'boolean') return '';
      if (typeof node === 'string' || typeof node === 'number') return String(node);
      if (Array.isArray(node)) return node.map(textOf).join('');
      if (typeof node === 'object') {
        if (typeof node.type === 'function') return textOf(node.type(node.props || {}));
        if (node.props) return textOf(node.props.children);
      }
      return '';
    };
    const r4Hooks = hooks();
    const r4Stubs = {
      'ResourceControls.jsx': { Pager: 'pager', Button: 'button', Modal: 'modal' },
      'WorkbenchReferences.jsx': { WorkbenchReference: 'ref', WorkbenchError: 'err' },
      'RunOperationEffort.jsx': { Detail: 'effort-detail', Effort: 'effort', Standard: 'effort-std' },
      'GanttRouteList.jsx': 'route-list',
      'RunDecisionExport.jsx': { Export: 'export' },
      'RunDecisionAPI.js': {},
      'BatchContract.js': { label: (_, v) => String(v) },
      'TrialControls.jsx': {
        Button: 'button', Issues: 'issues', ErrorBox: 'err', Tabs: () => null,
        Table: ({ rows, columns }) => [...columns.map(([label]) => label), ...rows.flatMap(r => columns.map(([, fn]) => fn(r)))],
        number: String, hours: String, timeLabel: v => 'T:' + v,
      },
      'TrialContract.js': { check() {} },
      'WorkbenchGuards.js': { useDirtyGuard() {}, confirmLeave: async () => true },
      'WorkbenchDatePickerModel.js': { factoryTime: String },
      'TrialGantt.jsx': { resourceNames: () => ref => ref || '无' },
    };
    const fieldQueryStub = { useQuery: () => ({ loading: false, error: null, reload() {}, result: null }) };
    const r4Ctx = vm.createContext({ window: {}, __wbStubs: {
        ...r4Stubs,
        'shared/session/query.js': fieldQueryStub,
        'TrialAdoptionHistoryState.js': { restore: () => ({ tab: null }), remember() {} },
        'TrialViewState.js': { useView: () => ({ value: { result_tab: 'delivery' }, change() { return true; }, reset() {} }), defaults: () => ({ result_tab: 'delivery' }), Notice: () => null },
        'TrialAdoptionHistory.jsx': () => null,
        'FieldControls.jsx': { Button: p => r4Hooks.React.createElement('button', p, p.children), ErrorBox: () => null, Issues: () => null, State: () => null },
        'WorkbenchControls.jsx': { usePrintLayout: () => false },
        'GanttPresentation.js': { axis: () => ({ ticks: [] }), taskLines: () => ({ primary: '', secondary: '' }) },
        'GanttPresentationUI.jsx': { Axis: () => null },
        'PointGanttModel.js': { bounds: (s, e) => ({ start: s, end: e }), instant: v => Date.parse(v + 'Z') },
        'PointGantt.jsx': { Marker: 'marker' },
        'FieldVoidEditor.jsx': () => null,
        'FieldEditor.jsx': () => null,
        'FieldAPI.js': { detail: async () => null },
      }, React: r4Hooks.React, Map, Set, Number, Date, Object, history: { state: null, replaceState() {} }, location: { href: '' }, innerWidth: 1280, innerHeight: 800 });
    for (const name of ['shared/contract/kit.js', 'shared/csv.js', 'WorkbenchTerms.js', 'WorkbenchFormat.js', 'PointContract.js', 'RunGenerationContract.js', 'RunCandidateModel.js', 'RunReasons.jsx', 'RunCandidateControls.jsx', 'RunCandidateAnalysis.jsx', 'DashboardCandidatePanels.jsx', 'RunDecisionDetails.jsx', 'TrialDetails.jsx', 'TrialResults.jsx', 'TrialExport.js', 'FieldContract.js', 'FieldDetail.jsx']) {
      load(r4Ctx, name);
    }
    const CandControls = mod(r4Ctx, 'RunCandidateControls.jsx');
    const CandAnalysis = mod(r4Ctx, 'RunCandidateAnalysis.jsx');
    const DashPanels = mod(r4Ctx, 'DashboardCandidatePanels.jsx');
    const DecDetails = mod(r4Ctx, 'RunDecisionDetails.jsx');
    const TrialDetail = mod(r4Ctx, 'TrialDetails.jsx').TrialDetails;
    const TrialRes = mod(r4Ctx, 'TrialResults.jsx');
    const TrialExp = mod(r4Ctx, 'TrialExport.js');
    const FieldDet = mod(r4Ctx, 'FieldDetail.jsx').FieldDetail;
    const closedBatchDelivery = { batch_ref: '1'.repeat(48), batch_id: 'B1', part_no: 'P1', part_label: '件一', quantity: 3, operation_count: 2, scheduled_operation_count: 0, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, completion_state: 'complete', due_date: '2026-09-08', due_state: 'specified', due_issue: null, planned_finish: '2026-09-09T10:00:00', partial_planned_finish: null, risk: 'overdue', delay_hours: 10, last_operations: [], issues: [], delivery_source: 'closed_out_actual' };
    const completedActualDelivery = { batch_ref: '3'.repeat(48), batch_id: 'B3', part_no: 'P3', part_label: '件三', quantity: 4, operation_count: 1, scheduled_operation_count: 1, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, completion_state: 'complete', due_date: '2026-09-12', due_state: 'specified', due_issue: null, planned_finish: '2026-09-11T16:00:00', partial_planned_finish: null, risk: 'on_time', delay_hours: 0, last_operations: [], issues: [], delivery_source: 'completed_actual' };
    const plannedBatchDelivery = { batch_ref: '2'.repeat(48), batch_id: 'B2', part_no: 'P2', part_label: '件二', quantity: 5, operation_count: 1, scheduled_operation_count: 1, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, completion_state: 'complete', due_date: '2026-09-20', due_state: 'specified', due_issue: null, planned_finish: '2026-09-10T10:00:00', partial_planned_finish: null, risk: 'on_time', delay_hours: 0, last_operations: [], issues: [] };
    const deliveryTree = r4Hooks.render(() => CandControls.Delivery({
      data: {
        summary: { state: 'complete', overdue_count: 1, total_tardiness_hours: 10, batch_count: 2, closed_out_batch_count: 1, completed_actual_batch_count: 0, due_eligible_count: 2, due_evaluation_count: 2, excluded_due_count: 0, invalid_due_count: 0, unknown_due_count: 0, known_due_count: 2, known_overdue_count: 1, known_tardiness_hours: 10 },
        issues: [], items_complete: true,
        items: [closedBatchDelivery, plannedBatchDelivery],
      },
      onLast() {},
    }), 'r4-delivery');
    const deliveryText = textOf(deliveryTree);
    assert(deliveryText.includes('超期批次（含实绩）') && deliveryText.includes('含已结案实绩 1 批'), deliveryText);
    assert(deliveryText.includes('完工时间') && deliveryText.includes('交付状态') && !deliveryText.includes('预计交付'), deliveryText);
    assert(deliveryText.includes('2 道 · 已结案退出') && deliveryText.includes('报工确认完工') && deliveryText.includes('实际超期') && deliveryText.includes('排产起日前已整批结案'));
    assert(deliveryText.includes('1 / 1 道') && deliveryText.includes('预计按期'));
    const catalogTree = r4Hooks.render(() => CandControls.Catalog({
      result: { data: {
        candidate_count: 1, catalog_complete: true, page: { number: 1, size: 20, total: 1, pages: 1 },
        candidates: [{
          candidate_ref: 'c'.repeat(48), label: '候选1', status: 'completed', completeness: 'complete', task_count: 2,
          metrics: {
            overdue_count: { value: 1, reason: null },
            total_tardiness_hours: { value: 10, reason: null }, makespan_hours: { value: 5, reason: null },
          },
        }],
      } },
      selectedRef: null, busy: false, query: {}, onQuery() {}, onSelect() {},
    }), 'r4-catalog');
    assert(textOf(catalogTree).includes('预计超期批次') && !textOf(catalogTree).includes('超期批次（含实绩）'), textOf(catalogTree));
    const analysisData = {
      candidate_ref: 'c'.repeat(48), batch_count: 3,
      baseline: { available: true, comparison_available: true, reason: null },
      operations: { operation_count: 4, changed_operation_refs: [] },
      metrics: {
        overdue_count: { state: 'complete', value: 1, known_subtotal: 1, unknown_count: 0, total_count: 3, reason: null, due_eligible_count: 3, known_due_count: 3, unknown_due_count: 0, excluded_due_count: 0, invalid_due_count: 0, closed_out_batch_count: 1, completed_actual_batch_count: 1 },
        total_tardiness_hours: { state: 'complete', value: 10, known_subtotal: 10, unknown_count: 0, total_count: 3, reason: null, closed_out_batch_count: 1, completed_actual_batch_count: 1 },
        changed_operation_count: { state: 'complete', value: 0, known_subtotal: 0, unknown_count: 0, total_count: 4, reason: null },
        machine_change_count: { state: 'complete', value: 0, known_subtotal: 0, unknown_count: 0, total_count: 4, reason: null },
      },
      before_metrics: { overdue_count: { state: 'complete', value: 0, due_eligible_count: 3, known_due_count: 3, unknown_due_count: 0, excluded_due_count: 0, invalid_due_count: 0, closed_out_batch_count: 0, completed_actual_batch_count: 1 } },
      delivery_deltas: { overdue_count: null, total_tardiness_hours: null },
      batches: [
        { batch_ref: closedBatchDelivery.batch_ref, batch_id: 'B1', part_label: '件一', before: plannedBatchDelivery, after: closedBatchDelivery, delay_delta_hours: null },
        { batch_ref: completedActualDelivery.batch_ref, batch_id: 'B3', part_label: '件三', before: completedActualDelivery, after: completedActualDelivery, delay_delta_hours: 0 },
        { batch_ref: plannedBatchDelivery.batch_ref, batch_id: 'B2', part_label: '件二', before: plannedBatchDelivery, after: plannedBatchDelivery, delay_delta_hours: 0 },
      ],
    };
    const analysisOverviewText = r4Hooks.render(() => textOf(CandAnalysis.Overview({ data: analysisData })), 'r4-analysis-overview');
    assert(analysisOverviewText.includes('超期批次（含实绩）') && analysisOverviewText.includes('含已结案实绩 1 批') && analysisOverviewText.includes('含已完工实绩 1 批'), analysisOverviewText);
    const analysisBatchesText = r4Hooks.render(() => textOf(CandAnalysis.Batches({ data: analysisData, onBatch() {}, onLast() {} })), 'r4-analysis-batches');
    assert(analysisBatchesText.includes('原正式计划完工时间') && analysisBatchesText.includes('候选完工时间') && !analysisBatchesText.includes('原正式计划预计完工') && !analysisBatchesText.includes('候选预计完工'), analysisBatchesText);
    assert(analysisBatchesText.includes('报工确认完工') && analysisBatchesText.includes('已结案退出') && analysisBatchesText.includes('已完工固定'), analysisBatchesText);
    const openedPlans = [];
    const historyTree = r4Hooks.render(() => CandAnalysis.History({
      data: {
        total: 1,
        items: [{
          receipt_ref: 'a'.repeat(32),
          committed_at_utc: '2026-09-10T02:00:00Z',
          row_count: 4,
          official_plan: { plan_ref: 'f'.repeat(48), version: 2, label: '正式计划 v2' },
          adoption: { reason: '按候选排产采用', declared_operator: '计划员甲', application_operator: '班长乙', adopted_at: '2026-09-10T10:00:00' },
        }],
      },
      onPlan: plan => openedPlans.push(plan),
    }), 'r4-analysis-history');
    const historyText = textOf(historyTree);
    assert(historyText.includes('正式计划 v2') && historyText.includes('计划员甲') && historyText.includes('班长乙') && historyText.includes('按候选排产采用'), historyText);
    const openPlanBtn = find(historyTree, 'button', props => props['aria-label'] === '打开原采用计划 v2');
    assert(openPlanBtn && openPlanBtn.disabled === undefined);
    openPlanBtn.onClick();
    assert.deepEqual(openedPlans, [{ plan_ref: 'f'.repeat(48), version: 2, label: '正式计划 v2' }]);
    assert.equal(DashPanels.risk(closedBatchDelivery), '实际超期 10 小时');
    assert.equal(DashPanels.risk(completedActualDelivery), '实际按期');
    const dashData = {
      candidate: { candidate_ref: 'c'.repeat(48), label: '候选1' },
      baseline: { available: true, baseline_ref: 'b'.repeat(48) },
      tradeoffs: { benefits: [], costs: [], all_differences: [] },
      summary: {
        before: { state: 'complete', overdue_count: 0, known_overdue_count: 0, total_tardiness_hours: 0, known_tardiness_hours: 0, closed_out_batch_count: 0, completed_actual_batch_count: 0, due_eligible_count: 2, known_due_count: 2, unknown_due_count: 0, excluded_due_count: 0, invalid_due_count: 0, changeovers: { value: 0, reason: null } },
        after: { state: 'complete', overdue_count: 1, known_overdue_count: 1, total_tardiness_hours: 10, known_tardiness_hours: 10, closed_out_batch_count: 1, completed_actual_batch_count: 0, due_eligible_count: 2, known_due_count: 2, unknown_due_count: 0, excluded_due_count: 0, invalid_due_count: 0, changeovers: { value: 0, reason: null } },
      },
      resource_common: {
        before: { machine: { resource_count: 1, occupied_hours: 1, available_hours: 8 }, operator: { resource_count: 1, occupied_hours: 1, available_hours: 8 } },
        after: { machine: { resource_count: 1, occupied_hours: 1, available_hours: 8, utilization_ratio: 0.125, demand_ratio: 0.125, balance_state: 'complete', balance_cv: 0, balance_reason: null },
          operator: { resource_count: 1, occupied_hours: 1, available_hours: 8, utilization_ratio: 0.125, demand_ratio: 0.125, balance_state: 'complete', balance_cv: 0, balance_reason: null } },
      },
      resources: [], resource_scope_complete: true, resource_scope_unknown_rows: 0,
      machine_changes: { count: 0, known_count: 1, unknown_count: 0, operation_refs: [] },
      batches: [
        { batch_ref: closedBatchDelivery.batch_ref, batch_id: 'B1', part_label: '件一', before: plannedBatchDelivery, after: closedBatchDelivery, delay_delta_hours: null },
        { batch_ref: completedActualDelivery.batch_ref, batch_id: 'B3', part_label: '件三', before: completedActualDelivery, after: completedActualDelivery, delay_delta_hours: 0 },
      ],
    };
    const dashMetricsText = textOf(DashPanels.Metrics({ data: dashData }));
    assert(dashMetricsText.includes('超期批次（含实绩）') && dashMetricsText.includes('含已结案实绩 1 批'), dashMetricsText);
    const dashBatchesText = textOf(DashPanels.Batches({ data: dashData, selected: null, onSelect() {} }));
    assert(dashBatchesText.includes('原安排 / 预计完工') && dashBatchesText.includes('候选安排 / 完工时间'), dashBatchesText);
    assert(dashBatchesText.includes('报工确认完工') && dashBatchesText.includes('已结案退出') && dashBatchesText.includes('已完工固定') && dashBatchesText.includes('实际超期 10 小时') && dashBatchesText.includes('实际按期'), dashBatchesText);
    const dashSummaryText = textOf(DashPanels.Summary({ data: dashData, onClose() {} }));
    assert(dashSummaryText.includes('超期批次（含实绩）'), dashSummaryText);
    const decRiskText = textOf(DecDetails.CurrentRisk({ row: { after: closedBatchDelivery } }));
    assert(decRiskText.includes('实际超期') && decRiskText.includes('已结案退出 · 2 道工序') && !decRiskText.includes('0 / 2 道已安排'));
    const decCompletedRiskText = textOf(DecDetails.CurrentRisk({ row: { after: completedActualDelivery } }));
    assert(decCompletedRiskText.includes('实际按期') && decCompletedRiskText.includes('已完工固定 · 1 道工序'), decCompletedRiskText);
    const decSummaryText = textOf(DecDetails.Summary({
      data: {
        baseline: { state: 'available', kind: 'candidate' },
        summary: {
          before: { state: 'complete', complete_batch_count: 1, closed_out_batch_count: 1, completed_actual_batch_count: 0, batch_count: 2, overdue_count: 1, total_tardiness_hours: 10, due_eligible_count: 2, known_due_count: 2, unknown_due_count: 0, excluded_due_count: 0, invalid_due_count: 0, deferred_batch_count: 0 },
          after: { state: 'complete', complete_batch_count: 1, closed_out_batch_count: 1, completed_actual_batch_count: 0, batch_count: 2, overdue_count: 1, total_tardiness_hours: 10, due_eligible_count: 2, known_due_count: 2, unknown_due_count: 0, excluded_due_count: 0, invalid_due_count: 0, deferred_batch_count: 0 },
          common_completed_batch_count: 1,
          common_delivery: {
            before: { state: 'complete', overdue_count: 0, total_tardiness_hours: 0, closed_out_batch_count: 0, completed_actual_batch_count: 0 },
            after: { state: 'complete', overdue_count: 0, total_tardiness_hours: 0, closed_out_batch_count: 0, completed_actual_batch_count: 0, due_eligible_count: 1, known_due_count: 1, unknown_due_count: 0, excluded_due_count: 0, invalid_due_count: 0 },
            delay_delta_hours: 0, overdue_delta_count: 0,
          },
        },
      },
    }));
    assert(decSummaryText.includes('工序已排齐 1 / 1 批') && decSummaryText.includes('已结案退出 1 批') && decSummaryText.includes('超期批次（含实绩）'), decSummaryText);
    const decListTree = DecDetails.BatchList({ data: { items: [
      { ...closedBatchDelivery, before: plannedBatchDelivery, after: closedBatchDelivery, operation_change_count: 2, operation_unknown_count: 0, finish_delta_hours: null },
      { ...completedActualDelivery, before: completedActualDelivery, after: completedActualDelivery, operation_change_count: 0, operation_unknown_count: 0, finish_delta_hours: 0 },
    ] }, difference: true, selectedRef: null, onSelect() {} });
    const decListText = textOf(decListTree);
    assert(decListText.includes('完工时间 / 待料') && !decListText.includes('预计完工 / 待料'), decListText);
    assert(decListText.includes('报工确认完工') && decListText.includes('已完工固定'), decListText);
    const closedState = { status: 'closed_out', reason: { code: 'closed_out_batch', message: '整批已在排产起日前完工结案，采用后退出新正式计划。' } };
    const arrText = textOf(DecDetails.Arrangement({ row: null, absent: false, state: closedState }));
    assert(arrText.includes('已结案退出') && arrText.includes('采用后退出新正式计划'));
    const timeline = DecDetails.ChainTimeline({
      row: { before: { start: '2026-09-09T08:00:00', end: '2026-09-09T10:00:00', occupied_segments: [] }, after: null,
        before_state: { status: 'arranged', reason: null }, after_state: closedState },
      bounds: { start: 0, end: 100 }, difference: true,
    });
    assert(timeline.props['aria-label'].includes('当前查看：已结案退出'));
    // 试调读取给每道工序都配齐原安排与当前试调两侧的工时（trial/preparation.py 的 apply_preparation）；这几道是没有保存运行时需求的保留行，
    // 缺账由 state 与 data_gaps 表示（facts/preparation_projection.py 的 project_operation_effort）。
    const trialEffort = (source, role) => {
      const external = source === 'external', completed = role === 'completed';
      const side = {
        source, quantity_basis: 'unknown', target_quantity: null, execution_quantity_basis: 'batch', execution_target_quantity: 3, remaining_quantity: completed ? 0 : 3,
        setup_standard_hours: null, processing_standard_hours: null, required_standard_hours: null,
        setup_state: external ? 'external' : completed ? 'already_completed' : 'unknown', requirement_role: role,
        external_cycle_days: null, external_group_id: null, external_merge_mode: null, effort_basis: null,
        state: external ? 'not_applicable' : 'unavailable', allocation_state: external ? 'external' : role,
        data_gaps: external ? [] : [{ field: 'runtime_requirement', code: 'runtime_requirement_missing', message: '这条记录未分别保存准备和加工所需的标准工时。' }],
        evidence_source: { kind: 'trial', draft_ref: 'e'.repeat(48) },
        standard: external
          ? { basis: 'archived_operation_standard', setup_standard_hours: null, unit_standard_hours: null, target_quantity: 3, remaining_quantity: 3, standard_total_hours: null, state: 'not_applicable', reason: { code: 'external_cycle', message: '外协按周期安排。' } }
          : { basis: 'archived_operation_standard', setup_standard_hours: 0, unit_standard_hours: 1, target_quantity: 3, remaining_quantity: completed ? 0 : 3, standard_total_hours: 3, state: 'complete', reason: null },
      };
      return { before: side, after: side };
    };
    const anchorTask = {
      task_ref: 'a'.repeat(48), row_ref: 'b'.repeat(48), operation_ref: 'c'.repeat(48), batch_ref: 'd'.repeat(48),
      source_task_ref: null, source_row_ref: null, batch_id: 'B1', process_label: '车削', part_no: 'P1', part_name: '件一',
      piece_id: null, quantity: 3, batch_quantity: 3, priority: 'normal', due_date: '2026-09-09', due_state: 'specified', due_issue: null,
      source: 'internal', machine_ref: 'm'.repeat(48), operator_ref: 'o'.repeat(48),
      start: '2026-09-09T08:00:00', end: '2026-09-09T10:00:00',
      original: { machine_ref: 'm'.repeat(48), operator_ref: 'o'.repeat(48), start: '2026-09-10T08:00:00', end: '2026-09-10T10:00:00' },
      hours: { setup_hours: 0, unit_hours: 1, total_hours: 3, basis: 'effective_processing_hours' },
      predecessor_refs: [], predecessor_operation_refs: [], issues: [], data_gaps: [],
      edit_context: { can_change: false, blocked_reasons: [] },
      execution_anchor: { basis: 'completed_actuals', message: '已整批结案，按实际开完工时间和资源固定，正式采用时退出新计划。' },
      execution_at_creation: null, execution: null, operation_effort: trialEffort('internal', 'completed'),
    };
    const detailTree = r4Hooks.render(() => TrialDetail({
      data: { status: 'editing', draft_ref: 'e'.repeat(48), base: { candidate_ref: null }, write_context: { capabilities: {} }, tasks: [anchorTask], resources: { machines: [], operators: [], authorizations: [] } },
      selected: anchorTask.task_ref, commands: {}, onSelect() {}, onEditing() {}, onRecheck() {}, guardOwner: 'r4', editorRevision: 0, inspectFocus: { current: null }, onCollapse() {},
    }), 'r4-trial-detail');
    const primaryFacts = textOf(find(detailTree, 'dl', props => props.className === 'tt-facts').children);
    assert(primaryFacts.includes('实际开工T:2026-09-09T08:00:00'));
    assert(primaryFacts.includes('实际完工T:2026-09-09T10:00:00'));
    assert(!primaryFacts.includes('预计开工T:2026-09-09T08:00:00'));
    const origFactsText = textOf(find(detailTree, 'details', props => props.className === 'wb-gantt-detail-section' && textOf(props.children).includes('原安排与保存时的工时')).children);
    const findFn = (node, name) => !node || typeof node !== 'object' ? null : Array.isArray(node) ? node.map(c => findFn(c, name)).find(Boolean) : typeof node.type === 'function' && node.type.name === name ? node : findFn(node.props && node.props.children, name);
    const refsElOf = tree => findFn(tree, 'References');
    const refsText = textOf(refsElOf(detailTree));
    assert(refsText.includes('当前实际开工') && refsText.includes('当前实际完工') && refsText.includes('原安排开工') && refsText.includes('原安排完工') && !refsText.includes('原预计开工'), refsText);
    assert(origFactsText.includes('原安排开工') && origFactsText.includes('原安排完工') && !origFactsText.includes('原预计开工'), origFactsText);
    // R9 MINOR 6：试调三态时间文案——同组外协借锚（merged_external_actuals）与无锚计划各自准确表述。
    const mergedExternalTask = { ...anchorTask, task_ref: 'e'.repeat(48), source: 'external', operation_effort: trialEffort('external', 'retained'), execution_anchor: { basis: 'merged_external_actuals', message: '同合并外协组已证实实际周期，按同组实绩固定。' } };
    const mergedTree = r4Hooks.render(() => TrialDetail({
      data: { status: 'editing', draft_ref: 'e'.repeat(48), base: { candidate_ref: null }, write_context: { capabilities: {} }, tasks: [mergedExternalTask], resources: { machines: [], operators: [], authorizations: [] } },
      selected: mergedExternalTask.task_ref, commands: {}, onSelect() {}, onEditing() {}, onRecheck() {}, guardOwner: 'r4-merged', editorRevision: 0, inspectFocus: { current: null }, onCollapse() {},
    }), 'r4-trial-detail-merged');
    const mergedPrimaryText = textOf(find(mergedTree, 'dl', props => props.className === 'tt-facts').children);
    const mergedRefsText = textOf(refsElOf(mergedTree));
    assert(mergedPrimaryText.includes('同组实绩固定开工') && mergedPrimaryText.includes('同组实绩固定完工') && !mergedPrimaryText.includes('实际开工') && !mergedPrimaryText.includes('预计开工'), mergedPrimaryText);
    assert(mergedRefsText.includes('同组实绩固定开工') && mergedRefsText.includes('同组实绩固定完工') && mergedRefsText.includes('原安排开工'), mergedRefsText);
    const plannedTask = { ...anchorTask, task_ref: '9'.repeat(48), execution_anchor: null, operation_effort: trialEffort('internal', 'retained') };
    const plannedTree = r4Hooks.render(() => TrialDetail({
      data: { status: 'editing', draft_ref: 'e'.repeat(48), base: { candidate_ref: null }, write_context: { capabilities: {} }, tasks: [plannedTask], resources: { machines: [], operators: [], authorizations: [] } },
      selected: plannedTask.task_ref, commands: {}, onSelect() {}, onEditing() {}, onRecheck() {}, guardOwner: 'r4-planned', editorRevision: 0, inspectFocus: { current: null }, onCollapse() {},
    }), 'r4-trial-detail-planned');
    const plannedRefsText = textOf(refsElOf(plannedTree));
    assert(plannedRefsText.includes('当前预计开工') && plannedRefsText.includes('当前预计完工') && plannedRefsText.includes('原安排开工'), plannedRefsText);
    const execSectionOf = tree => find(tree, 'details', props => props.className === 'wb-gantt-detail-section' && textOf(props.children).includes('执行依据'));
    const officialDraftExecText = textOf(execSectionOf(detailTree).children);
    assert(officialDraftExecText.includes('建草稿时的报工记录') && officialDraftExecText.includes('本次读取的报工记录'), officialDraftExecText);
    const candidateSavedTree = r4Hooks.render(() => TrialDetail({
      data: { status: 'saved', draft_ref: 'e'.repeat(48), scenario_ref: 's'.repeat(48), base: { candidate_ref: 'f'.repeat(48) }, write_context: { capabilities: {} }, tasks: [anchorTask], resources: { machines: [], operators: [], authorizations: [] } },
      selected: anchorTask.task_ref, commands: {}, onSelect() {}, onEditing() {}, onRecheck() {}, guardOwner: 'r4-cand', editorRevision: 0, inspectFocus: { current: null }, onCollapse() {},
    }), 'r4-trial-detail-cand');
    const candidateSavedExecText = textOf(execSectionOf(candidateSavedTree).children);
    assert(candidateSavedExecText.includes('候选生成时的报工记录') && candidateSavedExecText.includes('保存方案时的报工记录'), candidateSavedExecText);
    const trialClosedBatch = {
      batch_ref: '1'.repeat(48), batch_id: 'B1', part_name: '件一', quantity: 3, priority: 'normal',
      due_date: '2026-09-08', due_state: 'specified', due_issue: null,
      baseline_finish: '2026-09-09T10:00:00', finish: '2026-09-09T10:00:00',
      partial_baseline_finish: null, partial_finish: null, late_hours: 10, improvement_hours: 0,
      changed: false, moved: false, risk: 'overdue',
      before: closedBatchDelivery, after: closedBatchDelivery,
    };
    const trialCompletedBatch = {
      ...trialClosedBatch, batch_ref: '3'.repeat(48), batch_id: 'B3', part_name: '件三',
      due_date: '2026-09-12', baseline_finish: '2026-09-11T16:00:00', finish: '2026-09-11T16:00:00',
      late_hours: 0, risk: 'on_time', before: completedActualDelivery, after: completedActualDelivery,
    };
    // 这一段已完工行自己的准备与切换汇总（trial/preparation.py 的 preparation_projection、trial_changeovers 对 anchorTask 两侧工时的实算）：
    // 已完工工序不进八项需求，只在“已完工”类别里计 1 道、工时待确认；两侧相同，变化为 0；一台设备上只有这一道工序，切换 0 次。
    const trialMetric = (unknown, groups) => ({ value: unknown ? null : 0, known_subtotal: 0, state: unknown ? 'unavailable' : 'not_applicable',
      known_count: 0, unknown_count: unknown, total_count: unknown, scope: 'full_admission', metric_version: 'decision-preparation-v4', member_unit: 'operation',
      reason: unknown ? { code: 'runtime_requirement_missing', message: '部分工序未分别保存准备和加工所需的标准工时；已保存的工时与原工时定额分别列出。' } : null,
      ...(groups ? { coverage_groups: groups } : {}) });
    const trialMetrics = Object.fromEntries(['setup', 'processing'].flatMap(kind => Object.entries({ pending: ['new_schedule', 'unplanned', 'deferred', 'unknown'],
      scheduled: ['new_schedule', 'unknown'], unplanned: ['unplanned'], deferred: ['deferred'] }).map(([group, groups]) => [group + '_' + kind + '_hours', trialMetric(0, groups)])));
    const completedRoles = Object.fromEntries(['retained', 'execution', 'completed'].map(name => [name, { count: name === 'completed' ? 1 : 0,
      ...Object.fromEntries(['setup', 'processing', 'required'].map(kind => [kind + '_standard_hours', trialMetric(name === 'completed' ? 1 : 0)])) }]));
    const completedCoverage = Object.fromEntries(['new_schedule', 'unplanned', 'deferred', 'retained', 'execution', 'completed', 'external', 'unknown']
      .map(name => [name, name === 'completed' ? [anchorTask.operation_ref] : []]));
    const trialPreparation = { metric_version: 'decision-preparation-v4', scope: 'full_admission', before: trialMetrics, after: trialMetrics,
      deltas: Object.fromEntries(Object.keys(trialMetrics).map(key => [key, { value: 0, state: 'comparable', direction: 'equal', reference_value: 0, selected_value: 0 }])),
      role_totals: { before: completedRoles, after: completedRoles }, coverage: { before: completedCoverage, after: completedCoverage } };
    const trialChangeSide = { changed_machine_count: 0, conflict: false, conflict_count: 0, count: 0, covered_operation_refs: [anchorTask.operation_ref], events: [], issues: [],
      known_changed_machine_count: 0, known_count: 0, metric_version: 'type_changeover_v2', source: 'saved_arrangement_sequence', state: 'complete', unknown_count: 0 };
    const trialChangeovers = { metric_version: 'type_changeover_v2', scope: 'complete_trial', before: trialChangeSide, after: trialChangeSide };
    const trialData = {
      name: '试调结案', status: 'editing', draft_ref: 'e'.repeat(48), scenario_ref: null, updated_at: '2026-09-10T08:00:00',
      base: { candidate_ref: 'f'.repeat(48) }, base_identity: { candidate_ref: 'f'.repeat(48), kind: 'candidate', display_name: '候选1', completeness: 'complete' },
      validation: { constraints_status: 'valid', issues: [] }, task_count: 1, tasks: [anchorTask], unplanned_operations: [],
      change_history: [], resources: { machines: [], operators: [], authorizations: [] },
      capacity: { start: '2026-09-09T08:00:00', end: '2026-09-10T10:00:00', resources: [] },
      comparison: {
        changeovers: 0, changeover_reason: null, changed_operations: 0, moved_operations: 0, batches: [trialClosedBatch, trialCompletedBatch],
        preparation_common: trialPreparation, changeover_common: trialChangeovers,
        before_delivery_summary: { state: 'complete', due_evaluation_count: 2, due_eligible_count: 2, known_due_count: 2, excluded_due_count: 0, invalid_due_count: 0, unknown_due_count: 0, closed_out_batch_count: 1, completed_actual_batch_count: 0, overdue_count: 1, total_tardiness_hours: 10 },
        delivery_summary: { state: 'complete', due_evaluation_count: 2, due_eligible_count: 2, known_due_count: 2, excluded_due_count: 0, invalid_due_count: 0, unknown_due_count: 0, closed_out_batch_count: 1, completed_actual_batch_count: 0, overdue_count: 1, total_tardiness_hours: 10 },
      },
    };
    const trialSummaryText = textOf(TrialRes.Summary({ data: trialData }));
    assert(trialSummaryText.includes('超期批次（含实绩）'), trialSummaryText);
    const trialWindowActualSummaryText = textOf(TrialRes.Summary({
      data: {
        ...trialData,
        comparison: {
          ...trialData.comparison,
          batches: [trialCompletedBatch],
          delivery_summary: { ...trialData.comparison.delivery_summary, closed_out_batch_count: 0, completed_actual_batch_count: 1, overdue_count: 0, total_tardiness_hours: 0 },
        },
      },
    }));
    assert(trialWindowActualSummaryText.includes('超期批次（含实绩）'), trialWindowActualSummaryText);
    const trialResultsTree = r4Hooks.render(() => TrialRes.Results({ data: trialData, onSelect() {} }), 'r4-trial-results');
    const trialResultsText = textOf(trialResultsTree);
    assert(trialResultsText.includes('原工序安排 / 完工时间') && trialResultsText.includes('试调工序安排 / 完工时间') && trialResultsText.includes('交付状态') && !trialResultsText.includes('预计交付'), trialResultsText);
    assert(trialResultsText.includes('已结案退出') && trialResultsText.includes('报工确认完工：T:2026-09-09T10:00:00') && trialResultsText.includes('实际超期'));
    assert(trialResultsText.includes('已完工固定') && trialResultsText.includes('报工确认完工：T:2026-09-11T16:00:00') && trialResultsText.includes('实际按期'), trialResultsText);
    const trialCsv = TrialExp.csv({
      ...trialData,
      comparison: {
        ...trialData.comparison,
        batches: [
          trialClosedBatch,
          trialCompletedBatch,
          {
            ...trialClosedBatch, batch_ref: '2'.repeat(48), batch_id: '2609', part_name: '=件二', changed: true,
            baseline_finish: '2026-09-10T10:00:00', finish: '2026-09-10T10:00:00.250000', late_hours: 0, risk: 'on_time',
            before: plannedBatchDelivery, after: plannedBatchDelivery,
          },
        ],
      },
    }).text;
    assert(trialCsv.includes('对比基准预计完工 / 报工确认完工') && trialCsv.includes('试调预计完工 / 报工确认完工'));
    // 文本就是文本：纯数字批号与公式前缀的文本加一撇，数量、工时按数写；时刻把 T 换成空格并保留小数秒；是否写“是 / 否”。
    assert(trialCsv.includes(',"\'2609","\'=件二",3,"普通","2026-09-08","2026-09-10 10:00:00","2026-09-10 10:00:00.250000",0,0,"是","否","预计按期",'), trialCsv);
    assert(trialCsv.includes('报工确认完工：2026-09-09 10:00:00') && trialCsv.includes('报工确认完工：2026-09-11 16:00:00')
      && trialCsv.includes('；更新时间：2026-09-10 08:00:00；') && !/\dT\d/.test(trialCsv), trialCsv);
    assert(trialCsv.includes('实际超期') && trialCsv.includes('已结案退出') && trialCsv.includes('实际按期') && trialCsv.includes('已完工固定') && !trialCsv.includes('预计超期'));
    fieldQueryStub.useQuery = () => ({
      loading: false, error: null, reload() {},
      result: { data: { task: {
        task_ref: 'a'.repeat(48), plan_ref: '2'.repeat(48), operation_ref: 'c'.repeat(48), batch_id: 'B1', operation_label: '10 车削', piece_id: null,
        quantity: 3, batch_quantity: 3, planned_start: '2026-09-09T08:00:00', planned_end: '2026-09-09T10:00:00',
        execution: {
          execution_state: 'complete', data_gaps: [], closed_out_maintenance: false,
          // 一条只报了数量 0 的已撤销报工：其余各项都没填。
          voided_reports: [{
            report: { report_ref: '9'.repeat(48), report_no: 'R-VOID', source: 'manual', recorded_against_plan_ref: '2'.repeat(48), recorded_at: '2026-09-09T11:05:00',
              local_operator: '班长甲', declared_operator: null, revision_ref: '8'.repeat(48), completed_quantity: 0, actual_start: null, actual_end: null,
              effective_processing_hours: null, actual_machine_label: null, actual_operator_label: null, remark: '',
              correction_history: [{ revision_ref: '8'.repeat(48), previous_revision_ref: null, action: 'create', before: null, reason: null, local_operator: '班长甲',
                declared_operator: null, recorded_at: '2026-09-09T11:05:00', receipt_ref: 'q'.repeat(32),
                after: { completed_quantity: 0, actual_start: null, actual_end: null, effective_processing_hours: null, actual_machine_ref: null, actual_operator_ref: null, remark: '' } }] },
            void_fact: { void_fact_ref: 'w'.repeat(48), recorded_at: '2026-09-09T11:10:00', local_operator: '班长甲', declared_operator: null, reason: '重复报工' },
          }],
          write_context: { write_token: null, capabilities: {}, blocked_reasons: [] },
          reports: [
            { report_ref: '1'.repeat(48), report_no: 'R-CUR', recorded_against_plan_ref: '2'.repeat(48), recorded_plan_relation: 'current', completed_quantity: 1, actual_start: '2026-09-09T08:00:00', actual_end: '2026-09-09T09:00:00', effective_processing_hours: 1, actual_machine_label: 'M1', actual_operator_label: 'O1', remark: '', write_context: { capabilities: {}, blocked_reasons: [] }, correction_history: [] },
            { report_ref: '2'.repeat(48), report_no: 'R-OLD', source: 'excel', recorded_against_plan_ref: '1'.repeat(48), recorded_plan_relation: 'earlier', completed_quantity: 1, actual_start: '2026-09-09T09:00:00', actual_end: '2026-09-09T10:00:00', effective_processing_hours: 1, actual_machine_label: 'M1', actual_operator_label: 'O1', remark: '', write_context: { capabilities: {}, blocked_reasons: [] },
              correction_history: [
                { revision_ref: '4'.repeat(48), previous_revision_ref: null, action: 'create', before: null, reason: null, local_operator: '班长甲', declared_operator: null, recorded_at: '2026-09-09T10:05:00', receipt_ref: 'r'.repeat(32),
                  after: { completed_quantity: 1, actual_start: '2026-09-09T08:39:30', actual_end: '2026-09-09T10:00:00', effective_processing_hours: 1.2345, actual_machine_ref: '6'.repeat(48), actual_operator_ref: '7'.repeat(48), remark: '首件' } },
                { revision_ref: '5'.repeat(48), previous_revision_ref: '4'.repeat(48), action: 'correct', reason: '按工单更正', local_operator: '班长甲', declared_operator: null, recorded_at: '2026-09-09T10:20:00', receipt_ref: 's'.repeat(32),
                  before: { completed_quantity: 1, actual_start: '2026-09-09T08:39:30', actual_end: '2026-09-09T10:00:00', effective_processing_hours: 1.2345, actual_machine_ref: '6'.repeat(48), actual_operator_ref: '7'.repeat(48), remark: '首件' },
                  after: { completed_quantity: 1, actual_start: '2026-09-09T09:00:00', actual_end: '2026-09-09T10:00:00', effective_processing_hours: 1, actual_machine_ref: '8'.repeat(48), actual_operator_ref: '7'.repeat(48), remark: '' } },
              ] },
            { report_ref: '3'.repeat(48), report_no: 'R-NEW', recorded_against_plan_ref: '3'.repeat(48), recorded_plan_relation: 'later', completed_quantity: 1, actual_start: '2026-09-09T10:00:00', actual_end: '2026-09-09T11:00:00', effective_processing_hours: 1, actual_machine_label: 'M1', actual_operator_label: 'O1', remark: '', write_context: { capabilities: {}, blocked_reasons: [] }, correction_history: [] },
          ],
        },
      } } },
    });
    const fieldProps = { taskRef: 'a'.repeat(48), scope: {}, returnContext: {}, snapshot: 'snap-1', revision: 1, command: commandStub({ locked: false }), editor: null, retained: null, onDraft() {}, onEdit() {}, onCloseEditor() {}, onDone() {}, onNavigate() {}, nextDraft: null, onContinueReady() {}, onRefresh() {} };
    const fieldTree = r4Hooks.render(() => FieldDet(fieldProps), 'r4-field-detail');
    const fieldText = textOf(fieldTree);
    assert(fieldText.includes('R-CUR按本计划录入') && fieldText.includes('R-OLD按旧计划录入') && fieldText.includes('R-NEW按后续计划录入'));
    // 当前报工表的备注格：没写备注（库里存空串）写“未填写”，与报表页同字，不写“未知”“无”。
    const currentReportRow = find(fieldTree, 'tr', props => textOf(props.children[0]).startsWith('R-CUR'));
    assert.equal(textOf(currentReportRow.children[6]), '未填写', currentReportRow.children.map(textOf).join(' | '));
    // 已撤销报工只报了数量 0：0 是值并带单位，其余没填的项写“未填写”，单位只跟在有值的项后面。
    assert(fieldText.includes('原数量 0 件 · 原有效工时 未填写') && fieldText.includes('原实际起止未填写 至 未填写')
      && fieldText.includes('原设备 / 人员未填写 / 未填写') && fieldText.includes('原备注未填写'), fieldText);
    assert(!fieldText.includes('未知 件') && !fieldText.includes('未知 小时') && !fieldText.includes('未填写 小时'), fieldText);
    // 展开 R-OLD 的录入信息：录入来源取报工来源词表的中文叫法，不外显原码。
    find(fieldTree, mod(r4Ctx, 'FieldControls.jsx').Button, props => props['aria-label'] === '录入信息 R-OLD').onClick();
    const recordText = textOf(r4Hooks.render(() => FieldDet(fieldProps), 'r4-field-detail'));
    assert(recordText.includes('录入来源Excel 导入'), recordText);
    assert(!recordText.includes('excel'), '录入来源不外显原码');
    // 同一处展开的更正记录：只列变化的项，更正前后写法与报工导出同字——时刻空格写法保留秒、工时原精度、空备注原样；资源只写“资源已更正”。
    assert(recordText.includes('按工单更正实际开工2026-09-09 08:39:30 → 2026-09-09 09:00:00有效工时1.2345 → 1实际设备资源已更正备注首件 → '), recordText);
    assert(!recordText.includes('首件 → 未知') && !recordText.includes('T08:39:30'), '空备注原样、时刻不外显 T');
    // R9 MINOR 4 + OD 资源定位 + 切窗重读过渡态隔离 + 冲突段精确 task_refs：
    // prepareTasks 不再构造物理 resourceMembers；combinePrepared 唯一消费 occupancy.resources[].task_refs；
    // Conflicts 直接消费 segment.task_refs，绝不按物理包络把切到第 2 段资源的工序误列为第 1 段资源冲突；
    // PlanWorkspace 切窗重读过渡态（loading/shown!==result）禁用资源跳转，不把旧窗成员拼进新窗 scope。
    {
      const multiCtx = vm.createContext({ window: {}, React: r4Hooks.React, Map, Set, Number, Date, Object, __wbStubs: {
        'ResourceControls.jsx': { Button: 'button', Issues: 'issues', ErrorBox: 'err' },
        'GanttRouteList.jsx': 'route-list',
        'WorkbenchControls.jsx': { Pager: 'pager', EmptyState: 'empty' },
        'PlanGantt.jsx': { PlanSegmentUI: 'segment' },
        'WorkbenchReferences.jsx': { errorText: () => '' },
      } });
      for (const name of ['shared/contract/kit.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'FieldContract.js', 'PointContract.js', 'PointGanttModel.js', 'PlanGanttModel.js', 'PlanDetailsUI.jsx']) load(multiCtx, name);
      const MultiModel = mod(multiCtx, 'PlanGanttModel.js'), MultiDetails = mod(multiCtx, 'PlanDetailsUI.jsx');
      const m1 = '1'.repeat(48), m2 = '2'.repeat(48), o1 = '3'.repeat(48), t1 = '4'.repeat(48), t2 = '5'.repeat(48), t3 = '8'.repeat(48);
      const narrowScope = { range_start: '2026-10-12T09:30:00', range_end: '2026-10-12T10:30:00', selection: 'overlap', boundary: 'half_open', time_basis: 'factory_local' };
      // B1 物理行 machine_ref=m1（08:00-11:00），实占两段：08:00-09:30 在 m1、09:30-11:00 在 m2；09:30-10:30 缩窗只覆盖第二段。
      // m1 窗口内仅含 B2、B3 且二者冲突。
      const narrowData = {
        plan: { plan_ref: 'a'.repeat(48), display_name: '正式计划', version: 1, is_current_official: true },
        scope: { source: 'production', kind: 'plan_workspace', plan_ref: 'a'.repeat(48), range_start: narrowScope.range_start, range_end: narrowScope.range_end },
        plan_span: { start: '2026-10-12T08:00:00', end: '2026-10-12T12:00:00' },
        time_scope: narrowScope, task_count: 3, provenance: {},
        gantt_graph: { state: 'available', scope: 'full_plan', nodes: [], critical_task_refs: [], critical_edges: [] },
        resources: [
          { ref: m1, kind: 'machine', label: '机床 M1', business_code: 'M1' },
          { ref: m2, kind: 'machine', label: '机床 M2', business_code: 'M2' },
          { ref: o1, kind: 'operator', label: '人员 O1', business_code: 'O1' },
        ],
        tasks: [
          { task_ref: t1, operation_ref: '6'.repeat(48), batch_id: 'B1', sequence: 10, process_label: '车削', piece_id: null, machine_ref: m1, operator_ref: o1, start: '2026-10-12T08:00:00', end: '2026-10-12T11:00:00',
            occupied_segments: [
              { start: '2026-10-12T08:00:00', end: '2026-10-12T09:30:00', machine: { ref: m1, label: '机床 M1' }, operator: { ref: o1, label: '人员 O1' } },
              { start: '2026-10-12T09:30:00', end: '2026-10-12T11:00:00', machine: { ref: m2, label: '机床 M2' }, operator: { ref: o1, label: '人员 O1' } }] },
          { task_ref: t2, operation_ref: '7'.repeat(48), batch_id: 'B2', sequence: 10, process_label: '铣削', piece_id: null, machine_ref: m1, operator_ref: o1, start: '2026-10-12T09:30:00', end: '2026-10-12T10:30:00', occupied_segments: [] },
          { task_ref: t3, operation_ref: '9'.repeat(48), batch_id: 'B3', sequence: 10, process_label: '钻孔', piece_id: null, machine_ref: m1, operator_ref: o1, start: '2026-10-12T09:45:00', end: '2026-10-12T10:15:00', occupied_segments: [] },
        ],
        projections: {
          baseline: { state: 'unavailable', baseline_plan: null, items: [] },
          calendar: { plan_ref: 'a'.repeat(48), time_scope: narrowScope, state: 'available', resources: [] },
          delivery_risks: { plan_ref: 'a'.repeat(48), scope: { source: 'production', kind: 'plan_workspace', plan_ref: 'a'.repeat(48), range_start: narrowScope.range_start, range_end: narrowScope.range_end }, state: 'available', summary: { closed_out_batch_count: 1, completed_actual_batch_count: 0 }, items: [] },
          occupancy: {
            plan_ref: 'a'.repeat(48), time_scope: narrowScope, state: 'available', issues: [],
            resources: [
              { resource_ref: m1, kind: 'machine', label: '机床 M1', has_overlap: true, available_hours: 8, available_occupied_hours: 1, utilization: 0.125, available_overlap_hours: 0.5, arranged_hours: 1.5, occupied_hours: 1, overlap_hours: 0.5, outside_available_hours: 0, issues: [], conflict_segments: [{ start: '2026-10-12T09:45:00', end: '2026-10-12T10:15:00', concurrent_operations: 2, task_refs: [t2, t3] }], task_refs: [t2, t3] },
              { resource_ref: m2, kind: 'machine', label: '机床 M2', has_overlap: false, available_hours: 8, available_occupied_hours: 1, utilization: 0.125, available_overlap_hours: 0, arranged_hours: 1, occupied_hours: 1, overlap_hours: 0, outside_available_hours: 0, issues: [], conflict_segments: [], task_refs: [t1] },
            ],
          },
        },
      };
      const baseTasks = MultiModel.prepareTasks(narrowData);
      assert.equal(baseTasks.resourceMembers, undefined, 'prepareTasks 不再按物理首段构造 resourceMembers');
      const combined = MultiModel.combinePrepared(baseTasks, MultiModel.prepareBaseline(narrowData, baseTasks), MultiModel.prepareOccupancy(narrowData, null));
      assert.deepEqual([t1, t2].map(ref => Array.from(combined.taskResources.get(ref), row => row.resource_ref)), [[m2], [m1]],
        '详情面板的资源总负荷按负荷投影：缩窗只覆盖 B1 第二段时只列 M2，不按安排行首段列 M1');
      const conflictTree = r4Hooks.render(() => MultiDetails.Conflicts({ data: narrowData, prepared: combined }), 'r9-narrow-conflicts');
      const conflictText = textOf(conflictTree);
      assert(conflictText.includes('B2 · 10 铣削') && conflictText.includes('B3 · 10 钻孔') && !conflictText.includes('B1 · 10 车削'), conflictText);
      const riskTableText = textOf(r4Hooks.render(() => MultiDetails.ProjectionTables({ data: narrowData, prepared: combined, tab: 'risk', page: 0, onTab() {}, onPage() {}, onBatch() {}, onResource: null, capacitySlice: {} }), 'r9-risk-header'));
      assert(riskTableText.includes('工序安排 / 完工时间') && !riskTableText.includes('工序安排 / 预计完工'), riskTableText);
      const disabledLoadTree = r4Hooks.render(() => MultiDetails.ProjectionTables({ data: narrowData, prepared: combined, tab: 'load', page: 0, onTab() {}, onPage() {}, onBatch() {}, onResource: null, capacitySlice: {} }), 'r9-load-disabled');
      const resBtn = find(disabledLoadTree, 'button', props => props.className === 'linkbtn');
      assert.equal(resBtn.disabled, true, '切窗过渡态传入 onResource=null 时资源定位按钮禁用');
      // R10 MINOR 4 前端：计划甘特冲突标红直读服务端 conflict_segments[*].task_refs，多段实占任务包络跨过同设备无关冲突段时不误标红。
      const groupedNarrow = MultiModel.groupPrepared(combined, 'machine');
      assert.equal(groupedNarrow.conflicts.has(t2), true);
      assert.equal(groupedNarrow.conflicts.has(t3), true);
      assert.equal(groupedNarrow.conflicts.has(t1), false, 'M1 冲突段 task_refs 仅含 B2/B3，包络覆盖该时段但已切到 M2 的 B1 绝不误标红');
      // BM-12 前端：段级冲突标红按所属资源 conflict_segments 半开区间交集判定；同工序无冲突设备/无冲突时段实占段不被连坐标红，batch 视图沿用任务级。
      {
        const segData = JSON.parse(JSON.stringify(narrowData));
        segData.tasks[0].occupied_segments = [
          { start: '2026-10-12T08:00:00', end: '2026-10-12T09:00:00', machine: { ref: m1, label: '机床 M1' }, operator: { ref: o1, label: '人员 O1' } },
          { start: '2026-10-12T09:00:00', end: '2026-10-12T10:00:00', machine: { ref: m2, label: '机床 M2' }, operator: { ref: o1, label: '人员 O1' } },
          { start: '2026-10-12T10:00:00', end: '2026-10-12T11:00:00', machine: { ref: m1, label: '机床 M1' }, operator: { ref: o1, label: '人员 O1' } },
        ];
        segData.projections.occupancy.resources[0].conflict_segments = [
          { start: '2026-10-12T08:30:00', end: '2026-10-12T09:00:00', concurrent_operations: 2, task_refs: [t1, t2] },
        ];
        segData.projections.occupancy.resources[0].task_refs = [t1, t2];
        const segTasks = MultiModel.prepareTasks(segData);
        const segCombined = MultiModel.combinePrepared(segTasks, MultiModel.prepareBaseline(segData, segTasks), MultiModel.prepareOccupancy(segData, null));
        const machineModel = MultiModel.layoutPrepared(MultiModel.selectPrepared(MultiModel.groupPrepared(segCombined, 'machine')), 800);
        assert.equal(machineModel.conflicts.has(t1), true, 'BM-12: 保留任务级 model.conflicts 兼容');
        assert.equal(MultiModel.hasConflict(machineModel, t1, 0), true, 'BM-12: M1 上与冲突段相交的第 1 段实占标红');
        assert.equal(MultiModel.hasConflict(machineModel, t1, 1), false, 'BM-12: M2 上无冲突的第 2 段实占不被连坐标红');
        assert.equal(MultiModel.hasConflict(machineModel, t1, 2), false, 'BM-12: M1 上半开边界 [10:00,11:00) 不与 [08:30,09:00) 相交的第 3 段不被连坐标红');
        const batchModel = MultiModel.layoutPrepared(MultiModel.selectPrepared(MultiModel.groupPrepared(segCombined, 'batch')), 800);
        assert.equal(MultiModel.hasConflict(batchModel, t1, null), true, 'BM-12: batch 视图无单资源归属时沿用任务级冲突判定');
      }
      // R10 MAJOR 2 前端：RunCandidateModel.resourceMatches 统一消费必有数组 occupied_machine_refs / occupied_operator_refs。
      const candModel = load(multiCtx, 'RunCandidateModel.js');
      const multiSegCandTask = { machine: { ref: m1 }, operator: { ref: o1 }, occupied_machine_refs: [m1, m2], occupied_operator_refs: [o1, 'a'.repeat(48)], occupied_segments: [] };
      assert.equal(candModel.resourceMatches(multiSegCandTask, { kind: 'machine', ref: m2 }), true, '多段实绩第 2 段设备钻取命中候选任务');
      assert.equal(candModel.resourceMatches(multiSegCandTask, { kind: 'operator', ref: 'a'.repeat(48) }), true, '多段实绩第 2 段人员钻取命中候选任务');
      assert.equal(candModel.resourceMatches(multiSegCandTask, { kind: 'machine', ref: 'f'.repeat(48) }), false);
      // R10 MAJOR 1 & MINOR 3 前端：TrialControls.Issues 展示 batch_id，TrialAdoptionControls / RunAdoptionControls 在无预检时上屏 409 error.conflicts 明细。
      {
        const ctrlStubs = {
          'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error-box', Field: 'field' },
          'WorkbenchFormat.js': { compactDateTime: String, number: String, percent: String, hours: String },
          'WorkbenchTerms.js': { handler: '经办人', download_started: String, actions: { query_result: '查询结果' } },
          'WorkbenchReferences.jsx': { WorkbenchError: 'wb-error', errorText: e => e.message },
          'WorkbenchControls.jsx': { Pager: 'pager' },
          'WorkbenchHandlerMemory.js': { useHint: () => '' },
          'TrialExport.js': {},
          'shared/network/transport.js': {},
        };
        const ctrlCtx = vm.createContext({ window: {}, React: r4Hooks.React, __wbStubs: ctrlStubs, Map, Array, Object, Number, Math });
        const TrialCtrl = load(ctrlCtx, 'TrialControls.jsx');
        const TrialAdoptCtrl = load(ctrlCtx, 'TrialAdoptionControls.jsx');
        const RunAdoptCtrl = load(ctrlCtx, 'RunAdoptionControls.jsx');
        const tA = 'a'.repeat(48), tB = 'b'.repeat(48);
        const issueText = r4Hooks.render(() => textOf(TrialCtrl.Issues({ rows: [
          { severity: 'blocker', batch_id: 'B-EXT-1', message: '合并外协周期分裂' },
          { severity: 'blocker', task_ref: tA, related_task_ref: tB, message: '设备时间重叠' },
          { severity: 'warning', message: '整批提示' },
        ], tasks: [
          { task_ref: tA, batch_id: 'B-1', sequence: 10, process_label: '车削', piece_id: null },
          { task_ref: tB, batch_id: 'B-2', sequence: 20, process_label: '铣削', piece_id: 'P1' },
        ], onSelect() {} })), 'r10-trial-issues');
        assert(issueText.includes('批次 B-EXT-1') && issueText.includes('整体') && issueText.includes('（关联：B-2 · 20 铣削（分件 P1））'), issueText);
        const trialConflictText = r4Hooks.render(() => textOf(TrialAdoptCtrl.Dialog({
          session: {
            result: null, preview: null, consent: false, disabled: false,
            error: { message: '正式计划已变化', conflicts: [{ batch_id: 'B-EXT-1', message: '合并外协周期分裂明细' }] },
            notice: '', busy: false, original: { scenario_ref: '1'.repeat(48), task_count: 1, baseline: { version: 1 } },
            draft: { reason: '正式采用试调', declared_operator: '计划员' }, close() {}, setConsent() {}, change() {}, inspect() {}, submit() {} },
          name: '试调方案', tasks: [],
        })), 'r10-trial-adopt-conflicts');
        assert(trialConflictText.includes('批次 B-EXT-1') && trialConflictText.includes('合并外协周期分裂明细'), trialConflictText);
        const runConflictText = r4Hooks.render(() => textOf(RunAdoptCtrl.Dialog({
          value: { candidate_ref: '2'.repeat(48), task_count: 1, baseline: { version: 1 } },
          result: null, preview: null,
          candidateDisplay: { label: '候选 A' }, draft: { reason: '正式采用候选', declared_operator: '计划员' }, consent: false, busy: false,
          error: { message: '排产时的正式计划已经变了', conflicts: [{ batch_id: 'B-EXT-2', message: '候选采用外协分裂明细' }] },
          canStart: true,
          onChange() {}, onConsent() {}, onClose() {}, onPreview() {}, onConfirm() {}, onNavigate() {},
        })), 'r10-run-adopt-conflicts');
        assert(runConflictText.includes('批次 B-EXT-2') && runConflictText.includes('候选采用外协分裂明细'), runConflictText);
      }
      // MINOR 10 前端：FieldContract.blocked 优先取定向 item.action === action 的阻断原因。
      const FieldC = mod(multiCtx, 'FieldContract.js');
      const closedReportCtx = { write_token: 'w'.repeat(32), capabilities: { correct: true, supplement: false }, blocked_reasons: [
        { code: 'other_note', message: '通用说明' },
        { code: 'nothing_to_supplement', action: 'supplement', message: '有效工时和备注均已填写，无需补齐' },
      ] };
      assert.equal(FieldC.blocked(closedReportCtx, 'correct'), '');
      assert.equal(FieldC.blocked(closedReportCtx, 'supplement'), '有效工时和备注均已填写，无需补齐');
      assert.equal(FieldC.blocked({ ...closedReportCtx, capabilities: { correct: false, supplement: false } }, 'correct'), '通用说明');
      // PlanWorkspace 切窗重读过渡态隔离：shown 为旧窗、result 为 null、loading 为 true 时不向 ProjectionTables 暴露可点击的跨窗 openResource。
      const navCalls = [];
      const wsRes = { data: narrowData, meta: { snapshot_ref: 's'.repeat(32) }, warnings: [] };
      let wsRead = { result: wsRes, shown: wsRes, loading: false, error: null, reload() {} };
      const wsStubs = {
        'PlanContract.js': { workspaceScope: (_, value) => value },
        'shared/session/query.js': { useQuery: () => wsRead },
        'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues' },
        'PlanCatalogUI.jsx': { Catalog: 'catalog', useCatalog: () => ({}) },
        'WorkbenchFormat.js': {
          compactRange: () => { throw new Error('PlanWorkspace must reuse rangeParts instead of calling compactRange again'); },
          rangeParts: (start, end) => ({ startExact: String(start), endExact: String(end), text: '范围', title: start + ' 至 ' + end }),
          dateTime: String,
        },
        'WorkbenchDatePickerModel.js': { factoryTime: value => value },
        'WorkbenchTerms.js': mod(multiCtx, 'WorkbenchTerms.js'),
        'FieldContract.js': FieldC,
        'PlanDetailsUI.jsx': { TaskDetail: 'task-detail', ProjectionTables: 'projection-tables', Conflicts: 'conflicts', Facts: 'facts' },
        'PlanGantt.jsx': { default: 'plan-gantt', PlanGantt: 'plan-gantt', PlanGanttSource: 'plan-source' },
        'PlanExportUI.jsx': 'plan-export',
        'WorkbenchPageContext.jsx': { useSnapshot() {} },
        'WorkbenchCaption.jsx': { useCaption() {} },
        'WorkbenchControls.jsx': { Pager: 'pager', EmptyState: 'empty' },
        'WorkbenchReferences.jsx': { WorkbenchReference: 'ref' },
      };
      const wsCtx = vm.createContext({ window: {}, __wbStubs: wsStubs, React: r4Hooks.React, Map, Set, Number, Date, Object });
      for (const name of ['shared/contract/kit.js', 'PointContract.js', 'PointGanttModel.js', 'GanttGraph.js', 'PlanGanttModel.js', 'shared/session/result-slice.js', 'PlanWorkspace.jsx']) load(wsCtx, name);
      const WsMod = mod(wsCtx, 'PlanWorkspace.jsx');
      const wsPage = planPage(wsCtx, WsMod);
      const wsProps = { view: 'analysis', initialContext: { plan_ref: 'a'.repeat(48), projection_tab: 'load' }, renderTrial: () => null, onNavigate: (v, c) => navCalls.push({ v, c }) };
      let wsTree = wsPage.render(wsProps);
      const readyOnResource = find(wsTree, 'projection-tables').onResource;
      assert.equal(typeof readyOnResource, 'function', '就绪状态下开放资源定位回调');
      // 负荷行点击传的是负荷投影里这一行（PlanDetailsUI.ProjectionTables）：跳转取它 task_refs 的第一道。
      const loadRow = ref => narrowData.projections.occupancy.resources.find(row => row.resource_ref === ref);
      readyOnResource(loadRow(m1));
      assert.equal(navCalls.length, 1); assert.equal(navCalls[0].c.selected_task_ref, t2, '资源定位准确选中窗口内首条真实占用任务 B2');
      assert.deepEqual([navCalls[0].c.resource_kind, navCalls[0].c.resource_ref], ['machine', m1], '负荷行跳转同时带上资源分组与资源');
      readyOnResource(loadRow(m2));
      assert.deepEqual([navCalls[1].c.selected_task_ref, navCalls[1].c.selected_task_side, navCalls[1].c.resource_kind, navCalls[1].c.resource_ref], [t1, 'current', 'machine', m2],
        '缩窗只覆盖 B1 第二段时，m2 负荷行指向 B1 并带上 m2');
      wsRead = { ...wsRead, result: null, loading: true };
      wsTree = wsPage.render(wsProps);
      assert.equal(find(wsTree, 'projection-tables').onResource, null, '切窗重读过渡态下关闭资源定位回调，杜绝旧窗成员配新窗 scope');
      wsPage.unmount();
      // 跳到甘特的新会话：带资源的任务焦点落到这道工序在该资源上的那一段；没有实占段的工序整道就在自己的资源上。
      wsRead = { result: wsRes, shown: wsRes, loading: false, error: null, reload() {} };
      const ganttSelection = context => {
        const page = planPage(wsCtx, WsMod), props = { view: 'gantt', initialContext: context, renderTrial: () => null, onNavigate() {} };
        page.render(props); page.flush(); const gantt = find(page.render(props), 'plan-gantt'); page.unmount();
        return [gantt.selected.task.task_ref, gantt.selected.segIndex, gantt.selected.locate, gantt.mode];
      };
      assert.deepEqual(ganttSelection(navCalls[1].c), [t1, 1, true, 'machine'], 'm2 负荷行跳转选中并定位 B1 的第二段');
      assert.deepEqual(ganttSelection(navCalls[0].c), [t2, null, true, 'machine'], '没有实占段的 B2 选中整道工序');
      // 计划定位的取值检查：资源分组只认设备或人员，资源编号按 48 位引用核对。
      const PlanNav = load(wsCtx, 'PlanNavigation.js');
      assert.strictEqual(PlanNav.accept(navCalls[1].c), navCalls[1].c);
      for (const bad of [{ resource_kind: 'batch' }, { resource_ref: 'short' }]) assert.throws(() => PlanNav.accept({ ...navCalls[1].c, ...bad }), /定位信息无效/);
    }
    // R8 MINOR 8 前端：决策对比交付指标不可比原因（delivery_basis_changed）优先在 deltaText 展示，且 Metric 不与资料说明重复渲染同一句。
    {
      const cmpStubs = {
        'RunCandidateAPI.js': {}, 'RunCandidateAnalysisAPI.js': {}, 'RunDecisionAPI.js': {},
        'RunCandidateControls.jsx': { ErrorBox: 'err', GenerationMetadata: 'meta', ScoringScope: 'scope' },
        'RunReasons.jsx': { Reasons: 'reasons' }, 'RunDecisionExport.jsx': { Export: 'export' },
        'RunCandidateModel.js': { number: String },
        'shared/network/transport.js': {}, 'ResourceControls.jsx': { Button: 'button', Modal: 'modal' }, 'shared/session/query.js': { useQuery: () => ({}) },
        'WorkbenchPageContext.jsx': { useSnapshot() {} }, 'WorkbenchCaption.jsx': { useCaption() {} },
        'WorkbenchDatePickerModel.js': { factoryTime: String }, 'RunPresentation.js': { elapsed: String },
        'RunDecisionRecommendation.jsx': { Panel: 'panel' }, 'RunDecisionProcess.jsx': {}, 'RunDecisionCompletion.jsx': {},
        'RunDecisionResources.jsx': {}, 'RunDecisionPreparation.jsx': {}, 'RunDecisionDetails.jsx': {}, 'RunCandidateAnalysis.jsx': {},
        'WorkbenchReferences.jsx': { WorkbenchReference: 'ref' },
      };
      const cmpCtx = vm.createContext({ window: {}, React: r4Hooks.React, __wbStubs: cmpStubs, Set, Object, Number, Math });
      for (const name of ['shared/contract/kit.js', 'WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'RunDecisionMetrics.jsx', 'RunDecisionComparison.jsx']) load(cmpCtx, name);
      const Metrics = mod(cmpCtx, 'RunDecisionMetrics.jsx');
      const def = { key: 'overdue_count', label: '超期批次', group: 'delivery', source: 'archived_delivery', unit: '批', precision: 0 };
      const delta = { state: 'different_coverage', value: null, direction: 'neutral', reason: { code: 'delivery_basis_changed', message: '交付依据或实绩时间不同' } };
      assert.equal(Metrics.deltaText(delta, def), '交付依据或实绩时间不同');
      assert.equal(Metrics.deltaText({ state: 'different_coverage', value: null, direction: 'neutral', reason: null }, def), '工序已排齐的批次不同');
      const metricNode = Metrics.Metric({ metric: { value: 1, state: 'complete', member_unit: 'batch', known_count: 2, total_count: 2, unknown_count: 0, known_subtotal: 1, reason: null }, definition: def, delta });
      const metricText = textOf(metricNode);
      assert.equal(metricText.split('交付依据或实绩时间不同').length - 1, 1, 'Metric 中 delta.reason.message 仅渲染一次，不与资料说明重复: ' + metricText);
      assert(!metricText.includes('资料说明'), '无其他原因时不渲染多余的资料说明折叠区: ' + metricText);
    }
    // ReportCatalog：正式执行复盘同票保持当前页、换新票当拍回第 1 页；普通报表首屏原条件点击范围/搜索触发单次无票刷新。
    {
      const catHooks = hooks(), catReads = [], catPlanRef = 'a'.repeat(48);
      let snapSeq = 0;
      const catStubs = {
        'ResourceControls.jsx': { Icon: 'icon', ErrorBox: 'error-box', Button: 'button', Pager: 'pager' },
        'ReportTable.jsx': { Table: 'report-table' },
        'shared/network/transport.js': {
          read: async (endpoint, input) => {
            catReads.push({ endpoint, input: { ...input } });
            const kind = endpoint.split('/').at(-1);
            const total = input.snapshot_ref === 'snap-2' ? 10 : 15;
            const size = input.size || 10, pages = Math.max(1, Math.ceil(total / size)), page = input.page || 1;
            if (page > pages) throw new Error('400 invalid_input');
            return {
              meta: { snapshot_ref: input.snapshot_ref || ('snap-' + kind + '-' + (++snapSeq)) },
              data: {
                topic: kind === 'official-review' ? 'delivery' : kind,
                columns: [{ key: 'batch_label', label: '批次' }],
                data_gaps: [],
                scope: { source: 'production', plan_ref: catPlanRef },
                page: { number: page, size, total, pages, sort: [{ field: 'batch_label', direction: 'asc' }] },
                rows: [],
              },
            };
          },
        },
      };
      const catCtx = vm.createContext({ window: {}, React: catHooks.React, __wbStubs: catStubs, AbortController, DOMException, JSON, Object, Array, Number });
      for (const name of ['shared/contract/kit.js', 'shared/session/query.js', 'WorkbenchTerms.js', 'ReportAPI.js', 'ReportControls.jsx', 'ReportCatalog.jsx']) load(catCtx, name);
      const CatControls = mod(catCtx, 'ReportControls.jsx'), CatMod = mod(catCtx, 'ReportCatalog.jsx');
      let catSnap = 'snap-1', catScope = { source: 'production', plan_ref: catPlanRef }, catTree;
      const settleCat = async () => {
        for (let i = 0; i < 4; i++) {
          catTree = catHooks.render(() => CatMod.default({ scope: catScope, snapshot: catSnap }), 'report-catalog');
          catHooks.flush(); await turns();
        }
        return catTree;
      };
      await settleCat();
      assert.equal(catReads.length, 1);
      assert.equal(catReads.at(-1).endpoint, '/api/workbench/v1/reports/overdue');
      find(catTree, 'select', props => props['aria-label'] === '其他报表').onChange({ target: { value: 'official-review' } });
      await settleCat();
      assert.equal(catReads.length, 2);
      assert.deepEqual(catReads.at(-1), {
        endpoint: '/api/workbench/v1/reports/official-review',
        input: { source: 'production', plan_ref: catPlanRef, page: 1, size: 10, snapshot_ref: 'snap-1', topic: 'delivery' },
      });
      assert.equal(find(catTree, 'report-table').data.topic, 'delivery');
      CatControls.Page(find(catTree, CatControls.Page)).props.onPage(2);
      await settleCat();
      assert.equal(catReads.length, 3);
      assert.deepEqual(catReads.at(-1), {
        endpoint: '/api/workbench/v1/reports/official-review',
        input: { source: 'production', plan_ref: catPlanRef, page: 2, size: 10, snapshot_ref: 'snap-1', topic: 'delivery' },
      });
      // 父报表仅翻页/排序仍返回同一 snapshot 时，子表保持第 2 页。
      catScope = { source: 'production', plan_ref: catPlanRef };
      await settleCat();
      assert.equal(catReads.length, 3, '同票不变时不重发，保持第 2 页');
      assert.equal(find(catTree, CatControls.Page).page.number, 2);
      catSnap = undefined;
      await settleCat();
      assert.equal(catReads.length, 3, '父报表刷新在途 snapshot=undefined 期间不抢发无票请求');
      assert.equal(find(catTree, CatControls.Page).busy, true);
      assert.equal(find(catTree, CatControls.Page).page.number, 1);
      // 父报表刷新产出新 snapshot（且新结果只有 1 页 10 条），子表立即以 page: 1 + 新 snapshot 请求成功。
      catSnap = 'snap-2';
      await settleCat();
      assert.equal(catReads.length, 4);
      assert.deepEqual(catReads.at(-1), {
        endpoint: '/api/workbench/v1/reports/official-review',
        input: { source: 'production', plan_ref: catPlanRef, page: 1, size: 10, snapshot_ref: 'snap-2', topic: 'delivery' },
      });
      assert.equal(find(catTree, 'error-box').error, null);
      // 普通报表（downtime）首屏未翻页未改筛选时点击「读取报表范围」或「搜索报表结果」，各发出 1 次不带旧 snapshot_ref 的新查询。
      find(catTree, 'select', props => props['aria-label'] === '其他报表').onChange({ target: { value: 'downtime' } });
      await settleCat();
      assert.equal(catReads.length, 5);
      assert.equal(catReads.at(-1).endpoint, '/api/workbench/v1/reports/downtime');
      find(catTree, CatControls.Button, props => props['aria-label'] === '读取报表范围').onClick();
      await settleCat();
      assert.equal(catReads.length, 6, 'downtime 首屏原条件点击读取报表范围发出 1 次新查询');
      assert.equal(catReads.at(-1).endpoint, '/api/workbench/v1/reports/downtime');
      assert.equal(catReads.at(-1).input.snapshot_ref, undefined);
      find(catTree, CatControls.Button, props => props['aria-label'] === '搜索报表结果').onClick();
      await settleCat();
      assert.equal(catReads.length, 7, 'downtime 首屏原条件点击搜索报表结果发出 1 次新查询');
      assert.equal(catReads.at(-1).endpoint, '/api/workbench/v1/reports/downtime');
      assert.equal(catReads.at(-1).input.snapshot_ref, undefined);
      catHooks.unmount();
    }
    r4Hooks.unmount();
  }
  console.log(JSON.stringify({ read_identity_and_cancellation: true, same_identity_reopen_loads: reopenLoads, error_retry_and_hidden_snapshot_loads: retryLoads, unmount_refresh_waiters_cancelled: outcomes.length, unstarted_refresh_loads: queuedLoads,
    baseline_reopen_reads: 1, baseline_refresh_and_identity_reads: baselineLoads,
    resource_related_save_requests: resourceRequests.map(value => ({ kind: value.kind, page: value.page, snapshot_ref: value.snapshot_ref || null })),
    resource_related_save_detail_reads: resourceDetails, overview_time_reads: overviewTimeReads, overview_bin_builds: binBuilds,
    overview_mounts: overviewMounts, overview_preparation_steps: overviewSteps,
    trial_filter_calls: trialFilters, trial_row_sorts: trialGanttContext.trialRowSorts, trial_resource_name_passes: trialNames, actual_deadline_visits: deadlineVisits,
    conflict_prepare_segment_reads: 1, conflict_current_page_member_checks: 20 * 2, conflict_two_page_member_checks: conflictMemberChecks,
    dashboard_picker_initial_labels: 2, dashboard_picker_scroll_zoom_extra_labels: 0, dashboard_picker_refreshed_labels: timelineLabels,
    trial_search_batch_set_rebuilds: 0, trial_search_membership_checks: 3,
    scroll_scans: scans, unrelated_scroll_refreshes: 0, context_updates: 60,
    trailing_history_writes: 1, immediate_navigation_and_history_restore: true, restoring_pagehide_preserved: true,
    forward_branch_plan_bound: true, history_help_chapters: true, dashboard_issue_scope_and_return: true, dashboard_late_request_isolated: true,
    dashboard_whole_run_preserves_highlight: true, plan_range_resets_analysis_page: true, stale_plan_page_clamped: true,
    same_plan_range_keeps_analysis_page: true, trial_task_opens_details: true, gantt_selection_keeps_details_closed: true,
    trial_edit_guard_preserved: true, metric_task_visits: reads }));
}
main().catch(error => { console.error(error); process.exitCode = 1; });
