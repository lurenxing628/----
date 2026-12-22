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

  // 外协登记列表：换筛选读取期间继续显示上一次列表并标忙（保留键固定），读回后换成新筛选的列表；页面快照只在主读落定（result）时写。
  const outsourcingHooks = hooks(), outsourcingReads = [], outsourcingSnapshots = [];
  const outsourcingContext = vm.createContext({ window: {}, React: outsourcingHooks.React, AbortController, DOMException, __wbStubs: {
    'OutsourcingContract.js': { read: (kind, q) => new Promise(resolve => outsourcingReads.push({ kind, q, resolve })), states: {} },
    'OutsourcingControls.jsx': { value: String, when: String, pieces: String, Pager: 'pager', Editor: 'editor', Target: 'target', Facts: 'facts' },
    'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues', EmptyState: 'empty' },
    'WorkbenchTerms.js': { data_as_of: String }, 'WorkbenchReferences.jsx': { WorkbenchReference: 'reference' },
    'WorkbenchPageContext.jsx': { useSnapshot: (value, ready) => outsourcingSnapshots.push(ready) } } });
  load(outsourcingContext, 'shared/session/query.js');
  stub(outsourcingContext, { 'shared/session/command-session.js': { useCommand: () => ({ phase: 'idle', busy: false, result: null, error: null, rejection: null, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, runRefresh: fn => fn(), clearRejection() {}, reset: () => true, abandon() {} }) } });
  const OutsourcingView = load(outsourcingContext, 'OutsourcingWorkspace.jsx');
  const outsourcingNodes = node => !node || typeof node !== 'object' || !node.props ? [] : [node, ...[].concat(node.props.children).flat(Infinity).flatMap(outsourcingNodes)];
  const receiptRefs = tree => outsourcingNodes(tree).filter(node => node.props['data-outsourcing-ref']).map(node => node.props['data-outsourcing-ref']);
  const receipts = refs => ({ meta: { snapshot_ref: 'receipts', as_of: '2026-10-12T08:00:00' }, data: { page: { number: 1, size: 10, total: refs.length, pages: 1 },
    items: refs.map(ref => ({ outsourcing_ref: ref, target: { kind: 'single', batch: { business_code: 'B1', label: '批次' }, operations: [{ business_code: 'OP1' }], supplier: { label: '供应商' } },
      overdue: false, awaiting_return: true, confirmedState: 'awaiting_confirmation', sent: null, planned: null, returned: null,
      returned_quantity: 0, last_arrival_at: null, target_quantity: 10, remaining_quantity: 10 })) } });
  const renderReceipts = () => { const tree = outsourcingHooks.render(() => OutsourcingView.Content({})); outsourcingHooks.flush(); return tree; };
  renderReceipts(); await turns(); assert.deepEqual(outsourcingSnapshots, [false], '列表首读落定前不写页面快照');
  outsourcingReads.shift().resolve(receipts(['r-all'])); await turns();
  let receiptTree = renderReceipts(); assert.deepEqual(receiptRefs(receiptTree), ['r-all']); assert.equal(outsourcingSnapshots.at(-1), true, '列表读回后写页面快照');
  outsourcingNodes(receiptTree).find(node => node.type === 'select' && node.props['aria-label'] === '外协登记筛选').props.onChange({ target: { value: 'awaiting' } });
  receiptTree = renderReceipts(); await turns(); assert.equal(outsourcingReads.at(-1).q.status, 'awaiting');
  assert.deepEqual(receiptRefs(receiptTree), ['r-all'], '换筛选读取期间继续显示上一次的列表');
  assert.equal(outsourcingNodes(receiptTree).find(node => node.props['data-sticky-head']).props['aria-busy'], true, '读取期间列表标忙');
  assert.equal(outsourcingSnapshots.at(-1), false, '换筛选重读期间屏上是上一次的列表，不写页面快照');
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
  const pageContent = {
    _left: 0, _top: 0, clientWidth: 1000, clientHeight: 600, scrollWidth: 1600, scrollHeight: 5000,
    get scrollLeft() { return this._left; },
    set scrollLeft(v) { this._left = Math.max(0, Math.min(v, this.scrollWidth - this.clientWidth)); },
    get scrollTop() { return this._top; },
    set scrollTop(v) { this._top = Math.max(0, Math.min(v, this.scrollHeight - this.clientHeight)); },
    getAttribute: name => (name === 'data-wb-scroll-key' ? 'page-content' : null),
  };
  const scrollPage = (left, top) => { pageContent.scrollLeft = left; pageContent.scrollTop = top; };
  const mainContent = { querySelectorAll: selector => (selector === '[data-wb-scroll-key]' ? [pageContent] : []) };
  let windowScrollCalls = 0;
  const location = { href: 'http://localhost/workbench?view=reports', origin: 'http://localhost', pathname: '/workbench' },
    savedScroll = { containers: { 'page-content': [0, 80] } },
    entries = [{ state: { workbench: { view: 'reports', key: 0, context: { selected: 'old' }, scroll: savedScroll } }, href: location.href }];
  const setLocation = href => { const url = new URL(href, location.origin); location.href = url.href; location.pathname = url.pathname; };
  const window = { scrollX: 0, scrollY: 0, scrollTo(x, y) { windowScrollCalls++; this.scrollX = x; this.scrollY = y; }, dispatchEvent(event) { (events.get(event.type) || []).forEach(fn => fn(event)); },
    addEventListener(name, fn) { if (!events.has(name)) events.set(name, []); events.get(name).push(fn); }, removeEventListener() {} };
  // 壳层滚动恢复只认在途读取探针（shared/session/query.js 的 hasPendingReads）；appReads.pending 由各段按需切换。
  const appReads = { pending: false };
  const appStubs = {
    'shared/session/query.js': { hasPendingReads: () => appReads.pending },
    'BatchAPI.js': { create: () => ({}) }, 'shared/runtime/theme.js': { get: () => ({}), subscribe: () => () => {} },
    'WorkbenchGuards.js': { hasDirty: () => false, confirmLeave: async () => true }, 'WorkbenchPageContext.jsx': { Provider: 'remember' }, 'WorkbenchCaption.jsx': { Provider: 'caption' },
    'WorkbenchShell.jsx': 'shell', 'SystemLive.jsx': 'system'
  };
  const history = { scrollRestoration: 'auto', get state() { return entries[index].state; },
    replaceState(state, _, href) { writes++; setLocation(href); entries[index] = { state, href: location.href }; },
    pushState(state, _, href) { entries.splice(++index); setLocation(href); entries.push({ state, href: location.href }); },
    go(delta) { index += delta; setLocation(entries[index].href); window.dispatchEvent({ type: 'popstate' }); } };
  const appDocument = { querySelector: selector => selector === '.main-content' ? mainContent : selector === '.page-content' ? pageContent : null, addEventListener(name, fn) { documentEvents.set(name, fn); }, removeEventListener() {} };
  const appContext = vm.createContext({ window, __wbStubs: appStubs, document: appDocument, history, location, React: appHooks.React, Event, sessionStorage: memoryStorage(),
    boot: { view: 'reports', titles: { reports: '报表', review: '复盘', field: '现场', fieldgantt: '实际甘特', trial: '试调', analysis: '方案', gantt: '计划', delay: '交付', batches: '批次', run: '排产' },
      view_aliases: { gantt: 'analysis', delay: 'analysis', review: 'reports' }, entry_url: '/workbench', trial_url: '/trial', navigation_rules: navigationRules }, root: { setAttribute() {} },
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
  WorkbenchNavigation.admit(ruleBoot, 'reports', { topic: 'records', selected: 'a'.repeat(48), selectedReport: 'b'.repeat(48) });
  assert.equal(WorkbenchNavigation.variant(ruleBoot, 'analysis', comparisonPage), 'candidate'); assert.equal(WorkbenchNavigation.variant(ruleBoot, 'analysis', catalogPage), 'history');
  assert.equal(WorkbenchNavigation.variant(ruleBoot, 'gantt', {}), 'plan'); assert.equal(WorkbenchNavigation.variant(ruleBoot, 'run', {}), 'preflight');
  for (const [view, context] of [['gantt', { plan_ref: 'd'.repeat(48), return_decision_context: comparisonPage }], ['analysis', { ...comparisonPage, return_recommendation_context: comparisonPage }],
    ['analysis', { run_ref: 'a'.repeat(48), return_history_context: { page: 2 } }], ['trial', { scenario_ref: 'c'.repeat(48), return_decision_history_context: { query: {} } }],
    ['review', { returnTo: { view: 'calib', context: {} } }], ['batches', { read_view: { scope: {}, source_context: { return_to: { view: 'run' } } }, focus: 'gaps' }],
    ['reports', { topic: 'records', selectedReport: 'b'.repeat(48) }], ['review', { selectedReport: 'b'.repeat(48) }],
    ['gantt', { plan_ref: 'd'.repeat(48), return_to: { view: 'analysis', context: { ...comparisonPage, return_decision_history_context: {} } } }],
    ['gantt', { plan_ref: 'd'.repeat(48), return_to: { view: 'missing' } }], ['gantt', { plan_ref: 'd'.repeat(48), return_to: { view: 'run', context: [] } }],
    ['gantt', { plan_ref: 'd'.repeat(48), selected_task_side: 'before' }], ['gantt', { plan_ref: 'd'.repeat(48), selected_batch_ref: 'e'.repeat(48), selected_task_ref: 'f'.repeat(48) }],
    ['process', { source: 'production', kind: 'part', read_view: {}, entity_ref: 'c'.repeat(48) }], ['dashboard', { source: 'production' }],
    ['run', { scope: { source: 'production', batch_refs: [] }, unknown: true }], ['run', { scope: { source: 'production', batch_refs: [] }, entity_ref: 'c'.repeat(48) }]])
    assert.throws(() => WorkbenchNavigation.admit(ruleBoot, view, context), invalidRestore, view + ' ' + Object.keys(context).join(','));
  // A8：正式、候选甘特（含返回链里的页面）的搜索词共用 200 字上限：200 字照常恢复，201 字按定位无效处理。
  const searchKit = mod(appContext, 'shared/contract/kit.js');
  assert.deepEqual([searchKit.SEARCH_MAX_LENGTH, ...['工'.repeat(200), '工'.repeat(201), 200].map(searchKit.isSearchText)], [200, true, false, false]);
  const planQuery = query => ({ plan_ref: 'd'.repeat(48), query }), candidateQuery = query => ({ run_ref: 'a'.repeat(48), candidate_ref: 'b'.repeat(48), query });
  const backQuery = query => ({ plan_ref: 'd'.repeat(48), return_to: { view: 'analysis', context: planQuery(query) } });
  for (const make of [planQuery, candidateQuery, backQuery]) {
    WorkbenchNavigation.admit(ruleBoot, 'gantt', make('a'.repeat(200)));
    assert.throws(() => WorkbenchNavigation.admit(ruleBoot, 'gantt', make('a'.repeat(201))), invalidRestore, 'A8: 201 字搜索词按定位无效处理');
  }
  const mainSource = source('shell/main.jsx'), importsEnd = mainSource.indexOf('const root ='), start = mainSource.indexOf('  function App() {'), end = mainSource.indexOf('  function mountWorkbench() {');
  const TestApp = load(appContext, 'shell/main.jsx', mainSource.slice(0, importsEnd) + 'function href(view) { return WorkbenchNavigation.href(boot, view); }\n' + mainSource.slice(start, end) + '\nexport default App;');
  const find = (node, type, matches = () => true) => { if (!node || !node.props) return null; if (node.type === type && matches(node.props)) return node.props; const children = node.type === 'expandable-frame' && typeof node.props.render === 'function' ? [node.props.render({ expanded: false, toggle() {} })] : node.props.children.flat(Infinity); for (const child of children) { const result = find(child, type, matches); if (result) return result; } return null; };
  const finishRestore = () => { while (animation.size) { const [id, fn] = animation.entries().next().value; animation.delete(id); fn(); } };
  const renderApp = (completeRestore = true) => { const node = appHooks.render(() => TestApp()); appHooks.flush(); if (completeRestore) finishRestore(); return node; };
  // 侧栏记忆在当前标签页的 sessionStorage；flushSave 跑完壳层节流的那次记忆写入。
  const sidebarKey = 'aps.workbench.sidebarPages.v1', sidebarPages = () => JSON.parse(appContext.sessionStorage.getItem(sidebarKey));
  const flushSave = () => { for (const [id, fn] of [...timers]) { timers.delete(id); fn(); } }, plain = value => JSON.parse(JSON.stringify(value));
  // 壳层收到的页面快照是 remember(context, publish)：useSnapshot 默认 publishSidebar=true，页面主读落定才发布侧栏。
  let appNode = renderApp(false), remember = find(appNode, 'remember').remember, publish = context => remember(context, true);
  publish({ selected: 'restoring-latest' }); window.dispatchEvent({ type: 'pagehide' });
  assert.equal(history.state.workbench.context.selected, 'restoring-latest'); assert.deepEqual(plain(history.state.workbench.scroll), savedScroll);
  finishRestore(); timers.values().next().value(); timers.clear(); writes = 0;
  for (let n = 0; n < 60; n++) publish({ selected: n });
  assert.equal(writes, 0); assert.equal(timers.size, 1);
  timers.values().next().value(); timers.clear(); assert.equal(writes, 1); assert.equal(history.state.workbench.context.selected, 59);
  publish({ selected: 60 }); await find(appNode, 'shell').navigate('field', {});
  assert.equal(sidebarPages().reports.context.selected, 60); assert.equal(timers.size, 0);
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
  await find(appNode, 'shell').navigate('trial', { scenario_ref: scenario }); appNode = renderApp();
  await find(appNode, 'shell').navigate('gantt', { plan_ref: planA }); appNode = renderApp();
  find(appNode, 'remember').remember({ plan_ref: planA, query: 'old-forward-entry' }); history.go(-1); appNode = renderApp();
  await find(appNode, 'shell').navigate('gantt', { plan_ref: planB }); renderApp();
  assert.equal(history.state.workbench.context.plan_ref, planB); assert.equal(history.state.workbench.context.query, undefined);
  history.replaceState({ ...history.state, trialAdoptionHistory: { scenario_ref: scenario, tab: 'invalid', status: 'bad', page: 0, size: 99 } }, '', location.href);
  assert.throws(() => TrialAdoptionHistoryState.restore(scenario), /查看状态恢复不了/);
  history.replaceState({ ...history.state, trialAdoptionHistory: { scenario_ref: scenario, tab: 'adoptions', status: 'unavailable', page: 1, size: 20 } }, '', location.href);
  assert.throws(() => TrialAdoptionHistoryState.restore(scenario), /查看状态恢复不了/);
  TrialAdoptionHistoryState.remember(scenario, { tab: 'adoptions', status: 'current', page: 2, size: 10 });
  assert.deepEqual({ ...TrialAdoptionHistoryState.restore(scenario) }, { scenario_ref: scenario, tab: 'adoptions', status: 'current', page: 2, size: 10 });
  // R8-A6: WorkbenchNavigation 单调 uid 隔离历史条目（含 Back 后同 key 新分支），失败内存态/写错/重启警告绝不跨条目串台。
  {
    await find(appNode, 'shell').navigate('trial', { scenario_ref: scenario }); appNode = renderApp();
    const uidE1 = history.state.workbench.uid, keyE1 = history.state.workbench.key, bootIdE1 = history.state.workbench.boot_id;
    assert(Number.isSafeInteger(uidE1) && uidE1 > 0, 'WorkbenchNavigation.navigate 必须写入正整数单调 uid');
    assert(typeof bootIdE1 === 'string' && bootIdE1.length > 0, 'WorkbenchNavigation.navigate 必须写入文档实例 boot_id');
    TrialAdoptionHistoryState.remember(scenario, { tab: 'delivery', status: 'all', page: 1, size: 20 });
    await find(appNode, 'shell').navigate('trial', { scenario_ref: scenario }); appNode = renderApp();
    const uidE2 = history.state.workbench.uid, keyE2 = history.state.workbench.key;
    assert(uidE2 > uidE1 && keyE2 === keyE1 + 1, '新条目获得严格递增 uid');
    const origReplace = history.replaceState;
    history.replaceState = () => { throw new Error('SecurityError'); };
    TrialAdoptionHistoryState.remember(scenario, { tab: 'adoptions', status: 'historical', page: 2, size: 10 });
    assert.equal(TrialAdoptionHistoryState.restore(scenario).status, 'historical');
    assert(TrialAdoptionHistoryState.readWriteError(scenario), 'E2 写失败记入 E2 写错表');
    history.replaceState = origReplace;
    // Back 回 E1：不得串入 E2 的内存态或写错
    history.go(-1); appNode = renderApp();
    assert.equal(history.state.workbench.uid, uidE1);
    assert.equal(TrialAdoptionHistoryState.restore(scenario).tab, 'delivery', 'Back 回 E1 保持 E1 自身页签，不串入 E2 失败内存态');
    assert.equal(TrialAdoptionHistoryState.restore(scenario).status, 'all', 'Back 回 E1 保持 E1 自身筛选');
    assert.equal(TrialAdoptionHistoryState.readWriteError(scenario), null, 'Back 回 E1 不串入 E2 写错');
    // 从 E1 再次 navigate 同 scenario_ref 形成同 key 新分支 E2'：uid 严格大于 uidE2，绝不复用 E2 的脏内存态
    await find(appNode, 'shell').navigate('trial', { scenario_ref: scenario }); appNode = renderApp();
    const uidE2Branch = history.state.workbench.uid;
    assert.equal(history.state.workbench.key, keyE2, 'Back 后新分支与旧 E2 共享同一 depth key');
    assert(uidE2Branch > uidE2, 'Back 后新分支必须分配新单调 uid，绝不复用旧 E2 uid');
    assert.equal(TrialAdoptionHistoryState.restore(scenario).status, 'all', '同 key 新分支不串入旧 E2 失败内存态');
    assert.equal(TrialAdoptionHistoryState.readWriteError(scenario), null, '同 key 新分支不串入旧 E2 写错');
    TrialAdoptionHistoryState.clear(scenario);
  }
  // R7-A4: WorkbenchNavigation.restore dispose 不误调 done，App navigate({ locateBoard: true }) 下发一次性 locateBoard 与 scrollRestored，且不向 history.state.context 塞未登记键。
  {
    let doneCount = 0;
    const disposePending = WorkbenchNavigation.restore({ scroll: { containers: { 'page-content': [0, 40] } } }, () => false, () => { doneCount++; });
    disposePending();
    finishRestore();
    assert.equal(doneCount, 0, 'WorkbenchNavigation.restore 的 dispose 清理绝不触发 done 回调');
    let wheelDone = 0;
    WorkbenchNavigation.restore({ scroll: { containers: { 'page-content': [0, 40] } } }, () => false, () => { wheelDone++; });
    window.dispatchEvent({ type: 'wheel' });
    assert.equal(wheelDone, 1, '用户交互中断滚动恢复触发一次 done 回调');
    const taskRef = 'c'.repeat(48);
    await find(appNode, 'shell').navigate('gantt', { plan_ref: planA, selected_task_ref: taskRef }, { locateBoard: true });
    appNode = renderApp(false);
    let pageProvider = find(appNode, 'remember');
    assert.equal(pageProvider.scrollRestored, false, '显式跨页定位在滚动恢复完成前 scrollRestored=false');
    assert.equal(pageProvider.locateBoard, true, '显式跨页定位（!resumed）下发 locateBoard=true');
    assert.deepEqual(Object.keys(history.state.workbench.context).sort(), ['plan_ref', 'selected_task_ref'], 'context 绝不塞入未登记的 locateBoard 键');
    finishRestore();
    appNode = renderApp(false);
    pageProvider = find(appNode, 'remember');
    assert.equal(pageProvider.scrollRestored, true, '滚动恢复完成后 scrollRestored 翻为 true');
    assert.equal(pageProvider.locateBoard, true, '消费前保持 locateBoard=true');
    pageProvider.consumeLocateBoard();
    appNode = renderApp(false);
    assert.equal(find(appNode, 'remember').locateBoard, false, 'consumeLocateBoard 一次性消费后 locateBoard 归 false');
    // 带所选工序跨页定位进来的条目锁住侧栏；用户在目录里主动固定这一版（页面调 unlockSidebar）、甘特读回后发布快照，侧栏记忆才有这一页。
    //   所选工序是 entry，侧栏记忆只留用户主动固定的计划。
    assert.equal(history.state.workbench.sidebar_locked, true, '跨页定位进入的条目锁住侧栏');
    find(appNode, 'remember').unlockSidebar();
    find(appNode, 'remember').remember({ plan_ref: planA, plan_pinned: true, selected_task_ref: taskRef }, true); flushSave();
    // 浏览器 Back / Forward 与侧栏 preferSaved: true 绝不误触发 locateBoard
    history.go(-1);
    appNode = renderApp(false);
    assert.equal(find(appNode, 'remember').locateBoard, false, 'popstate 恢复绝不触发 locateBoard');
    finishRestore();
    await find(appNode, 'shell').navigate('gantt', { plan_ref: planA, selected_task_ref: taskRef }, { preferSaved: true, locateBoard: true });
    appNode = renderApp(false);
    assert.equal(find(appNode, 'remember').locateBoard, false, 'preferSaved 命中已存页（resumed=true）绝不触发 locateBoard');
    assert.deepEqual(plain(history.state.workbench.context), { plan_ref: planA, plan_pinned: true }, 'preferSaved 回到侧栏记忆的普通态，不带回所选工序定位');
    finishRestore();
    // R8-A5 / B4.2：冷链接只在页面实际读取的变体里有具体定位目标时启动甘特定位。样本是后端 read_navigation 准入过的地址（见 Python 包装），
    //   这里按真实冷启动设置地址栏、boot.navigation 与空历史，由真实 WorkbenchNavigation.read 读出页面：先确认没有导航错误、确属冷进且读出的就是样本，再看 locateBoard。
    const coldSamples = JSON.parse(process.env.WORKBENCH_COLD_NAVIGATION), hostBoot = appContext.boot, hostReact = appContext.React;
    const hostState = history.state, hostHref = location.href;
    for (const [sample, expected] of [...coldSamples.locate.map(item => [item, true]), ...coldSamples.stay.map(item => [item, false])]) {
      const { view: coldView, context: coldContext } = sample.navigation, label = 'R8-A5 冷链接 ' + coldView + ' (' + Object.keys(coldContext).join(',') + ')';
      appContext.boot = { ...hostBoot, view: coldView, navigation: sample.navigation };
      history.replaceState(null, '', sample.url);
      const coldHooks = hooks(); appContext.React = coldHooks.React;
      const coldNode = coldHooks.render(() => TestApp());
      // 冷深链按跨页钻取对待：带 entry 定位（所选工序、批次、安排行）的样本一进来就锁侧栏；报表与复盘样本只带 keep 键，不锁。
      const coldLocked = !['reports', 'review'].includes(coldView);
      assert.deepEqual({ ...find(coldNode, 'shell').page },
        { view: coldView, context: coldContext, key: 0, entry_nav: new URL(sample.url, location.origin).searchParams.get('nav'),
          ...(coldLocked ? { sidebar_locked: true } : {}), resumed: false }, label + ' 无错冷进且读出样本');
      assert.equal(find(coldNode, 'remember').locateBoard, expected, label + ' locateBoard=' + expected);
    }
    appContext.boot = hostBoot; appContext.React = hostReact; history.replaceState(hostState, '', hostHref);
  }
  // R10 导航三寿命：当前历史条目（F5、后退、页内返回）完整保存 keep / pin / entry；侧栏记忆在本标签页 sessionStorage，只在页面
  //   主读落定、允许发布（publish）且条目没被侧栏锁住时写入声明过滤后的 keep + pin 子集，滚动只跟着没剔掉键的快照。
  //   跨页钻取进入的条目一进来就锁住侧栏，只有页面在用户操作里调 unlockSidebar 才解锁；没固定的外来版本永远不进侧栏记忆。
  //   走真实壳层与真实导航模块。
  {
    // 声明：侧栏键都在键表里，必带键、选变体的键、侧栏键依附的键都在侧栏里，侧栏子集能经 admit 准入并选中同一变体。
    for (const [view, rule] of Object.entries(navigationRules)) for (const row of rule.restore) {
      const kept = key => row.sidebar.includes(key), label = 'R10 声明 ' + view + ' ' + row.name;
      assert(row.sidebar.every(key => row.fields.includes(key)) && row.required.every(kept), label);
      assert(row.when === null || (row.when.has || Object.keys(row.when.is)).every(kept), label);
      assert(row.sidebar.every(key => !(key in row.requires) || row.requires[key].every(kept)) && Object.keys(row.sidebar_requires).every(kept), label);
    }
    appNode = renderApp();
    const shell = () => find(appNode, 'shell'), locate = () => find(appNode, 'remember'), publish = (context, allowed = true) => locate().remember(context, allowed);
    // F5：新文档里的壳层从当前历史条目读出页面（不挂监听，免得和测试里的壳层抢事件）。
    const reloadPage = () => { const reload = hooks(); appContext.React = reload.React; const node = reload.render(() => TestApp()); appContext.React = appHooks.React; return node; };
    const taskRef = 'c'.repeat(48), scope = { query: 'B1' };
    const drill = { plan_ref: planA, task_ref: taskRef, operation_ref: 'd'.repeat(48), scope, return_to: { view: 'gantt', context: { plan_ref: planA } } };
    appContext.sessionStorage.removeItem(sidebarKey);
    await shell().navigate('field', drill); appNode = renderApp();
    assert.equal(history.state.workbench.sidebar_locked, true, 'R10 跨页钻取进入的条目锁住侧栏');
    publish(drill, false); flushSave();
    assert(!('field' in (sidebarPages() || {})), 'R10 主读还没落定（publish=false）的快照只写当前历史条目，不写侧栏记忆');
    assert.deepEqual(plain(history.state.workbench.context), plain(drill));
    publish(drill); flushSave();
    assert(!('field' in (sidebarPages() || {})), 'R10 钻取条目读回后的被动发布不写侧栏记忆');
    locate().unlockSidebar();
    assert.equal(history.state.workbench.sidebar_locked, true, 'R10 unlockSidebar 只登记解锁意图：改键后的新读取落定前条目仍锁住');
    publish({ ...drill, table: { page: 12 } }); flushSave();
    assert.equal(history.state.workbench.sidebar_locked, true, 'R10 没固定的外来版本里翻页读回：意图了结，条目仍锁住');
    assert(!('field' in (sidebarPages() || {})), 'R10 没固定的外来版本：用户在钻取里翻页解锁后，定位出来的范围与表格页仍不进侧栏记忆');
    await shell().navigate('gantt', { plan_ref: planB }); appNode = renderApp();
    history.go(-1); appNode = renderApp();
    assert.deepEqual(plain(history.state.workbench.context), { ...plain(drill), table: { page: 12 } }, 'R10 后退回到钻取条目，版本、任务与返回链原样');
    assert.equal(history.state.workbench.sidebar_locked, true, 'R10 后退回到的条目重新锁住侧栏');
    assert.deepEqual(plain(find(reloadPage(), 'shell').page.context), { ...plain(drill), table: { page: 12 } }, 'R10 F5 照原样恢复钻取条目');
    const drillUid = history.state.workbench.uid;
    await shell().navigate('field'); appNode = renderApp();
    assert.deepEqual(plain(history.state.workbench.context), {}, 'R10 钻取态点同页侧栏回到普通态（本标签页还没有现场的侧栏记忆，就是空状态）');
    assert.equal(history.state.workbench.sidebar_locked, undefined, 'R10 从侧栏回到的普通态不上锁');
    const normalUid = history.state.workbench.uid;
    await shell().navigate('field'); appNode = renderApp();
    assert.equal(history.state.workbench.uid, normalUid, 'R10 普通态点同页侧栏没有动作');
    history.go(-1); appNode = renderApp();
    assert.equal(history.state.workbench.uid, drillUid);
    const pinned = { plan_ref: planA, plan_pinned: true, scope };
    publish({ plan_ref: planA, scope }); flushSave();
    assert(!('field' in (sidebarPages() || {})), 'R10 锁住的条目上快照值变了也不按值猜解锁');
    locate().unlockSidebar(); publish(pinned); flushSave();
    assert.deepEqual(sidebarPages().field.context, pinned, 'R10 用户在页内主动固定的版本（plan_pinned）解锁后随侧栏记忆保留');
    assert.equal(Array.isArray(sidebarPages().field.scroll.containers['page-content']), true, 'R10 快照没剔掉键时滚动位置随侧栏记忆记下');
    // 报表侧栏记忆投影保留 selectedReport（并剥除一次性 return_to）。
    const reportOpRef = '1'.repeat(48), reportRef = '2'.repeat(48);
    await shell().navigate('reports'); appNode = renderApp();
    publish({ topic: 'records', selected: reportOpRef, selectedReport: reportRef, return_to: { view: 'field' } }); flushSave();
    assert.deepEqual(sidebarPages().reports.context, { topic: 'records', selected: reportOpRef, selectedReport: reportRef }, 'R10 报表侧栏记忆保留 selectedReport 并剥除 return_to');
    await shell().navigate('gantt', { plan_ref: planB }); appNode = renderApp();
    await shell().navigate('field'); appNode = renderApp();
    assert.deepEqual(plain(history.state.workbench.context), pinned);
    assert.deepEqual(plain(history.state.workbench.scroll), sidebarPages().field.scroll, 'R10 侧栏回到普通态时恢复记下的滚动位置');
    // 一次性建单意图：页面打开新增窗后立即从当前条目和还没写入的快照里剥掉（F5 不再弹窗，之后的滚动保存也不写回），返回链留着，侧栏记忆不动。
    const intent = { create_part_ref: 'e'.repeat(48), return_to: { view: 'field' } };
    await shell().navigate('batches', intent); appNode = renderApp();
    publish(intent, false);
    locate().consumeEntry(['create_part_ref']);
    assert.deepEqual(plain(history.state.workbench.context), { return_to: { view: 'field' } }, 'R10 一次性建单意图立即从当前条目剥掉');
    documentEvents.get('scroll')(); flushSave();
    assert.deepEqual(plain(history.state.workbench.context), { return_to: { view: 'field' } }, 'R10 剥掉的意图不被之后的滚动保存写回');
    assert(!('batches' in sidebarPages()), 'R10 消费意图不写侧栏记忆');
    appContext.sessionStorage.failSet = new Error('QuotaExceededError');
    locate().unlockSidebar(); publish({ read_view: { scope: {} }, return_to: { view: 'field' } }); flushSave(); appNode = renderApp();
    assert.equal(shell().navigationError.message, 'QuotaExceededError', 'R10 侧栏记忆写不进时照常走导航错误出口，不吞错');
    appContext.sessionStorage.failSet = null;
  }
  // 簇 1（M1）：前进后退、页内返回与跨页钻取进入的条目（以及在它们上面按 F5）不把被动读回的状态倒灌进侧栏记忆；快照形状随首读变化
  //   也不解锁，只有用户在它上面主动改了侧栏记忆键（页面调 unlockSidebar）、读回后才发布新状态。计划中心三个页签共用一份侧栏记忆。
  {
    appNode = renderApp(); appContext.sessionStorage.removeItem(sidebarKey);
    const shell = () => find(appNode, 'shell'), locate = () => find(appNode, 'remember'), publish = (context, allowed = true) => locate().remember(context, allowed);
    const reloadPage = () => { const reload = hooks(); appContext.React = reload.React; const node = reload.render(() => TestApp()); appContext.React = appHooks.React; return node; };
    const A = { scope: { query: 'A' } }, B = { scope: { query: 'B' } }, C = { scope: { query: 'C' } };
    await shell().navigate('field', A); appNode = renderApp(); publish(A); flushSave();
    const entryA = history.state.workbench.uid;
    await shell().navigate('gantt', { plan_ref: planB }); appNode = renderApp();
    await shell().navigate('field'); appNode = renderApp(); publish(B); flushSave();
    assert.deepEqual(sidebarPages().field.context, B);
    await shell().navigate('gantt', { plan_ref: planB }); appNode = renderApp();
    history.go(-3); appNode = renderApp();
    assert.equal(history.state.workbench.uid, entryA);
    assert.equal(history.state.workbench.sidebar_locked, true, '后退回到的条目锁住侧栏');
    publish(A); flushSave(); window.dispatchEvent({ type: 'pagehide' });
    assert.deepEqual(sidebarPages().field.context, B, '后退回看 A、A 的读取落定后，侧栏记忆仍是 B');
    assert.equal(find(reloadPage(), 'shell').page.sidebar_locked, true, '在 A 上按 F5：锁随当前历史条目恢复');
    publish(A); flushSave();
    assert.deepEqual(sidebarPages().field.context, B, '在 A 上按 F5、A 读回后，侧栏记忆仍是 B');
    // 首读读回后才补齐的快照形状（读回的页码、换来的读快照票、按窗口宽度换算的可见时长）不是用户操作。
    publish({ ...A, table: { page: 1, size: 50 } }); flushSave();
    assert.deepEqual(sidebarPages().field.context, B, '被动首读改了快照形状，侧栏记忆仍是 B');
    assert.equal(history.state.workbench.sidebar_locked, true, '不按快照值的变化猜测用户改了筛选');
    locate().unlockSidebar();
    assert.equal(history.state.workbench.sidebar_locked, true, '用户在 A 上改筛选：页面调 unlockSidebar 只登记解锁意图，条目仍锁住');
    flushSave(); window.dispatchEvent({ type: 'pagehide' });
    assert.deepEqual(sidebarPages().field.context, B, '新读取落定前的滚动保存与离开写入：旧快照已撤销发布资格，A 不倒灌');
    assert.equal(find(reloadPage(), 'shell').page.sidebar_locked, true, '新读取落定前按 F5：条目仍锁住');
    publish({ ...A, table: { page: 1, size: 50 } }); flushSave();
    assert.deepEqual([history.state.workbench.sidebar_locked, sidebarPages().field.context], [true, B], '取消读取后同一状态再次落定不算改键：不解锁，这次落定了结解锁意图');
    // 意图已随同值落定了结：之后被动的写后读回（回到第 1 页、换了每页条数）不再消费它，不解锁，也不冲掉侧栏里较新的 B。
    publish({ ...A, table: { page: 1, size: 20 } }); flushSave();
    assert.deepEqual([history.state.workbench.sidebar_locked, sidebarPages().field.context], [true, B], '同值操作落定后被动写后读回第 1 页：条目仍锁住，侧栏记忆仍是 B');
    // 用户改成 C 是新的用户操作，重新登记解锁意图。
    locate().unlockSidebar(); publish(C, false); flushSave();
    assert.deepEqual([history.state.workbench.sidebar_locked, sidebarPages().field.context], [true, B], '改成 C、C 还没读回时条目仍锁住，侧栏记忆不动');
    const unlockWrites = writes;
    publish(C); flushSave();
    assert.deepEqual([history.state.workbench.sidebar_locked, plain(history.state.workbench.context), writes - unlockWrites], [undefined, C, 1], 'C 读回：新状态与解锁同一次写进当前条目');
    assert.deepEqual(sidebarPages().field.context, C, 'C 读回后侧栏记忆更新为 C');
    // 登记了解锁意图、新读取还没落定就前进后退离开又回来：回到的条目重新锁住，残留的意图作废，之后读回的状态不倒灌。
    await shell().navigate('gantt', { plan_ref: planB }); appNode = renderApp();
    history.go(-1); appNode = renderApp();
    locate().unlockSidebar(); history.go(1); appNode = renderApp(); history.go(-1); appNode = renderApp();
    publish({ scope: { query: 'D' } }); flushSave();
    assert.deepEqual([history.state.workbench.sidebar_locked, sidebarPages().field.context], [true, C], '前进后退回到的条目作废残留的解锁意图');
    // M1(a)：计划甘特带着外来版本、任务、返回链钻进现场，现场在钻取里读回（定位到第 12 页、范围清空）不冲掉用户原来的现场筛选。
    const completed = { scope: { state: 'complete' } };
    locate().unlockSidebar(); publish(completed); flushSave();
    assert.deepEqual(sidebarPages().field.context, completed);
    await shell().navigate('gantt', { plan_ref: planA }); appNode = renderApp();
    const fieldDrill = { plan_ref: planA, task_ref: 'c'.repeat(48), scope: {}, table: { page: 12 }, return_to: { view: 'gantt', context: { plan_ref: planA } } };
    await shell().navigate('field', fieldDrill); appNode = renderApp();
    publish(fieldDrill); flushSave(); window.dispatchEvent({ type: 'pagehide' });
    await shell().navigate('field'); appNode = renderApp();
    assert.deepEqual(plain(history.state.workbench.context), completed, '钻过现场后点侧栏「现场记录」仍回到用户原来的已完工筛选');
    // 计划中心：跨页带来的 plan_ref 是 entry，不进侧栏；用户在目录里主动点选（plan_pinned）才进侧栏；跟随最新正式计划写 follow_latest。
    //   选择排产方案、计划甘特、交付风险三个页签共用侧栏槽位 analysis。
    await shell().navigate('gantt', { plan_ref: planA }); appNode = renderApp();
    assert.equal(history.state.workbench.sidebar_locked, true, '带外来版本跨页进入计划甘特：锁住侧栏');
    locate().unlockSidebar(); publish({ plan_ref: planA, query: 'q' }); flushSave();
    assert(!('analysis' in sidebarPages()) && !('gantt' in sidebarPages()), '没固定的外来版本：用户在里面改搜索也不进侧栏记忆');
    locate().unlockSidebar(); publish({ plan_ref: planA, plan_pinned: true, query: 'q' }); flushSave();
    assert.deepEqual(sidebarPages().analysis.context, { plan_ref: planA, plan_pinned: true, query: 'q' }, '在计划甘特目录主动点选的版本记进计划中心共用槽位');
    assert(!('gantt' in sidebarPages()), '计划甘特不另占侧栏槽位');
    await shell().navigate('field'); appNode = renderApp();
    await shell().navigate('analysis'); appNode = renderApp();
    assert.deepEqual(plain(history.state.workbench.context), { plan_ref: planA, plan_pinned: true, query: 'q' }, '离开后点左侧「计划中心」回来，在计划甘特固定的版本与搜索完整保留');
    assert.deepEqual(plain(history.state.workbench.scroll), { containers: {} }, '换了页签不套用甘特页签记下的滚动位置');
    for (const projection_tab of ['load', 'calendar', 'risk']) {
      const version = { plan_ref: planA, plan_pinned: true, query: 'q' };
      publish({ ...version, projection_tab, projection_page: 1 }); flushSave();
      await shell().switchTab('delay'); appNode = renderApp();
      assert.deepEqual(plain(history.state.workbench.context), { ...version, projection_tab: 'risk', projection_page: 0 },
        '主动点交付风险从风险清单首页开始，保留所选版本与查询：' + projection_tab);
    }
    {
      const keyBefore = history.state.workbench.key;
      await shell().switchTab('delay'); appNode = renderApp();
      assert.equal(history.state.workbench.key, keyBefore, '已在风险清单首页时再点交付风险不重复推历史');
    }
    publish({ follow_latest: true }); flushSave();
    assert.deepEqual(sidebarPages().analysis.context, { follow_latest: true }, '交付风险页签跟随最新正式计划同样写共用槽位');
    assert(!('delay' in sidebarPages()), '交付风险不另占侧栏槽位');
    assert.throws(() => WorkbenchNavigation.admit(appContext.boot, 'gantt', { plan_pinned: true }), invalidRestore, 'plan_pinned 必须跟着 plan_ref');
    assert.throws(() => WorkbenchNavigation.admit(appContext.boot, 'gantt', { follow_latest: true, plan_ref: planA, plan_pinned: true }), invalidRestore);
    // 实际甘特单任务钻取：切换报工照常写当前历史条目（F5 精确恢复），侧栏记忆不收单任务钻取范围；清除单任务范围回到普通态后才记。
    const actual = report => ({ plan_ref: planA, task_ref: taskRefOf('a'), report_ref: report, scope: { task_ref: taskRefOf('a') } });
    function taskRefOf(ch) { return ch.repeat(48); }
    await shell().navigate('fieldgantt', actual('1'.repeat(48))); appNode = renderApp();
    publish(actual('1'.repeat(48)), false); flushSave();
    publish(actual('2'.repeat(48)), false); flushSave();
    assert.equal(history.state.workbench.context.report_ref, '2'.repeat(48), '单任务钻取态切到报工 B 写入当前历史条目');
    { const reload = hooks(); appContext.React = reload.React; assert.equal(find(reload.render(() => TestApp()), 'shell').page.context.report_ref, '2'.repeat(48), 'F5 精确恢复到报工 B'); appContext.React = appHooks.React; }
    locate().unlockSidebar(); publish(actual('3'.repeat(48))); flushSave();
    assert.equal(history.state.workbench.sidebar_locked, true, '单任务钻取里落定：意图了结，条目仍锁住');
    assert(!('fieldgantt' in sidebarPages()), '侧栏记忆不收单任务钻取范围（scope.task_ref），解锁后也一样');
    locate().unlockSidebar(); publish({ plan_ref: planA, scope: { query: 'B1' } }); flushSave();
    assert.deepEqual(sidebarPages().fieldgantt.context, { scope: { query: 'B1' } }, '清除单任务范围回到普通态后，查看范围照常记入侧栏');
    // 排产记录（计划中心的 history 变体，与计划中心共用侧栏槽位 analysis）：筛选 A 下打开一次排产，从侧栏回到排产记录改成 B，
    //   再后退到那次排产、点页内「排产记录」返回 A：返回进入的条目锁住侧栏，A 的被动首读（读回后快照形状变了）不倒灌，点侧栏仍回到 B。
    const runsA = { source: 'run_history', history_topic: 'run_catalog', history_query: { state: 'complete' } };
    const runsB = { source: 'run_history', history_topic: 'run_catalog', history_query: { state: 'failed' } };
    const openedRun = { run_ref: 'r'.repeat(48), return_to: { view: 'analysis', context: runsA } };
    await shell().navigate('analysis', runsA); appNode = renderApp(); locate().unlockSidebar(); publish(runsA); flushSave();
    assert.deepEqual(sidebarPages().analysis.context, runsA);
    await shell().navigate('run', openedRun); appNode = renderApp(); publish(openedRun); flushSave();
    assert.deepEqual(sidebarPages().analysis.context, runsA, '带返回链打开的那次排产不碰排产记录的侧栏记忆');
    await shell().navigate('analysis'); appNode = renderApp();
    assert.deepEqual(plain(history.state.workbench.context), runsA, '点侧栏「计划中心」回到排产记录 A');
    locate().unlockSidebar(); publish(runsB); flushSave();
    assert.deepEqual(sidebarPages().analysis.context, runsB);
    history.go(-1); appNode = renderApp();
    assert.equal(history.state.workbench.context.run_ref, 'r'.repeat(48));
    await shell().navigate('analysis', runsA, { returnBack: true }); appNode = renderApp();
    assert.equal(history.state.workbench.sidebar_locked, true, '页内「排产记录」返回进入的条目锁住侧栏');
    publish({ ...runsA, history_query: { state: 'complete', page: 1 } }); flushSave();
    assert.deepEqual(sidebarPages().analysis.context, runsB, '返回 A 后被动首读改了快照形状，侧栏记忆仍是 B');
    await shell().navigate('field'); appNode = renderApp();
    await shell().navigate('analysis'); appNode = renderApp();
    assert.deepEqual(plain(history.state.workbench.context), runsB, '之后点侧栏「计划中心」回到排产记录 B');
  }
  // 簇 2（M2）：返回滚动栈 return_scrolls 与返回链 return_to 同形——下钻逐层压入来源位置，同层带着同一个 return_to 切子签或往下转送
  //   原样继承，逐级返回与直接回根各取对应那层；页内返回像前进后退一样锁侧栏，不倒灌更新过的侧栏记忆；F5 后照常。
  {
    appNode = renderApp(); appContext.sessionStorage.removeItem(sidebarKey);
    const shell = () => find(appNode, 'shell'), publish = (context, allowed = true) => find(appNode, 'remember').remember(context, allowed);
    const reloadPage = () => { const reload = hooks(); appContext.React = reload.React; const node = reload.render(() => TestApp()); appContext.React = appHooks.React; return node; };
    const pageTop = scroll => (scroll && scroll.containers['page-content'] ? scroll.containers['page-content'][1] : 0);
    const tops = () => plain(history.state.workbench.return_scrolls).map(pageTop);
    const X = { scope: { query: 'X' } }, Y = { scope: { query: 'Y' } };
    await shell().navigate('field', X); appNode = renderApp(); publish(X); flushSave();
    scrollPage(0, 300);
    await shell().navigate('fieldgantt', { plan_ref: planA, return_to: { view: 'field', context: X } }); appNode = renderApp();
    assert.deepEqual(tops(), [300], '下钻一层压入来源条目离开时的滚动位置');
    assert.equal(pageContent.scrollTop, 0, '新下钻页面（scroll=TOP）把主滚动区复位到顶部');
    const drillContext = plain(history.state.workbench.context);
    scrollPage(0, 0);
    await shell().navigate('batches', { return_to: drillContext.return_to }); appNode = renderApp();
    assert.equal(shell().navigationError, null); assert.equal(history.state.workbench.view, 'batches');
    assert.deepEqual(tops(), [300], '同层带着同一个 return_to 往下转送时原样继承，不被中间页的位置覆盖');
    history.go(-1); appNode = renderApp();
    await shell().navigate('field'); appNode = renderApp(); publish(Y); flushSave();
    assert.deepEqual(sidebarPages().field.context, Y);
    history.go(-1); appNode = renderApp();
    assert.deepEqual(plain(history.state.workbench.context), drillContext);
    await shell().navigate('field', X); appNode = renderApp(false);
    assert.equal(shell().page.resumed, false, '页内返回仍是显式定位');
    assert.equal(pageTop(shell().page.scroll), 300, '页内返回恢复来源条目的滚动位置');
    assert.equal(history.state.workbench.sidebar_locked, true, '页内返回锁住侧栏');
    assert.equal(history.state.workbench.return_scrolls, undefined, '回到根入口后返回栈清空');
    finishRestore(); assert.equal(pageContent.scrollTop, 300);
    publish(X); flushSave();
    assert.deepEqual(sidebarPages().field.context, Y, '返回后的被动首读不覆盖更新过的侧栏记忆');
    // F5 后再点「返回」：返回栈随钻取条目保存在 history.state 里。
    history.go(-1); appNode = renderApp();
    { const reloaded = reloadPage(); await find(reloaded, 'shell').navigate('field', X); }
    assert.equal(pageTop(history.state.workbench.scroll), 300, 'F5 后页内返回仍恢复来源滚动');
    assert.equal(history.state.workbench.sidebar_locked, true);
    // 返回目标经页面规范化（上下文与 return_to 不再逐字相等）时，页面声明 returnBack。
    history.go(-1); appNode = renderApp();
    await shell().navigate('field', { scope: { query: 'X', page: 1 } }, { returnBack: true }); appNode = renderApp(false);
    assert.equal(pageTop(shell().page.scroll), 300, 'returnBack 声明的返回同样恢复来源滚动');
    finishRestore();
    // 三层嵌套返回链：现场 1500 → 实际甘特 400 → 批次 2600 → 试调。逐级返回各层取回自己的位置，第一层返回不覆盖上层坐标。
    const F = { scope: { query: 'F' } }, G = { plan_ref: planA, return_to: { view: 'field', context: F } };
    const Bt = { focus: 'gaps', return_to: { view: 'fieldgantt', context: G } }, T = { scenario_ref: '1'.repeat(48), return_to: { view: 'batches', context: Bt } };
    await shell().navigate('field', F); appNode = renderApp();
    scrollPage(0, 1500); await shell().navigate('fieldgantt', G); appNode = renderApp();
    scrollPage(0, 400); await shell().navigate('batches', Bt); appNode = renderApp();
    scrollPage(0, 2600); await shell().navigate('trial', T); appNode = renderApp();
    assert.deepEqual(tops(), [1500, 400, 2600], '三层下钻逐层压栈');
    const deepest = history.state.workbench.uid;
    scrollPage(0, 0);
    await shell().navigate('batches', Bt); appNode = renderApp(false);
    assert.equal(pageTop(shell().page.scroll), 2600, '逐级返回：批次页回到 2600'); assert.deepEqual(tops(), [1500, 400]);
    finishRestore(); scrollPage(0, 90);
    await shell().navigate('fieldgantt', G); appNode = renderApp(false);
    assert.equal(pageTop(shell().page.scroll), 400, '逐级返回：实际甘特回到 400，不被批次页离开时的 90 覆盖'); assert.deepEqual(tops(), [1500]);
    finishRestore();
    await shell().navigate('field', F); appNode = renderApp(false);
    assert.equal(pageTop(shell().page.scroll), 1500, '逐级返回到根入口回到 1500'); assert.equal(history.state.workbench.return_scrolls, undefined);
    finishRestore();
    history.go(-3); appNode = renderApp();
    assert.equal(history.state.workbench.uid, deepest);
    await shell().navigate('field', F); appNode = renderApp(false);
    assert.deepEqual([pageTop(shell().page.scroll), history.state.workbench.sidebar_locked], [1500, true], '从最深层带着根入口的状态直接回去：按严格祖先链认出页内返回，取栈底坐标并锁侧栏');
    finishRestore();
    history.go(-1); appNode = renderApp();
    assert.equal(history.state.workbench.uid, deepest);
    await shell().navigate('fieldgantt', G); appNode = renderApp(false);
    assert.deepEqual([pageTop(shell().page.scroll), tops(), history.state.workbench.sidebar_locked], [400, [1500], true], '跳过中间层回到祖先链上的实际甘特：取那一层的坐标并截断返回栈');
    finishRestore();
    // 冷深链：带嵌套返回链进入、没记下祖先位置的条目（这里去掉批次条目的返回栈模拟），下钻时先按顶部补齐祖先层再压入离开位置，
    //   返回栈深度始终与返回链一致：回到批次页取回离开时的 2600，再往上一层没有记下的位置从顶部开始。
    await shell().navigate('batches', Bt); appNode = renderApp(); finishRestore();
    const coldBatch = { ...history.state.workbench }; delete coldBatch.return_scrolls;
    history.replaceState({ ...history.state, workbench: coldBatch }, '', location.href);
    scrollPage(0, 2600); await shell().navigate('trial', T); appNode = renderApp();
    assert.deepEqual(tops(), [0, 0, 2600], '冷深链下钻：缺的祖先层按顶部补齐，离开位置落在离开页深度那一格');
    await shell().navigate('batches', Bt); appNode = renderApp(false);
    assert.equal(pageTop(shell().page.scroll), 2600, '冷深链下钻后返回：回到离开时的位置');
    finishRestore();
    await shell().navigate('field', F); appNode = renderApp(); finishRestore();
    // 同层切子签：选择排产方案（滚到 60）切到计划甘特，返回现场仍回到下钻前的 700。
    scrollPage(0, 700);
    const P = { plan_ref: planA, plan_pinned: true, return_to: { view: 'field', context: F } };
    await shell().navigate('analysis', P); appNode = renderApp();
    scrollPage(0, 60);
    await shell().navigate('gantt', P); appNode = renderApp();
    assert.deepEqual(tops(), [700], '同层切子签原样继承来源坐标，不被中间页的 60 覆盖');
    await shell().navigate('field', F); appNode = renderApp(false);
    assert.equal(pageTop(shell().page.scroll), 700, '切过子签后返回仍恢复来源坐标');
    finishRestore();
    assert.equal(windowScrollCalls, 0, '生产导航恢复绝不调用 window.scrollTo');

    // 旧滚动记忆兼容：外部存储读取边界（history.state / sessionStorage / return_scrolls）一次性迁移定型，
    // 完整覆盖首次无 scroll、旧高屏 windowTop>0 && containers['page-content']===[0,0]、非零容器优先三分支，且保持 resumed 判定与真实横向溢出恢复。
    const curKey = history.state.workbench.key;
    const freshEntry = { view: 'field', context: F, key: curKey };
    history.replaceState({ workbench: freshEntry }, '', location.href);
    const freshPage = WorkbenchNavigation.readPage(appContext.boot);
    assert.equal(freshPage.resumed, true, '历史里已有条目时 readPage 判定 resumed=true');
    assert.equal(freshPage.scroll, undefined, '首次无 scroll 的历史条目保持 scroll=undefined');
    const legacySaved = Object.freeze({
      view: 'field', context: F, key: curKey,
      scroll: Object.freeze({ windowTop: 420, windowLeft: 18, mainTop: 0, mainLeft: 0, containers: Object.freeze({ 'page-content': [0, 0] }) }),
    });
    history.replaceState({ workbench: legacySaved }, '', location.href);
    const migratedPage = WorkbenchNavigation.readPage(appContext.boot);
    assert.equal(migratedPage.resumed, true, '迁移旧快照不破坏 resumed 判定');
    assert.deepEqual(plain(migratedPage.scroll), { containers: { 'page-content': [18, 420] } }, '旧高屏 [0,0] 占位在 read 边界一次性迁移为新结构');
    assert.equal(WorkbenchNavigation.savedScroll(migratedPage, 'page-content'), true, 'savedScroll 直接消费已定型快照的 page-content');
    scrollPage(0, 0);
    WorkbenchNavigation.restore(migratedPage, () => false, () => {});
    finishRestore();
    assert.deepEqual([pageContent.scrollLeft, pageContent.scrollTop], [18, 420], '旧 history.state 横纵坐标在真实溢出容器内恢复到 .page-content');
    // 旧 sessionStorage 侧栏记忆在读取边界一次性迁移，且已有非零 page-content 时不被旧 windowTop 覆盖。
    const legacySidebar = sidebarPages() || {};
    legacySidebar.batches = { view: 'batches', context: {}, auxiliary: {}, scroll: { windowTop: 330, windowLeft: 12, mainTop: 0, mainLeft: 0, containers: { 'page-content': [0, 0] } } };
    legacySidebar.reports = { view: 'reports', context: {}, auxiliary: {}, scroll: { windowTop: 330, windowLeft: 12, mainTop: 0, mainLeft: 0, containers: { 'page-content': [0, 240] } } };
    appContext.sessionStorage.setItem(sidebarKey, JSON.stringify(legacySidebar));
    await shell().navigate('batches'); appNode = renderApp();
    assert.deepEqual(plain(history.state.workbench.scroll), { containers: { 'page-content': [12, 330] } }, '旧 sessionStorage 记忆一次性迁移并只产出新结构');
    assert.deepEqual([pageContent.scrollLeft, pageContent.scrollTop], [12, 330]);
    await shell().navigate('reports'); appNode = renderApp();
    assert.deepEqual(plain(history.state.workbench.scroll), { containers: { 'page-content': [0, 240] } }, '已有非零 page-content 时不被旧 windowTop 覆盖');
    // 旧 return_scrolls 在读取边界一次性迁移并只产出新结构。
    const legacyDrill = { plan_ref: planA, return_to: { view: 'field', context: F } };
    await shell().navigate('fieldgantt', legacyDrill); appNode = renderApp();
    history.replaceState({ ...history.state, workbench: { ...history.state.workbench, return_scrolls: [{ windowTop: 615, windowLeft: 24, mainTop: 0, mainLeft: 0, containers: { 'page-content': [0, 0] } }] } }, '', location.href);
    await shell().navigate('field', F); appNode = renderApp();
    assert.deepEqual(plain(history.state.workbench.scroll), { containers: { 'page-content': [24, 615] } }, '旧 return_scrolls 一次性迁移并只产出新结构');
    assert.deepEqual([pageContent.scrollLeft, pageContent.scrollTop], [24, 615]);
    assert.equal(windowScrollCalls, 0, '旧记忆迁移恢复同样绝不调用 window.scrollTo');
  }
  // F5 后新文档的条目 uid 从头编号：壳层页面身份带上文档实例 boot_id，与上一份文档留下的同号同视图条目不撞，新导航照常跑滚动恢复。
  {
    appNode = renderApp();
    await find(appNode, 'shell').navigate('field', { scope: { query: 'P' } }); appNode = renderApp();
    const ownEntry = history.state.workbench;
    // 把这一条目改成上一份文档留下的：boot_id 不同，uid 恰好是本文档下一次导航要发的号。
    history.replaceState({ ...history.state, workbench: { ...ownEntry, boot_id: 'previous-document', uid: ownEntry.uid + 1 } }, '', location.href);
    history.go(-1); appNode = renderApp(); history.go(1); appNode = renderApp();
    assert.equal(history.state.workbench.boot_id, 'previous-document');
    await find(appNode, 'shell').navigate('field', { scope: { query: 'Q' } }); renderApp(); appNode = renderApp();
    assert.deepEqual([history.state.workbench.uid, history.state.workbench.boot_id === ownEntry.boot_id], [ownEntry.uid + 1, true]);
    assert.equal(find(appNode, 'remember').scrollRestored, true, '与旧文档条目同号同视图的新条目照常完成滚动恢复');
  }
  // 试调选目标：新目标与解除侧栏锁同一次写进当前条目；新目标还没读通，快照不发布侧栏记忆。
  {
    appNode = renderApp(); appContext.sessionStorage.removeItem(sidebarKey);
    const trialBack = { view: 'field' };
    await find(appNode, 'shell').navigate('trial', { scenario_ref: scenario, return_to: trialBack }); appNode = renderApp();
    assert.equal(history.state.workbench.sidebar_locked, true, '带返回链进入的试调条目锁住侧栏');
    const byProps = (node, test) => { if (!node || !node.props) return null; if (test(node.props)) return node.props;
      for (const child of node.props.children.flat(Infinity)) { const result = byProps(child, test); if (result) return result; } return null; };
    const draftTarget = { draft_ref: 'd'.repeat(48), return_to: trialBack }, targetWrites = writes;
    byProps(appNode, props => typeof props.onTargetChange === 'function').onTargetChange(draftTarget);
    assert.deepEqual([plain(history.state.workbench.context), history.state.workbench.sidebar_locked, writes - targetWrites], [draftTarget, undefined, 1], '新目标与解锁同一次写入');
    flushSave();
    assert(!('trial' in (sidebarPages() || {})), '新目标还没读通：快照不发布');
    find(appNode, 'remember').remember(draftTarget, true); flushSave();
    assert.deepEqual(sidebarPages().trial.context, { draft_ref: 'd'.repeat(48) }, '试调页读通新目标后发布侧栏记忆');
  }
  // 簇 2（M3）：壳层把在途读取探针交给滚动恢复。后退回到记下了容器位置的条目，读取在途时那个容器还没挂进页面，
  //   滚动恢复一直等、页面不算恢复完；读取落定两帧后照常收口。
  {
    appNode = renderApp();
    await find(appNode, 'shell').navigate('reports', { topic: 'records' }); appNode = renderApp();
    await find(appNode, 'shell').navigate('field', {}); appNode = renderApp();
    const leftState = entries[index - 1].state;
    entries[index - 1] = { ...entries[index - 1], state: { ...leftState, workbench: { ...leftState.workbench,
      scroll: { containers: { 'report-primary-table': [0, 400] } } } } };
    const stepFrame = () => { const [id, fn] = animation.entries().next().value; animation.delete(id); fn(); };
    appReads.pending = true; history.go(-1); appNode = renderApp(false);
    for (let n = 0; n < 20; n++) stepFrame();
    appNode = renderApp(false);
    assert.equal(find(appNode, 'remember').scrollRestored, false, '读取在途：记下位置的容器还没挂载，滚动恢复继续等');
    appReads.pending = false; finishRestore(); appNode = renderApp(false);
    assert.equal(find(appNode, 'remember').scrollRestored, true, '读取落定后照常收口');
  }
  // 簇 2（M3）：滚动恢复只按在途读取探针判断页面是否读完。读取在途时，没到位的目标（内容暂时不够长、容器还没挂载）一律接着等，
  //   绝不按夹断位置结案；读取全部落定、可达范围连续两帧不变后，内容确实变短的按夹断位置就绪，落定两帧后仍没挂载的容器
  //   （空结果、读取失败、折叠的区块）按本轮不渲染处理，不傻等 3 秒。页面上的 aria-busy 与 DOM 规模不参与判断。
  {
    let reading = true, mounted = [];
    const pane = (key, maxLeft, maxTop) => { const node = { key, clientWidth: 100, clientHeight: 100, scrollWidth: 100 + maxLeft, scrollHeight: 100 + maxTop, left: 0, top: 0,
      getAttribute: () => key, get scrollLeft() { return this.left; }, set scrollLeft(v) { this.left = Math.max(0, Math.min(v, this.scrollWidth - this.clientWidth)); },
      get scrollTop() { return this.top; }, set scrollTop(v) { this.top = Math.max(0, Math.min(v, this.scrollHeight - this.clientHeight)); } }; return node; };
    const main = { scrollLeft: 0, scrollTop: 0, scrollWidth: 0, scrollHeight: 0, clientWidth: 0, clientHeight: 0, querySelectorAll: () => mounted };
    const hostQuery = appDocument.querySelector; appDocument.querySelector = selector => selector === '.main-content' ? main : null;
    const step = () => { const [id, fn] = animation.entries().next().value; animation.delete(id); fn(); };
    const run = (containers, done) => WorkbenchNavigation.restore({ scroll: { containers } }, () => reading, done);
    let finished = 0;
    run({ 'report-primary-table': [512, 220] }, () => { finished++; });
    for (let n = 0; n < 20; n++) step();
    assert.equal(finished, 0, '主表还没挂载、读取在途：继续等');
    const table = pane('report-primary-table', 2000, 2000); mounted = [table]; reading = false;
    step();
    assert.equal(finished, 1, '主表挂载后当帧恢复到记下的位置');
    assert.deepEqual([table.scrollLeft, table.scrollTop], [512, 220]);
    // 父读取已落定、子读取（没标 aria-busy 的明细）还在读：表格暂时只有 100 高，读取在途期间不按夹断位置结案。
    finished = 0; reading = true; const growing = pane('report-primary-table', 512, 100); mounted = [growing];
    run({ 'report-primary-table': [512, 220] }, () => { finished++; });
    for (let n = 0; n < 20; n++) step();
    assert.equal(finished, 0, '读取在途：内容暂时不够长，不按夹断位置结案');
    growing.scrollHeight = 100 + 400; reading = false; step();
    assert.equal(finished, 1, '子读取落定、内容长够后当帧恢复到记下的位置');
    assert.deepEqual([growing.scrollLeft, growing.scrollTop], [512, 220]);
    finished = 0; const short = pane('report-primary-table', 512, 100); mounted = [short];
    run({ 'report-primary-table': [512, 220] }, () => { finished++; });
    step(); step(); assert.equal(finished, 0); step();
    assert.equal(finished, 1, '读取已落定、内容确实变短：可达范围连续两帧不变后按夹断位置就绪');
    assert.deepEqual([short.scrollLeft, short.scrollTop], [512, 100]);
    // 读取在途期间可达范围的稳定帧不累计：在途时攒下再多帧也不算数，读取落定后仍要连续两帧不变才按夹断位置结案。
    finished = 0; reading = true; const waitingShort = pane('report-primary-table', 512, 100); mounted = [waitingShort];
    run({ 'report-primary-table': [512, 220] }, () => { finished++; });
    for (let n = 0; n < 20; n++) step();
    reading = false; step();
    assert.equal(finished, 0, '读取刚落定：在途期间的帧不算稳定帧，内容可能还在变');
    step();
    assert.equal(finished, 1, '落定后可达范围连续两帧不变，按夹断位置就绪');
    finished = 0; mounted = []; reading = true;
    run({ 'decision-completion-batches': [0, 400] }, () => { finished++; });
    for (let n = 0; n < 20; n++) step();
    assert.equal(finished, 0, '读取在途时不认定容器这一轮不渲染');
    reading = false; step();
    assert.equal(finished, 0, '读取刚落定一帧，容器可能下一次提交才挂载');
    step();
    assert.equal(finished, 1, '读取落定两帧后仍没挂载的容器按本轮不渲染处理（时钟没走，不是 3 秒兜底）');
    appDocument.querySelector = hostQuery;
  }
  // 簇 2（M3）：在途读取探针 hasPendingReads 由查询层与传输层结构化交出。已挂载、正在读的 useQuery 与按需分片在提交时同步登记；
  //   父读取落定、依附它的子读取开始读发生在同一次提交里，中间没有空档；不经 useQuery 的读取请求在传输层还没返回时也算在途。
  {
    const h = hooks();
    const readsContext = vm.createContext({ React: h.React, AbortController, DOMException, URL, Response, location: { origin: 'http://localhost' }, setTimeout, clearTimeout });
    for (const name of ['shared/contract/kit.js', 'shared/network/read-arrival.js', 'shared/network/transport.js', 'shared/session/query.js', 'shared/session/result-slice.js']) load(readsContext, name);
    const Query = mod(readsContext, 'shared/session/query.js'), Slice = mod(readsContext, 'shared/session/result-slice.js'), Transport = mod(readsContext, 'shared/network/transport.js');
    const deferred = () => { let resolve; const promise = new Promise(done => { resolve = done; }); return { promise, resolve }; };
    const settle = async () => { for (let n = 0; n < 6; n++) await Promise.resolve(); };
    const parentRead = deferred(), childRead = deferred(), sliceRead = deferred();
    let parent, child, slice, sliceWanted = false;
    const renderReads = () => {
      parent = h.render(() => Query.useQuery(() => parentRead.promise, ['plan']), 'parent');
      // 子读取依附父结果的读快照票，父读回才启用，自己不标 aria-busy（与现场详情、值班台详情、决策明细同形）。
      child = h.render(() => Query.useQuery(() => childRead.promise, [parent.result && parent.result.ticket], { enabled: parent.result !== null }), 'child');
      slice = h.render(() => Slice.useResultSlice(parent, { when: () => sliceWanted, load: () => sliceRead.promise }), 'slice');
      h.flush();
    };
    assert.equal(Query.hasPendingReads(), false, '没有挂载中的读取');
    renderReads();
    assert.equal(Query.hasPendingReads(), true, '父读取在途');
    parentRead.resolve({ ticket: 't1' }); await settle();
    assert.equal(Query.hasPendingReads(), true, '父读取的结果已到、还没提交：仍算在途');
    renderReads();
    assert.deepEqual([parent.loading, parent.result.ticket, child.loading], [false, 't1', true]);
    assert.equal(Query.hasPendingReads(), true, '父读取落定与子读取开始读在同一次提交里交接：子读取已登记，没有空档');
    childRead.resolve({ rows: [] }); await settle(); renderReads();
    assert.equal(Query.hasPendingReads(), false, '父子读取都落定后才算读完');
    sliceWanted = true; renderReads();
    assert.equal(Query.hasPendingReads(), true, '按需分片开始读：算在途');
    sliceRead.resolve({ edges: [] }); await settle(); renderReads();
    assert.deepEqual([slice.loading, Query.hasPendingReads()], [false, false], '按需分片读回后撤销登记');
    // 按需分片读到一半不再需要（收起区块）：在途读取被取消，loading 与在途登记同步回落、不记错误，壳层滚动恢复不被它挂住；
    //   之后再需要时照常重读。
    let folded, foldedWanted = true; const foldedSignals = [], foldedReads = [deferred(), deferred()];
    const renderFolded = () => { folded = h.render(() => Slice.useResultSlice(parent, { when: () => foldedWanted, load: signal => { foldedSignals.push(signal); return foldedReads[foldedSignals.length - 1].promise; } }), 'folded'); h.flush(); };
    renderFolded(); await settle(); renderFolded();
    assert.deepEqual([foldedSignals.length, folded.loading, Query.hasPendingReads()], [1, true, true], '分片读取在途');
    // 收起的那一次渲染提交里就撤销在途登记、loading 回落，不等取消后的第二次重渲染。
    foldedWanted = false; renderFolded();
    assert.deepEqual([foldedSignals[0].aborted, folded.loading, folded.error, Query.hasPendingReads()], [true, false, null, false], '不再需要：同一次提交里取消在途读取，加载态与在途登记同步结束');
    foldedWanted = true; renderFolded(); foldedReads[1].resolve({ edges: [1] }); await settle(); renderFolded();
    assert.deepEqual([foldedSignals.length, folded.value, Query.hasPendingReads()], [2, { edges: [1] }, false], '再需要时照常重读');
    // 分片读取自己以 AbortError 结束（被更新的筛选顶替）：同样结束加载、不记错误、撤销登记，不自动重读；request() 重试。
    let superseded; const supersededLoads = [];
    const renderSuperseded = () => { superseded = h.render(() => Slice.useResultSlice(parent, { when: () => true, load: () => { supersededLoads.push(1);
      return supersededLoads.length === 1 ? Promise.reject(new DOMException('筛选条件已更新，前一次读取已取消。', 'AbortError')) : Promise.resolve({ edges: [2] }); } }), 'superseded'); h.flush(); };
    renderSuperseded(); await settle(); renderSuperseded(); renderSuperseded();
    assert.deepEqual([superseded.loading, superseded.error, supersededLoads.length, Query.hasPendingReads()], [false, null, 1, false], '读取被顶替：结束加载、撤销登记，不自动重读');
    superseded.request(); renderSuperseded(); await settle(); renderSuperseded();
    assert.deepEqual([supersededLoads.length, superseded.value, Query.hasPendingReads()], [2, { edges: [2] }, false], 'request() 重试后读回');
    h.unmount();
    let answer;
    readsContext.fetch = () => new Promise(resolve => { answer = resolve; });
    const pendingRead = Transport.read('/api/workbench/v1/plan', {});
    assert.equal(Query.hasPendingReads(), true, '传输层还没返回的读取请求算在途');
    answer(json(envelope({ ok: 1 }))); await pendingRead;
    assert.equal(Query.hasPendingReads(), false, '读取请求返回后撤销');
  }
  // R10 #5：F5 重载后新文档的首个条目与旧文档同深度、uid 也从 1 起。两份文档各自加载真实 WorkbenchNavigation、调 navigate 生成条目，
  //   各带自己生成的 boot_id，再送进同一份 TrialAdoptionHistoryState：旧文档条目的失败内存态与写错不串到新文档的同号条目上。
  {
    const documentEntry = () => {
      const documentHistory = { state: null, replaceState(state) { this.state = state; }, pushState(state) { this.state = state; } };
      const documentContext = vm.createContext({ window: {}, URL, history: documentHistory, location: { href: 'http://localhost/workbench?view=reports', origin: 'http://localhost', pathname: '/workbench' } });
      return load(documentContext, 'WorkbenchNavigation.js').navigate(appContext.boot, { view: 'reports', context: {}, key: 0 }, 'trial', { scenario_ref: scenario });
    };
    const beforeReload = documentEntry(), afterReload = documentEntry();
    assert.deepEqual([beforeReload.uid, afterReload.uid, beforeReload.key, afterReload.key], [1, 1, 1, 1], '两份文档的首个导航条目同深度、uid 都从 1 起');
    assert.notEqual(beforeReload.boot_id, afterReload.boot_id, '两份文档各自生成 boot_id');
    const shellState = history.state, showEntry = entry => history.replaceState({ workbench: entry }, '', location.href);
    showEntry(beforeReload);
    const origReplace = history.replaceState;
    history.replaceState = () => { throw new Error('SecurityError'); };
    TrialAdoptionHistoryState.remember(scenario, { tab: 'adoptions', status: 'historical', page: 2, size: 10 });
    history.replaceState = origReplace;
    assert.equal(TrialAdoptionHistoryState.restore(scenario).status, 'historical');
    assert(TrialAdoptionHistoryState.readWriteError(scenario), '重载前条目的写失败记在它自己的 boot_id 槽位');
    showEntry(afterReload);
    assert.equal(TrialAdoptionHistoryState.readTabEntry(scenario), null, '重载后同号条目不串入重载前的失败内存态');
    assert.equal(TrialAdoptionHistoryState.readWriteError(scenario), null, '重载后同号条目不串入重载前的写错');
    showEntry(beforeReload); TrialAdoptionHistoryState.clear(scenario);
    history.replaceState(shellState, '', location.href);
  }
  {
    const tahHooks = hooks(), tahReads = [], tahNavigations = [];
    let failHistoryReplace = false, tahHeld = null;
    const tahHistory = { state: { trialAdoptionHistory: { scenario_ref: scenario, tab: 'adoptions', status: 'all', page: 1, size: 20 } },
      replaceState(state) { if (failHistoryReplace) throw new Error('SecurityError'); this.state = state; } };
    const tahItem = { receipt_ref: 'c'.repeat(32), request_key: 'r'.repeat(32), committed_at_utc: '2026-10-12T00:00:00Z',
      committed_plan: { plan_ref: planA, version: 3, row_count: 12 }, current_state: 'current',
      adoption: { application_operator: '班长甲', declared_operator: '计划员乙', reason: '试调确认采用', adopted_at: '2026-10-12T08:00:00' } };
    const tahSource = { scenario_ref: scenario, draft_ref: 'd'.repeat(48), base: { plan_ref: planB }, direct_source_name: null, base_identity: { plan_ref: planB, version: 2, kind: 'official', is_current_official: false, display_name: '正式采用方案' },
      baseline: { plan_ref: null, version: null }, saved_by: '班长甲', saved_at: '2026-10-12T07:50:00', save_request_key: 'k'.repeat(32) };
    const tahStubs = { 'resource-contract.js': {}, 'TrialContract.js': trialContractStub,
      'TrialAdoptionHistoryAPI.js': { states: ['all', 'current', 'historical'], read: async (_ref, q) => { tahReads.push(q); if (tahHeld) await tahHeld; return { meta: { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-12T08:00:00' }, data: { total_adoptions: 1, source: tahSource, items: [tahItem], page: { number: q.page, size: q.size, total: 1, pages: 1 } } }; } },
      'TrialControls.jsx': { Button: 'button', ErrorBox: 'error', Pager: 'pager', timeLabel: String },
      'WorkbenchTerms.js': { current_official: '当前正式计划', historical_official: '历史正式计划', trial_source_label: id => id.kind === 'official' ? id.display_name + ' · v' + id.version : id.display_name },
      'WorkbenchFormat.js': { instant: String, dateTime: String }, 'WorkbenchReferences.jsx': { default: 'reference', WorkbenchReference: 'reference' } };
    const tahContext = vm.createContext({ window: {}, __wbStubs: tahStubs, React: tahHooks.React, history: tahHistory, location: { href: 'http://localhost/trial' }, AbortController, DOMException });
    load(tahContext, 'shared/session/query.js'); load(tahContext, 'TrialAdoptionHistoryState.js'); const TrialAdoptionHistory = load(tahContext, 'TrialAdoptionHistory.jsx');
    const settleTah = async () => { let tree; for (let i = 0; i < 4; i++) { tree = tahHooks.render(() => { const el = TrialAdoptionHistory({ data: { scenario_ref: scenario }, onNavigate: async (...args) => { tahNavigations.push(args); } }); return el.type(el.props); }); tahHooks.flush(); await turns(); } return tree; };
    let tahTree = await settleTah();
    assert.equal(tahReads.length, 1);
    const statusSelect = find(tahTree, 'select', props => props['aria-label'] === '采用状态');
    assert.deepEqual(statusSelect.children.flat(Infinity).map(opt => opt.props.value), ['all', 'current', 'historical']);
    const viewPlanBtn = find(tahTree, 'button', props => props.children.includes('查看正式计划'));
    assert(viewPlanBtn && !viewPlanBtn.disabled, '读取落定后「查看正式计划」可点');
    // 直达试调网址（history.state 为空，没有工作台导航条目）时，「查看正式计划」照样经试调页的导航打开正式计划，不报错。
    tahHistory.state = null;
    await viewPlanBtn.onClick();
    tahTree = await settleTah();
    assert.deepEqual(JSON.parse(JSON.stringify(tahNavigations)), [['gantt', { plan_ref: planA }]], '「查看正式计划」把采用写入的正式计划交给试调页导航');
    assert.equal(find(tahTree, 'error', props => props.error), null, '直达网址下打开正式计划不出错误提示');
    failHistoryReplace = true;
    find(tahTree, 'select', props => props['aria-label'] === '采用状态').onChange({ target: { value: 'current' } });
    tahTree = await settleTah();
    assert.equal(tahReads.length, 2, 'A history.replaceState failure warns about restore limits without blocking query update and refresh');
    assert.equal(tahReads.at(-1).status, 'current');
    failHistoryReplace = false;
    // 同一采用状态原地重读时列表照旧显示上一页（shown），但「查看正式计划」只认本次读取结果（result）：读取中禁用，落定后恢复。
    let releaseTah; tahHeld = new Promise(resolve => { releaseTah = resolve; });
    find(tahTree, 'button', props => props['aria-label'] === '刷新采用记录').onClick();
    tahTree = await settleTah();
    assert.equal(tahReads.length, 3);
    const pendingViewPlan = find(tahTree, 'button', props => props.children.includes('查看正式计划'));
    assert(pendingViewPlan, '重读进行中列表仍显示上一页');
    assert.equal(pendingViewPlan.disabled, true, '重读进行中「查看正式计划」禁用');
    tahHeld = null; releaseTah(); tahTree = await settleTah();
    assert.equal(find(tahTree, 'button', props => props.children.includes('查看正式计划')).disabled, false, '重读落定后「查看正式计划」恢复可点');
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
    const ref = located ? parts.at(-1) : null;
    const answer = envelope({ scope: currentScope, rows: rowRefs.map(value => currentScope.view === 'entities' ? masterEntity(value, rowDomain) : masterListIssue(value, '捕获到料', rowDomain)),
      page: { number: 1, pages: 1, size: 20, total: 2 }, selected_detail: located ? masterDetail(currentScope, ref, 'issues', '捕获到料', 1, rowDomain) : null,
      ...(located ? { selected: { domain: locatedDomain, entity_ref: ref } } : {}),
      overview: { basis: '基础资料与关联检查', stats: { entities: 8, issues: 2, affected: 2, relations: 10 },
        domains: MasterContract.domains.map(([id, label]) => ({ id, label,
          count: masterDomainCounts[id], attention: id === 'material' ? 2 : 0, unknown: 0 })) } }, { snapshot_ref: located ? masterTokens.located : currentListToken });
    return masterHold ? masterHold.then(fail => fail ? json(failure('snapshot_stale', '资料读取失败，请刷新后重试。'), 409) : answer) : answer;
  };
  browser(masterContext, routeFetch({ 'GET /api/workbench/v1/master-overview': masterAnswer, 'GET /api/workbench/v1/master-overview/entities/*/*': masterAnswer,
    'GET /api/workbench/v1/master-overview/locate/*/*': masterAnswer })); loadTransport(masterContext);
  load(masterContext, 'MasterOverviewAPI.js'); const { MasterOverviewWorkspace } = load(masterContext, 'MasterOverviewWorkspace.jsx');
  let masterTree;
  async function settleMaster() {
    for (let index = 0; index < 4; index++) { masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: {} })); masterHooks.flush(); await answered(); }
  }
  const masterDetailReads = () => masterRequests.filter(url => url.pathname.includes('/entities/')).length;
  await settleMaster();
  assert.equal(masterRequests.length, 1); assert.equal(masterDetailReads(), 0);
  assert.equal(find(masterTree, 'master-detail').selected, null, '普通首访不自动强开第 1 行详情抽屉');
  assert.equal(find(masterTree, 'master-detail').result, null);
  find(masterTree, 'master-table').onSelect(find(masterTree, 'master-table').data.rows[0], null);
  await settleMaster();
  const initialLoaded = find(masterTree, 'master-detail').result;
  assert.equal(initialLoaded.data.entity.ref, masterRefs[0]);
  assert.equal(initialLoaded.data.rows[0].title, '当前到料');
  assert.equal(find(masterTree, 'master-detail').loading, false);
  assert.equal(masterDetailReads(), 1, '普通首访未带捕获详情，点击第 1 行后按需读取一次详情');
  assert.strictEqual(find(masterTree, 'master-detail').result, initialLoaded);
  const detailHooks = hooks(), detailStubs = {
    'resource-contract.js': {}, 'shared/session/query.js': {}, 'resource-api.js': {},
    'shared/ui/icons.jsx': { WorkbenchIcon: 'wb-icon', TransferIcon: 'transfer-icon' },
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
  assert.equal(masterDetailReads(), 2); assert.equal(find(masterTree, 'master-detail').result.data.rows[0].title, '当前到料');
  find(masterTree, 'master-detail').onSection('relations'); await settleMaster();
  assert.equal(masterDetailReads(), 3);
  const scopeBeforeLocate = find(masterTree, 'master-table').data.scope;
  const locateButtons = detailButtons(RealMasterOverviewDetail(find(masterTree, 'master-detail')));
  assert.equal(locateButtons[1].disabled, false);
  locateButtons[1].onClick(); await settleMaster();
  assert.equal(masterRequests.filter(url => url.pathname.includes('/locate/')).length, 1);
  const locateUrl = masterRequests.find(url => url.pathname.includes('/locate/'));
  assert.equal(locateUrl.pathname, '/api/workbench/v1/master-overview/locate/part/' + masterPartRef);
  assert.deepEqual(JSON.parse(locateUrl.searchParams.get('scope')), scopeBeforeLocate);
  assert.equal(locateUrl.searchParams.get('snapshot_ref'), currentListToken);
  assert.equal(masterDetailReads(), 3, '显式定位命中随 /locate/ 捕获的详情时不发重复详情 GET');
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
  // 显式定位后的捕获行切去相关项再切回待维护项第 1 页：直接复用随 /locate/ 捕获的详情，零额外详情 GET。
  const locatedCaptured = find(masterTree, 'master-detail').result;
  find(masterTree, 'master-detail').onSection('relations'); await settleMaster();
  assert.equal(masterDetailReads(), 4);
  find(masterTree, 'master-detail').onSection('issues');
  masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: {} }));
  assert.strictEqual(find(masterTree, 'master-detail').result, locatedCaptured, '显式定位行切回待维护项第 1 页立即复用已捕获详情');
  assert.equal(find(masterTree, 'master-detail').loading, false);
  await settleMaster();
  assert.equal(masterDetailReads(), 4, '显式定位行切回待维护项第 1 页不额外发详情 GET');
  find(masterTree, 'select', props => props['aria-label'] === '筛选资料类别').onChange({ target: { value: 'material' } });
  await settleMaster();
  assert.equal(find(masterTree, 'master-detail').selected, null, '切换筛选后不强弹首行详情抽屉');
  find(masterTree, 'master-table').onSelect(find(masterTree, 'master-table').data.rows[0], null);
  await settleMaster();
  assert.deepEqual(
    { domain: find(masterTree, 'master-detail').selected.domain, ref: find(masterTree, 'master-detail').selected.entity_ref },
    { domain: 'material', ref: masterRefs[0] }
  );
  assert.equal(masterDetailReads(), 5);
  find(masterTree, 'master-detail').onSection('fields'); await settleMaster();
  find(masterTree, 'master-table').onSelect(find(masterTree, 'master-table').data.rows[1], null);
  masterTree = masterHooks.render(() => MasterOverviewWorkspace({ initialContext: {} }));
  assert.equal(find(masterTree, 'master-detail').section, 'issues');
  assert.equal(find(masterTree, 'master-detail').result, null);
  assert.equal(find(masterTree, 'master-detail').loading, true);
  await settleMaster();
  assert.equal(masterDetailReads(), 7); assert.equal(find(masterTree, 'master-detail').result.data.rows[0].title, '当前到料');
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
  const masterStats = () => {
    const walk = node => {
      if (!node || !node.props) return null;
      if (typeof node.type === 'function' && node.type.name === 'Statistics') return node.props;
      for (const child of (node.props.children || []).flat(Infinity)) { const hit = walk(child); if (hit) return hit; }
      return null;
    };
    return walk(masterTree);
  }, masterExport = () => find(masterTree, 'button', props => props.transfer === 'export');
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
  assert.equal(masterDetailReads(), keptDetailReads, '刷新、出错和重试都没有多读详情');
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
  // 普通清单首行点击按需读取待维护项，再切到相关项核对字段展示。
  find(masterTree, 'master-table').onSelect(find(masterTree, 'master-table').data.rows[0], null);
  await settleMaster();
  let detailDom = renderDetailControls();
  assert.equal(masterDetailReads(), keptDetailReads + 1);
  clickDetail(detailTab(detailDom, '相关项')); await settleMaster();
  assert.equal(masterDetailReads(), keptDetailReads + 2);
  assert.equal(find(masterTree, 'master-detail').result.data.rows[0].relation, '需求批次');
  assert.equal(find(masterTree, 'master-detail').result.data.rows[0].source, 'BatchMaterials.batch_id');
  assert.equal(find(masterTree, 'master-detail').result.data.rows[1].relation, '需求批次对应零件');
  assert.equal(find(masterTree, 'master-detail').result.data.rows[1].source, 'BatchMaterials -> Batches.part_no');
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
  let dashboardHooks = hooks(); const dashboardRequests = [], dashboardStates = []; let dashboardUnlocks = 0;
  const dashboardRun = '1'.repeat(48), dashboardCandidate = '2'.repeat(48), batchOne = '3'.repeat(48), batchTwo = '4'.repeat(48);
  const dashboardChoice = { run_ref: dashboardRun, candidate_ref: dashboardCandidate,
    range_start: '2026-10-13T00:00:00', range_end: '2026-10-31T00:00:00' };
  const dashboardStubs = { 'DashboardCandidatePanels.jsx': { Metrics: 'dashboard-metrics', Batches: 'dashboard-batches', Summary: 'dashboard-summary' },
    'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues' }, 'WorkbenchReferences.jsx': { default: 'reference', WorkbenchReference: 'reference' },
    'WorkbenchFormat.js': { dateTime: String, compactRange: (start, end) => start + ' / ' + end, compactDateTime: String },
    'WorkbenchTerms.js': { candidate_statuses: { completed: '计算完成' }, hold_window: () => '未设置', material_strategy: () => '全部齐套' },
    'WorkbenchPageContext.jsx': { usePageLocate: () => ({ unlockSidebar() { dashboardUnlocks += 1; } }) } };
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
    initialContext: { run_ref: dashboardRun, candidate_ref: dashboardCandidate }, issueBatchRef: batchOne, selectedBatch: batchOne,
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
    // 比较批次归值班台持有：面板只上报自己的选择（排产、候选、比较范围），不把父层传入的问题批次拼进去。
    assert.deepEqual(dashboardStates.at(-1).context, dashboardChoice);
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
  // 同一候选、同一问题批次刷新时屏上接着显示上一次读回的比较，但逐批定位与查看方案摘要只认本次读取的结果，读回前禁用；
  // 读取失败后撤下比较结果；重试期间不把出错前的结果闪回来，读回后才显示。
  const summaryButton = tree => find(tree, 'button', props => [].concat(props.children).includes('查看方案摘要'));
  assert.deepEqual([find(dashboardTree, 'dashboard-batches').disabled, summaryButton(dashboardTree).disabled], [false, false], 'The settled comparison can be acted on');
  find(dashboardTree, 'button', props => props['aria-label'] === '刷新候选方案比较').onClick(); dashboardTree = await settleDashboard();
  const refreshingBatches = find(dashboardTree, 'dashboard-batches');
  assert(refreshingBatches, 'Refreshing the same candidate and issue batch keeps the previous comparison on screen while it reads');
  assert.deepEqual(Array.from(refreshingBatches.data.batches, row => row.batch_id), ['DC-01', 'DC-02']);
  assert.deepEqual([refreshingBatches.disabled, summaryButton(dashboardTree).disabled], [true, true], 'Per-batch locate and the summary wait for the refreshed comparison');
  dashboardRequests.at(-1).resolve(json(failure('invalid_input', '比较范围已失效，请重新选择候选方案。'), 422)); dashboardTree = await settleDashboard();
  assert.equal(find(dashboardTree, 'error', props => props.error).error.message, '比较范围已失效，请重新选择候选方案。');
  assert(!find(dashboardTree, 'dashboard-batches'), 'A failed read keeps the earlier comparison off screen');
  find(dashboardTree, 'button', props => props['aria-label'] === '刷新候选方案比较').onClick(); dashboardTree = await settleDashboard();
  assert(!find(dashboardTree, 'dashboard-batches'), 'Retrying does not flash the comparison read before the failure');
  assert(!find(dashboardTree, 'error', props => props.error), 'Retrying clears the previous failure');
  assert.equal(dashboardRequests.length, 7);
  dashboardTree = await completeDashboard(dashboardRequests.at(-1));
  assert.deepEqual(Array.from(find(dashboardTree, 'dashboard-batches').data.batches, row => row.batch_id), ['DC-01', 'DC-02']);
  // 比较范围按钮上写的是这次比较的业务范围，打印时照常保留；刷新是纯操作按钮，打印时隐藏。
  const rangeButton = tree => find(tree, 'button', props => props['aria-label'] === '编辑候选比较时间范围');
  assert.deepEqual([rangeButton(dashboardTree)['data-wb-print-value'], find(dashboardTree, 'button', props => props['aria-label'] === '刷新候选方案比较')['data-wb-print-value']],
    [true, undefined], 'Only the range button carrying the comparison range is kept in print');
  // 应用没改动的比较范围不改侧栏记忆键：不解锁侧栏、不重读；改了范围才解锁并按新范围重读。
  const unlocksBeforeRange = dashboardUnlocks, readsBeforeRange = dashboardRequests.length;
  rangeButton(dashboardTree).onClick(); dashboardTree = renderDashboard();
  find(dashboardTree, 'form').onSubmit({ preventDefault() {} }); dashboardTree = await settleDashboard();
  assert.deepEqual([dashboardUnlocks, dashboardRequests.length], [unlocksBeforeRange, readsBeforeRange], 'Applying the unchanged range neither unlocks the sidebar nor reads again');
  rangeButton(dashboardTree).onClick(); dashboardTree = renderDashboard();
  find(dashboardTree, 'input', props => props['aria-label'] === '候选比较共同开始').onChange({ target: { value: '2026-10-14T00:00:00' } }); dashboardTree = renderDashboard();
  find(dashboardTree, 'form').onSubmit({ preventDefault() {} }); dashboardTree = await settleDashboard();
  assert.deepEqual([dashboardUnlocks, dashboardRequests.length, dashboardRequests.at(-1).query.range_start], [unlocksBeforeRange + 1, readsBeforeRange + 1, '2026-10-14T00:00:00'],
    'Applying a changed range unlocks the sidebar once and reads the new range');
  dashboardHooks.unmount();

  // 系统管理概况读取走真实 useQuery，只替换网络应答：重新检查时中止旧读取，期间继续显示上一次结果、导出不可点；
  // 出错后撤下旧结果，重试期间不闪回；暂停读取期间不拿上一次结果顶替，恢复后重读。
  const liveHooks = hooks(), liveCalls = [];
  const liveStubs = { 'SystemMaintenanceControls.jsx': { Button: 'sm-button' }, 'shared/ui/Metric.jsx': { MetricStrip: 'metric-strip', Metric: 'metric' },
    'shared/ui/icons.jsx': { SMIcon: 'icon' }, 'shell/SystemManagementScreen.jsx': { SMStatus: 'sm-status', SMUnavailable: 'sm-unavailable' },
    'shared/runtime/environment.js': { inspectEnvironment: () => ({ checks: [], checkedAt: '2026-10-26T08:00:00Z' }) }, 'shared/runtime/theme.js': { set() {} },
    'SystemMaintenanceAPI.js': { pageContext: () => ({ tab: 'overview', page_size: 20, records: {} }) }, 'SystemMaintenanceWorkspace.jsx': 'maintenance',
    'WorkbenchPageContext.jsx': { useSnapshot() {} },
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
  const liveExport = tree => find(tree, 'sm-button', props => props.transfer === 'export').disabled;
  const liveButton = (tree, label) => find(tree, 'sm-button', props => props['aria-label'] === label || props.children.flat(Infinity).includes(label));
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
    'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ unlockSidebar() {}, scrollRestored: true, savedScroll: () => false, locateBoard: false, consumeLocateBoard() {} }) }, 'WorkbenchCaption.jsx': { useCaption() {} }, 'WorkbenchControls.jsx': { Pager: 'pager', EmptyState: 'empty' } };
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
    'GanttPresentationUI.jsx': { ExpandableFrame: 'expandable-frame', Axis: 'axis' },
    'WorkbenchTerms.js': { current_official: '当前正式计划', plan_version: String }, 'FieldContract.js': { quantityReasons: {} }, 'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ unlockSidebar() {}, scrollRestored: true, savedScroll: () => false, locateBoard: false, consumeLocateBoard() {} }) }, 'WorkbenchCaption.jsx': { useCaption() {} }, 'WorkbenchControls.jsx': { EmptyState: 'empty' } };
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
      plan: { ...planData.plan, plan_ref: _plan }, scope: { range_start: scope.range_start || null, range_end: scope.range_end || null },
      tasks: [task], task_count: 1, gantt_graph: graph, time_scope: effectiveScope } };
  } };
  stub(routeContext, { 'PlanAPI.js': routePlanApi });
  const routeProps = { view: 'gantt', renderTrial: () => null, initialContext: { plan_ref: planA, selected_task_ref: tasks[0].task_ref, range_start: tasks[0].start, range_end: tasks[0].end } };
  const routePage = planPage(routeContext, RoutePlanWorkspace);
  const settleRoute = async () => { let tree; for (let index = 0; index < 4; index++) { tree = routePage.render(routeProps); routePage.flush(); await turns(); } return tree; };
  let routeTree = await settleRoute(); assert.equal(requests.length, 1); assert.equal(routeGraphBuilds, 1);
  assert.strictEqual(find(routeTree, 'plan-gantt').prepared, find(routeTree, 'task-detail').prepared, 'Drawing and details receive the original preparation object');
  const exportFacts = find(find(routeTree, 'catalog').actions, 'plan-export').taskFacts;
  assert(exportFacts && exportFacts.items === find(routeTree, 'plan-gantt').prepared.items, '导出弹窗拿到宿主为当前结果准备好的同一份任务事实');
  assert.strictEqual(find(routeTree, 'plan-gantt').graph, find(routeTree, 'task-detail').graph, 'Drawing and details receive the independent graph index');
  assert.equal(find(routeTree, 'plan-gantt').prepared.graph, undefined);
  // 甘特详情去现场：按所选工序所在的那一版定位它，返回信封是本页当前状态（含所选工序），现场页规则准入。
  const fieldLinks = []; routeProps.onNavigate = (...args) => fieldLinks.push(args); routeTree = await settleRoute();
  find(routeTree, 'task-detail').onField({ ...find(routeTree, 'task-detail').selected.task, plan_ref: planA });
  const [[fieldView, fieldContext]] = fieldLinks;
  assert.equal(fieldView, 'field');
  assert.deepEqual([fieldContext.plan_ref, fieldContext.task_ref, fieldContext.operation_ref, fieldContext.scope.plan_ref], [planA, tasks[0].task_ref, tasks[0].operation_ref, planA]);
  assert.deepEqual([fieldContext.return_to.view, fieldContext.return_to.context.plan_ref, fieldContext.return_to.context.selected_task_ref], ['gantt', planA, tasks[0].task_ref], 'Returning lands on the selected task of this plan page');
  WorkbenchNavigation.admit(ruleBoot, 'field', fieldContext);
  assert.equal(requests.length, 1, 'Opening the field page reads nothing on the plan page');
  find(routeTree, 'task-detail').onRelated(tasks[1].task_ref); routeTree = await settleRoute();
  assert.equal(requests.length, 2); assert.equal(routeGraphBuilds, 2); assert.deepEqual(requests[1], { range_start: tasks[1].start, range_end: tasks[1].end });
  assert.equal(find(routeTree, 'task-detail').selected.task.task_ref, tasks[1].task_ref);
  find(routeTree, 'task-detail').onRelated(tasks[2].task_ref); routeTree = await settleRoute();
  assert.equal(requests.length, 3); assert.equal(routeGraphBuilds, 3); assert.deepEqual(requests[2], { range_start: tasks[2].start, range_end: '2027-01-01T00:00:00' });
  assert.equal(find(routeTree, 'task-detail').selected.task.task_ref, tasks[2].task_ref);
  const beforeLocal = requests.length; find(routeTree, 'task-detail').onRelated(tasks[2].task_ref); await settleRoute();
  assert.equal(requests.length, beforeLocal, 'Locating a loaded node uses its existing task without reading');
  assert.equal(routeGraphBuilds, 3, 'The workspace prepares the graph once per successful result; local selection reuses it');
  {
    // 工序衔接跳到读取范围外的相关工序要换范围读取。这次读取被取消、或读取失败后，用户再点「完整计划」换成普通范围：
    // 普通范围读完后不再按已放弃的相关工序定位（不改选那道工序）。读取在另一个会话里按顺序放行，不计入上面的读取次数。
    const savedWorkspace = routePlanApi.workspace, relatedReads = [], releases = [];
    routePlanApi.workspace = (planRef, scope) => new Promise((resolve, reject) => {
      relatedReads.push(JSON.parse(JSON.stringify(scope)));
      const full = !scope.range_start, shown = full ? tasks.slice(0, 2) : [tasks.find(task => task.start === scope.range_start)];
      const span = full ? { range_start: tasks[0].start, range_end: tasks[1].end } : scope;
      releases.push(ok => ok ? resolve({ warnings: [], meta: { snapshot_ref: 'related-' + relatedReads.length }, data: { ...planData,
        plan: { ...planData.plan, plan_ref: planRef }, scope: { range_start: scope.range_start || null, range_end: scope.range_end || null },
        plan_span: { start: span.range_start, end: span.range_end, end_inclusive: true }, tasks: shown, task_count: shown.length, gantt_graph: graph, time_scope: span } })
        : reject(new Error('读取失败')));
    });
    for (const abandon of ['cancel', 'failure']) {
      const relatedPage = planPage(routeContext, RoutePlanWorkspace);
      const relatedProps = { view: 'gantt', renderTrial: () => null, initialContext: { plan_ref: planA, selected_task_ref: tasks[0].task_ref, range_start: tasks[0].start, range_end: tasks[0].end } };
      const settleRelated = async () => { let tree; for (let index = 0; index < 4; index++) { tree = relatedPage.render(relatedProps); relatedPage.flush(); await turns(); } return tree; };
      const actions = tree => find(tree, 'catalog').actions;
      let relatedTree = await settleRelated(); releases.shift()(true); relatedTree = await settleRelated();
      assert.equal(find(relatedTree, 'task-detail').selected.task.task_ref, tasks[0].task_ref);
      find(relatedTree, 'task-detail').onRelated(tasks[1].task_ref); relatedTree = await settleRelated();
      assert.deepEqual(relatedReads.at(-1), { range_start: tasks[1].start, range_end: tasks[1].end }, '跳到读取范围外的相关工序发起换范围读取');
      if (abandon === 'cancel') find(actions(relatedTree), 'button', props => props['aria-label'] === '取消计划读取').onClick();
      else releases.shift()(false);
      relatedTree = await settleRelated();
      find(actions(relatedTree), 'button', props => typeof props['aria-label'] === 'string' && props['aria-label'].startsWith('编辑计划时间范围')).onClick(); relatedTree = await settleRelated();
      find(relatedTree, 'button', props => props.children.includes('完整计划')).onClick(); relatedTree = await settleRelated();
      assert.deepEqual(relatedReads.at(-1), {}, abandon + '：完整计划按普通范围读取');
      releases.pop()(true); relatedTree = await settleRelated();
      assert.equal(find(relatedTree, 'task-detail').selected, null, abandon + '：普通范围读完后不复活已放弃的相关工序定位');
      relatedPage.unmount(); releases.length = 0;
    }
    routePlanApi.workspace = savedWorkspace;
  }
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
  assert.equal(JSON.stringify(routePage.session.initialContext), JSON.stringify({ plan_ref: planB, plan_pinned: true }), 'The new session is seeded without the old plan range and focus; choosing in the catalog pins the plan');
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
    'GanttPresentationUI.jsx': { ExpandableFrame: 'expandable-frame', Axis: 'axis' },
    'GanttGraphLayer.jsx': { Controls: 'graph-controls', Lines: 'graph-lines' },
    'PlanGanttCanvas.jsx': { DenseRow: 'dense-row', Overview: 'overview' }
  });
  Object.assign(routeContext, { ResizeObserver: class { observe() {} disconnect() {} }, requestAnimationFrame: () => 1, cancelAnimationFrame() {} });
  load(routeContext, 'PointGanttModel.js'); const RoutePlanGantt = load(routeContext, 'PlanGantt.jsx').PlanGantt;
  const renderGantt = () => {
    const ganttProps = find(routeTree, 'plan-gantt') || find(routeTree, RoutePlanGantt);
    routeContext.React = ganttHooks.React;
    const tree = ganttHooks.render(() => RoutePlanGantt(ganttProps));
    find(tree, 'div', props => props.className === 'plan-board').ref.current = { scrollLeft: 0, scrollTop: 0, clientWidth: 1000, clientHeight: 440, scrollIntoView() {} };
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
    find(ganttNode, 'div', props => props.className === 'plan-board').ref.current = { scrollLeft: 0, scrollTop: 0, clientWidth: 1000, clientHeight: 440, scrollIntoView() {} };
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
  const ref = number => number.toString(16).padStart(48, '0'), catalogReads = [], workspaceReads = [], catalogSnapshots = [];
  let catalogTopVersion = 4, catalogEmpty = false, lastCatalogSnapshot = null, catalogTasksForVersion = () => [], workspaceGate = null, catalogUnlocks = 0;
  const catalogPlan = number => ({ plan_ref: ref(number), display_name: '正式采用方案', version: number, kind: 'official', is_current_official: number === catalogTopVersion });
  const catalogStubs = { 'PlanContract.js': { workspaceScope: (_, scope) => scope, checkRange() {} },
    'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues' },
    'PlanDetailsUI.jsx': { TaskDetail: 'task-detail', ProjectionTables: 'projection-tables', Conflicts: 'conflicts', Facts: 'facts' },
    'PlanGantt.jsx': { default: 'plan-gantt', PlanGantt: 'plan-gantt', PlanGanttSource: 'plan-source' }, 'PlanExportUI.jsx': 'plan-export',
    'GanttPresentationUI.jsx': { ExpandableFrame: 'expandable-frame', Axis: 'axis' },
    'WorkbenchReferences.jsx': { default: 'reference', WorkbenchReference: 'reference' },
    'WorkbenchTerms.js': { current_official: '当前正式', historical_official: '历史正式', plan_version: v => '正式 v' + v },
    'WorkbenchPageContext.jsx': { useSnapshot(value, ready, { publishSidebar }) {
      catalogSnapshots.push({ value: JSON.parse(JSON.stringify(value)), ready, publishSidebar }); if (ready) lastCatalogSnapshot = value;
    }, usePageLocate: () => ({ unlockSidebar() { catalogUnlocks += 1; }, scrollRestored: true, savedScroll: () => false, locateBoard: false, consumeLocateBoard() {} }) }, 'WorkbenchCaption.jsx': { useCaption() {} },
    'WorkbenchControls.jsx': { EmptyState: 'empty', Pager: 'pager' },
    'PlanAPI.js': {
      async catalog(scope) {
        catalogReads.push(JSON.parse(JSON.stringify(scope)));
        if (catalogEmpty) return { warnings: [], meta: { snapshot_ref: 'catalog-empty' }, data: { plans: [], page: { has_more: false, next_cursor: null } } };
        return { warnings: [], meta: { snapshot_ref: 'catalog-snapshot-' + catalogTopVersion }, data: scope.cursor ? { plans: [catalogPlan(2), catalogPlan(1)], page: { has_more: false, next_cursor: null } }
          : { plans: [catalogPlan(catalogTopVersion), catalogPlan(3)], page: { has_more: true, next_cursor: 'page-2' } } };
      },
      workspace(planRef, scope, signal) {
        workspaceReads.push({ planRef, scope: JSON.parse(JSON.stringify(scope)) });
        const version = parseInt(planRef.slice(-2), 16);
        const versionTasks = catalogTasksForVersion(version, planRef);
        const payload = { warnings: [], meta: { snapshot_ref: 'plan-' + planRef.slice(-2), as_of: '2026-10-12T12:00:00' }, data: { ...planData,
          plan: { ...planData.plan, plan_ref: planRef, version, is_current_official: version === catalogTopVersion }, gantt_graph: unavailableGraph(), tasks: versionTasks, task_count: versionTasks.length,
          projections: { calendar: { state: 'unavailable', resources: [], issues: [] }, occupancy: { state: 'available', resources: [], issues: [] },
            baseline: { state: 'unavailable' }, delivery_risks: { state: 'available', issues: [], items: [] } } } };
        if (workspaceGate && workspaceGate(planRef, scope)) {
          return new Promise((_resolve, reject) => {
            if (signal) signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')));
          });
        }
        return Promise.resolve(payload);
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
  assert.equal(catalogReads.length, 1); assert.deepEqual(workspaceReads, [{ planRef: ref(4), scope: {} }], 'An empty entry follows the latest official plan once');
  assert.equal(JSON.stringify(catalogPage.session.initialContext), JSON.stringify({}), 'Follow-latest does not pin the auto-resolved plan_ref into context');
  assert.equal(catalogPage.session.planRef, ref(4));
  assert.equal(catalogPage.session.pinned, false);
  assert.deepEqual(pickerOptions(catalogTree), ['请选择计划', '正式采用方案 · 正式 v4 · 当前正式', '正式采用方案 · 正式 v3']);
  assert.equal(catalogUnlocks, 0, 'The passive first read of follow-latest never unlocks the sidebar');
  find(catalogTree, 'projection-tables').onPage(2); find(catalogTree, 'projection-tables').onTab('load'); catalogTree = await settleCatalog();
  assert.equal(find(catalogTree, 'projection-tables').page, 2);
  assert.equal(catalogUnlocks, 2, 'Paging and switching the analysis tab in follow-latest each unlock the sidebar once');
  catalogButton(catalogTree, '展开计划列表').onClick(); catalogTree = await settleCatalog();
  assert.deepEqual(Array.from(find(catalogView(catalogTree), 'thead').children[0].props.children, th => th.props.children.join('')), ['计划 / 方案', '版本', '类型']);
  assert.equal(mod(catalogContext, 'PlanSelectionModel.js').defaultPlan([]), null);
  find(catalogView(catalogTree), 'pager').onNext(); catalogTree = await settleCatalog();
  assert.equal(catalogReads.length, 2); assert.equal(find(catalogView(catalogTree), 'pager').page, 2);
  const firstSession = catalogPage.inner;
  find(catalogView(catalogTree), 'input', props => props['aria-label'] === '选择 正式采用方案 · 正式 v2').onChange(); catalogTree = await settleCatalog();
  assert.notStrictEqual(catalogPage.inner, firstSession, 'Choosing a plan rebuilds the session');
  assert.equal(JSON.stringify(catalogPage.session.initialContext), JSON.stringify({ plan_ref: ref(2), plan_pinned: true }), 'Choosing in the catalog pins the plan');
  assert.deepEqual([lastCatalogSnapshot.plan_ref, lastCatalogSnapshot.plan_pinned, catalogSnapshots.at(-1).publishSidebar], [ref(2), true, true],
    'The settled snapshot of a chosen plan carries plan_ref with plan_pinned and publishes the sidebar');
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
  // B4 Bug 1：固定在历史版 v1 时出现「跟随最新正式计划」按钮；发布 v5 后点击它清除固定 plan_ref 并跟上最新 v5。
  const backToLatestBtn = find(catalogView(catalogTree), 'button', props => Array.isArray(props.children) && props.children.includes('跟随最新正式计划'));
  assert(backToLatestBtn, 'Pinned historical plan exposes 跟随最新正式计划 button');
  catalogTopVersion = 5;
  backToLatestBtn.onClick(); catalogTree = await settleCatalog();
  assert.equal(catalogPage.session.pinned, false);
  assert.equal(JSON.stringify(catalogPage.session.initialContext), JSON.stringify({ follow_latest: true }), 'Returning to follow-latest sets explicit follow_latest and clears pinned plan_ref');
  assert.equal(catalogPage.session.planRef, ref(5), 'Returning to follow-latest picks up newly published v5');
  assert.equal(workspaceReads.at(-1).planRef, ref(5));
  assert(!find(catalogView(catalogTree), 'button', props => Array.isArray(props.children) && props.children.includes('跟随最新正式计划')), 'Follow-latest hides 跟随最新正式计划');
  // B4 Bug 1：跟随态下发布 v6 后点「刷新所选计划」自动跟上最新 v6，不锁死在旧版。
  catalogTopVersion = 6;
  find(find(catalogTree, CatalogUI.Catalog).actions, 'button', props => props['aria-label'] === '刷新所选计划').onClick();
  catalogTree = await settleCatalog();
  assert.equal(catalogPage.session.planRef, ref(6), 'Refreshing in follow-latest mode switches to newly published v6');
  assert.equal(JSON.stringify(catalogPage.session.initialContext), JSON.stringify({ follow_latest: true }));
  catalogPage.unmount();
  // B4 Bug 1：空库首入不锁死单次门闩，发布首版后点刷新自动跟上；带 query 进入同样跟随最新并保留 query。
  catalogEmpty = true; catalogTopVersion = 1;
  const emptyPage = planPage(catalogContext, CatalogWorkspace), emptyProps = { view: 'analysis', renderTrial: () => null, initialContext: { query: '轴' } };
  const settleEmpty = async () => { let tree; for (let i = 0; i < 4; i++) { tree = emptyPage.render(emptyProps); emptyPage.flush(); await turns(); } return tree; };
  let emptyTree = await settleEmpty();
  assert.equal(emptyPage.session.planRef, undefined);
  catalogEmpty = false;
  find(CatalogUI.Catalog(find(emptyTree, CatalogUI.Catalog)), 'button', props => props['aria-label'] === '刷新计划列表').onClick();
  emptyTree = await settleEmpty();
  assert.equal(emptyPage.session.planRef, ref(1), 'Refreshing empty catalog after first plan is published auto-selects v1');
  assert.equal(emptyPage.session.initialContext.query, '轴');
  assert.equal(emptyPage.session.initialContext.plan_ref, undefined);
  emptyPage.unmount();
  {
    // 外来 plan_ref（跨页带来、不带 plan_pinned）照这一版读：首读落定前快照只写历史条目、不发布侧栏，落定后照样不带 plan_pinned；
    // 单选不勾在外来版本上，给出「跟随最新正式计划」；点同一版交给 onSelect 固定它，快照随之带上 plan_pinned。
    catalogTopVersion = 4; catalogSnapshots.length = 0;
    const entryPage = planPage(catalogContext, CatalogWorkspace);
    const settleEntry = async props => { let tree; for (let i = 0; i < 4; i++) { tree = entryPage.render(props); entryPage.flush(); await turns(); } return tree; };
    const entryRadio = tree => find(catalogView(tree), 'input', props => props['aria-label'] === '选择 正式采用方案 · 正式 v3');
    const followButton = tree => find(catalogView(tree), 'button', props => [].concat(props.children).includes('跟随最新正式计划'));
    const entryContext = { plan_ref: ref(3), query: '轴' };
    catalogUnlocks = 0;
    let entryTree = await settleEntry({ view: 'analysis', renderTrial: () => null, initialContext: entryContext });
    const [entryFirst, entryLast] = [catalogSnapshots[0], catalogSnapshots.at(-1)];
    assert.deepEqual([entryFirst.ready, entryFirst.publishSidebar, entryFirst.value.plan_ref, 'plan_pinned' in entryFirst.value], [true, false, ref(3), false],
      'Before the first read settles the incoming plan_ref is written to the history entry without publishing the sidebar');
    assert.deepEqual([entryLast.ready, entryLast.publishSidebar, entryLast.value.plan_ref, 'plan_pinned' in entryLast.value], [true, true, ref(3), false],
      'The settled incoming plan keeps plan_ref and is not pinned');
    assert.deepEqual([entryPage.session.hasExplicitPlan, entryPage.session.pinned, entryPage.session.planRef], [true, false, ref(3)]);
    assert(followButton(entryTree), 'An incoming plan_ref offers 跟随最新正式计划');
    assert.equal(catalogUnlocks, 0, 'The passive first read of an incoming plan never unlocks the sidebar');
    // 外来版本的钻取态里翻分析表不解锁侧栏（侧栏记忆不收钻取定位出来的页码）。
    find(entryTree, 'projection-tables').onPage(3); entryTree = await settleEntry({ view: 'analysis', renderTrial: () => null, initialContext: entryContext });
    assert.deepEqual([find(entryTree, 'projection-tables').page, catalogUnlocks], [3, 0], 'Paging inside the incoming-plan drill does not unlock the sidebar');
    catalogButton(entryTree, '展开计划列表').onClick(); entryTree = await settleEntry({ view: 'analysis', renderTrial: () => null, initialContext: entryContext });
    assert.equal(entryRadio(entryTree).checked, false, 'The catalog radio is not checked on an incoming plan');
    // 在目录里点选正在查看的这一版外来计划：只补 plan_pinned 并解锁一次，会话不重挂载、不重读，分析页码等页内状态原样保留。
    catalogContext.document.activeElement = null;
    const entrySession = entryPage.inner, entryReads = workspaceReads.length; catalogSnapshots.length = 0;
    entryRadio(entryTree).onChange(); entryTree = await settleEntry({ view: 'analysis', renderTrial: () => null, initialContext: entryContext });
    assert.strictEqual(entryPage.inner, entrySession, 'Pinning the incoming plan being viewed keeps the session mounted');
    assert.equal(JSON.stringify(entryPage.session.initialContext), JSON.stringify({ plan_ref: ref(3), query: '轴', plan_pinned: true }), 'Pinning in place keeps the incoming search and only adds plan_pinned');
    assert.deepEqual([entryPage.session.pinned, workspaceReads.length, catalogUnlocks], [true, entryReads, 1], 'Pinning in place reads nothing again and unlocks the sidebar once');
    assert.equal(find(entryTree, 'projection-tables').page, 3, 'Pinning in place keeps the analysis page');
    assert.deepEqual([catalogSnapshots.at(-1).publishSidebar, catalogSnapshots.at(-1).value.plan_ref, catalogSnapshots.at(-1).value.plan_pinned], [true, ref(3), true],
      'Choosing the incoming plan again pins it in the snapshot');
    find(entryTree, 'projection-tables').onPage(1); entryTree = await settleEntry({ view: 'analysis', renderTrial: () => null, initialContext: entryContext });
    assert.equal(catalogUnlocks, 2, 'Once pinned, paging unlocks the sidebar again');
    catalogButton(entryTree, '展开计划列表').onClick(); entryTree = await settleEntry({ view: 'analysis', renderTrial: () => null, initialContext: entryContext });
    assert.equal(entryRadio(entryTree).checked, true, 'The pinned plan is checked');
    entryPage.unmount();
    // 侧栏记忆恢复的固定版本点「跟随最新正式计划」：写出 follow_latest: true，plan_ref 与 plan_pinned 一并去掉，快照不再带它们。
    catalogSnapshots.length = 0; catalogUnlocks = 0;
    const restoredPinProps = { view: 'analysis', renderTrial: () => null, initialContext: { plan_ref: ref(3), plan_pinned: true } };
    entryTree = await settleEntry(restoredPinProps);
    assert.deepEqual([entryPage.session.pinned, catalogSnapshots.at(-1).value.plan_pinned, catalogUnlocks], [true, true, 0], 'Restoring a pinned entry reads without unlocking');
    followButton(entryTree).onClick(); entryTree = await settleEntry(restoredPinProps);
    assert.equal(catalogUnlocks, 1, 'Returning to the current official plan unlocks the sidebar');
    assert.equal(JSON.stringify(entryPage.session.initialContext), JSON.stringify({ follow_latest: true }), 'Returning to the current plan clears plan_ref and plan_pinned');
    assert.deepEqual([entryPage.session.pinned, entryPage.session.hasExplicitPlan, entryPage.session.planRef], [false, false, ref(4)]);
    assert.deepEqual([catalogSnapshots.at(-1).publishSidebar, 'plan_ref' in catalogSnapshots.at(-1).value, 'plan_pinned' in catalogSnapshots.at(-1).value, catalogSnapshots.at(-1).value.follow_latest],
      [true, false, false, true], 'The follow-latest snapshot drops plan_ref and plan_pinned');
    entryPage.unmount();
  }
  // B4-R0：跟随最新态在 v1 点选工序时，页面记忆快照不写 plan_ref 与版本专属 selected_task_ref（发布 v2 后重入不报错）；
  // 下钻试调/去现场返回锚点则显式成对带上 plan_ref 与选中工序焦点；固定版本态页面记忆保留完整选中焦点。
  catalogEmpty = false; catalogTopVersion = 6; lastCatalogSnapshot = null;
  const makeVersionTask = (version, planRef) => ({
    plan_ref: planRef, task_ref: ref(0x60 + version), operation_ref: ref(0x70 + version),
    batch_id: 'B-V' + version, piece_id: null, sequence: 10, process_label: '精车',
    start: '2026-10-12T08:00:00', end: '2026-10-12T09:00:00',
    machine_ref: null, operator_ref: null, occupied_segments: [{ start: '2026-10-12T08:00:00', end: '2026-10-12T09:00:00', machine_ref: null, operator_ref: null }]
  });
  catalogTasksForVersion = (version, planRef) => [makeVersionTask(version, planRef)];
  let lastTrialArg = null; const followFieldNav = [];
  const followPage = planPage(catalogContext, CatalogWorkspace);
  const followProps = { view: 'gantt', renderTrial: arg => { lastTrialArg = arg; return null; }, onNavigate: (...args) => followFieldNav.push(args), initialContext: {} };
  const settleFollow = async (page, props) => { let tree; for (let i = 0; i < 4; i++) { tree = page.render(props); page.flush(); await turns(); } return tree; };
  let followTree = await settleFollow(followPage, followProps);
  const v6Task = makeVersionTask(6, ref(6));
  find(followTree, 'plan-gantt').onSelect(v6Task, false, false, 0);
  followTree = await settleFollow(followPage, followProps);
  assert.equal(lastCatalogSnapshot.plan_ref, undefined, 'Follow-latest snapshot omits plan_ref');
  for (const key of ['selected_task_ref', 'selected_task_side', 'selected_segment_index', 'resource_kind', 'resource_ref']) {
    assert.equal(Object.prototype.hasOwnProperty.call(lastCatalogSnapshot, key), false, 'Follow-latest snapshot omits version-specific ' + key);
  }
  WorkbenchNavigation.admit(ruleBoot, 'gantt', lastCatalogSnapshot);
  assert.equal(lastTrialArg.back.context.plan_ref, ref(6), 'Drill to trial carries effective plan_ref');
  assert.equal(lastTrialArg.back.context.selected_task_ref, v6Task.task_ref, 'Drill to trial keeps selected_task_ref paired with plan_ref');
  assert.equal(lastTrialArg.back.context.selected_segment_index, 0);
  WorkbenchNavigation.admit(ruleBoot, 'gantt', lastTrialArg.back.context);
  // 打开详情后触发去现场，验证 return_to.context 同样成对携带 plan_ref 与选中工序焦点
  find(find(followTree, 'plan-gantt').toolbarActions, 'button').onClick();
  followTree = await settleFollow(followPage, followProps);
  find(followTree, 'task-detail').onField(v6Task);
  assert.equal(followFieldNav.length, 1);
  assert.equal(followFieldNav[0][0], 'field');
  assert.equal(followFieldNav[0][1].return_to.context.plan_ref, ref(6), 'Drill to field carries effective plan_ref');
  assert.equal(followFieldNav[0][1].return_to.context.selected_task_ref, v6Task.task_ref, 'Drill to field keeps selected_task_ref paired with plan_ref');
  assert.equal(followFieldNav[0][1].return_to.context.selected_segment_index, 0);
  WorkbenchNavigation.admit(ruleBoot, 'field', followFieldNav[0][1]);
  const savedFollowSnapshot = JSON.parse(JSON.stringify(lastCatalogSnapshot));
  followPage.unmount();
  // 发布 v7 后携带跟随态记忆快照重入计划页：自动切到 v7 且零报错（不试图在 v7 上恢复 v6 工序）。
  catalogTopVersion = 7;
  const reenterPage = planPage(catalogContext, CatalogWorkspace);
  const reenterTree = await settleFollow(reenterPage, { view: 'gantt', renderTrial: () => null, initialContext: savedFollowSnapshot });
  assert.equal(reenterPage.session.pinned, false);
  assert.equal(reenterPage.session.planRef, ref(7), 'Re-entering with follow-latest snapshot follows newly published v7');
  assert.equal(find(reenterTree, 'error', props => props.error), null, 'Re-entering after version bump has no invalid-focus error');
  reenterPage.unmount();
  // 固定版本态下选中工序照常将 plan_ref 与 selected_task_ref 写入页面记忆快照。
  lastCatalogSnapshot = null;
  const pinnedPage = planPage(catalogContext, CatalogWorkspace);
  const pinnedProps = { view: 'gantt', renderTrial: () => null, initialContext: { plan_ref: ref(6) } };
  let pinnedTree = await settleFollow(pinnedPage, pinnedProps);
  find(pinnedTree, 'plan-gantt').onSelect(v6Task, false, false, 0);
  await settleFollow(pinnedPage, pinnedProps);
  assert.equal(lastCatalogSnapshot.plan_ref, ref(6));
  assert.equal(lastCatalogSnapshot.selected_task_ref, v6Task.task_ref);
  assert.equal(lastCatalogSnapshot.selected_segment_index, 0);
  pinnedPage.unmount();
  // R1-2：固定在当前最新正式版（is_current_official=true）且带 return_to 时也提供「跟随最新正式计划」出口；
  // 点击后写入 follow_latest:true 并保留 return_to，离开恢复后仍自动跟进新版，且下钻试调与目录选版会自动剔除互斥的 follow_latest。
  lastCatalogSnapshot = null;
  lastTrialArg = null;
  catalogTopVersion = 7;
  const pinnedLatestBack = { view: 'dashboard' };
  const pinnedLatestPage = planPage(catalogContext, CatalogWorkspace);
  const pinnedLatestProps = { view: 'gantt', renderTrial: arg => { lastTrialArg = arg; return null; }, initialContext: { plan_ref: ref(7), return_to: pinnedLatestBack } };
  let pinnedLatestTree = await settleFollow(pinnedLatestPage, pinnedLatestProps);
  const unpinCurrentBtn = find(catalogView(pinnedLatestTree), 'button', props => Array.isArray(props.children) && props.children.includes('跟随最新正式计划'));
  assert(unpinCurrentBtn, 'R1-2: 固定在当前最新版时也提供「跟随最新正式计划」按钮');
  unpinCurrentBtn.onClick();
  pinnedLatestTree = await settleFollow(pinnedLatestPage, pinnedLatestProps);
  assert.equal(pinnedLatestPage.session.pinned, false);
  assert.equal(pinnedLatestPage.session.initialContext.follow_latest, true);
  assert.equal(pinnedLatestPage.session.initialContext.plan_ref, undefined);
  assert.deepEqual(pinnedLatestPage.session.initialContext.return_to, pinnedLatestBack);
  assert.equal(lastCatalogSnapshot.follow_latest, true);
  assert.equal(lastCatalogSnapshot.plan_ref, undefined);
  assert.deepEqual(lastCatalogSnapshot.return_to, pinnedLatestBack);
  WorkbenchNavigation.admit(ruleBoot, 'gantt', lastCatalogSnapshot);
  const savedReturnFollowSnapshot = JSON.parse(JSON.stringify(lastCatalogSnapshot));
  const v7Task = makeVersionTask(7, ref(7));
  find(pinnedLatestTree, 'plan-gantt').onSelect(v7Task, false, false, 0);
  pinnedLatestTree = await settleFollow(pinnedLatestPage, pinnedLatestProps);
  assert.equal(lastTrialArg.back.context.plan_ref, ref(7));
  assert.equal(Object.prototype.hasOwnProperty.call(lastTrialArg.back.context, 'follow_latest'), false, 'R1-2: 下钻试调返回锚点带 plan_ref 时必须剥离互斥的 follow_latest');
  WorkbenchNavigation.admit(ruleBoot, 'gantt', lastTrialArg.back.context);
  // 目录点选某版时剥离 follow_latest，确保页面记忆通过导航互斥准入。
  catalogContext.document.activeElement = null;
  picker(pinnedLatestTree).onChange({ target: { value: ref(3) } });
  await settleFollow(pinnedLatestPage, pinnedLatestProps);
  assert.equal(pinnedLatestPage.session.pinned, true);
  assert.equal(pinnedLatestPage.session.initialContext.plan_ref, ref(3));
  assert.equal(Object.prototype.hasOwnProperty.call(pinnedLatestPage.session.initialContext, 'follow_latest'), false);
  WorkbenchNavigation.admit(ruleBoot, 'gantt', lastCatalogSnapshot);
  pinnedLatestPage.unmount();
  // 发布 v8 后携带带 return_to 的跟随态记忆快照重入计划页，仍自动切到 v8 并保留 return_to。
  catalogTopVersion = 8;
  const restoredFollowReturnPage = planPage(catalogContext, CatalogWorkspace);
  await settleFollow(restoredFollowReturnPage, { view: 'gantt', renderTrial: () => null, initialContext: savedReturnFollowSnapshot });
  assert.equal(restoredFollowReturnPage.session.pinned, false);
  assert.equal(restoredFollowReturnPage.session.planRef, ref(8), 'R1-2: 带 follow_latest:true + return_to 恢复后自动跟上新版 v8');
  assert.deepEqual(restoredFollowReturnPage.session.initialContext.return_to, pinnedLatestBack);
  restoredFollowReturnPage.unmount();
  // R2-1 正交回归 1：固定在 v3（选中工序并落定快照）后将 v5 主读挂起，点击「跟随最新正式计划」未等读回即立即更新快照为 follow_latest:true，
  // 点「取消计划读取」后仍保持该跟随意图；携带该快照重新挂载 CatalogWorkspace 仍跟随最新 v5 而不会钉回 v3。
  lastCatalogSnapshot = null;
  catalogTopVersion = 5;
  workspaceGate = null;
  const v3Task = makeVersionTask(3, ref(3));
  const cancelFollowPage = planPage(catalogContext, CatalogWorkspace);
  const cancelFollowProps = { view: 'gantt', renderTrial: () => null, initialContext: { plan_ref: ref(3) } };
  let cancelFollowTree = await settleFollow(cancelFollowPage, cancelFollowProps);
  find(cancelFollowTree, 'plan-gantt').onSelect(v3Task, false, false, 0);
  cancelFollowTree = await settleFollow(cancelFollowPage, cancelFollowProps);
  assert.equal(lastCatalogSnapshot.plan_ref, ref(3));
  assert.equal(lastCatalogSnapshot.selected_task_ref, v3Task.task_ref);
  WorkbenchNavigation.admit(ruleBoot, 'gantt', lastCatalogSnapshot);
  workspaceGate = planRef => planRef === ref(5);
  find(catalogView(cancelFollowTree), 'button', props => Array.isArray(props.children) && props.children.includes('跟随最新正式计划')).onClick();
  cancelFollowTree = await settleFollow(cancelFollowPage, cancelFollowProps);
  assert.equal(cancelFollowPage.session.pinned, false);
  assert.equal(cancelFollowPage.session.planRef, ref(5));
  assert.equal(lastCatalogSnapshot.follow_latest, true, 'R2-1: 切回跟随最新后主读尚未落定即写入 follow_latest:true');
  assert.equal(Object.prototype.hasOwnProperty.call(lastCatalogSnapshot, 'plan_ref'), false, 'R2-1: 未落定跟随快照不含旧版 plan_ref');
  assert.equal(Object.prototype.hasOwnProperty.call(lastCatalogSnapshot, 'selected_task_ref'), false, 'R2-1: 未落定跟随快照不含旧版 selected_task_ref');
  WorkbenchNavigation.admit(ruleBoot, 'gantt', lastCatalogSnapshot);
  const cancelV5Btn = find(find(cancelFollowTree, CatalogUI.Catalog).actions, 'button', props => props['aria-label'] === '取消计划读取');
  assert(cancelV5Btn, 'R2-1: v5 主读挂起时展示取消计划读取按钮');
  cancelV5Btn.onClick();
  cancelFollowTree = await settleFollow(cancelFollowPage, cancelFollowProps);
  assert.equal(lastCatalogSnapshot.follow_latest, true, 'R2-1: 取消计划读取后仍保持 follow_latest:true');
  assert.equal(Object.prototype.hasOwnProperty.call(lastCatalogSnapshot, 'plan_ref'), false);
  assert.equal(Object.prototype.hasOwnProperty.call(lastCatalogSnapshot, 'selected_task_ref'), false);
  WorkbenchNavigation.admit(ruleBoot, 'gantt', lastCatalogSnapshot);
  const savedCancelledFollowSnapshot = JSON.parse(JSON.stringify(lastCatalogSnapshot));
  cancelFollowPage.unmount();
  workspaceGate = null;
  const remountFollowPage = planPage(catalogContext, CatalogWorkspace);
  await settleFollow(remountFollowPage, { view: 'gantt', renderTrial: () => null, initialContext: savedCancelledFollowSnapshot });
  assert.equal(remountFollowPage.session.pinned, false);
  assert.equal(remountFollowPage.session.planRef, ref(5), 'R2-1: 携带取消后的跟随意图快照重入仍跟随最新 v5 而不钉回 v3');
  remountFollowPage.unmount();
  // R2-1 正交回归 2：固定版已落定并选中工序焦点后，改日期范围发起挂起读取并点击「取消计划读取」，
  // 快照保留原已落定的范围与选中工序焦点，不被未读通的新范围覆盖。
  lastCatalogSnapshot = null;
  workspaceGate = null;
  const settledRangeStart = '2026-10-12T08:00:00', settledRangeEnd = '2026-10-13T18:00:00';
  const settledRangePage = planPage(catalogContext, CatalogWorkspace);
  const settledRangeProps = { view: 'gantt', renderTrial: () => null, initialContext: { plan_ref: ref(3), range_start: settledRangeStart, range_end: settledRangeEnd } };
  let settledRangeTree = await settleFollow(settledRangePage, settledRangeProps);
  find(settledRangeTree, 'plan-gantt').onSelect(v3Task, false, false, 0);
  settledRangeTree = await settleFollow(settledRangePage, settledRangeProps);
  assert.equal(lastCatalogSnapshot.plan_ref, ref(3));
  assert.equal(lastCatalogSnapshot.range_start, settledRangeStart);
  assert.equal(lastCatalogSnapshot.range_end, settledRangeEnd);
  assert.equal(lastCatalogSnapshot.selected_task_ref, v3Task.task_ref);
  assert.equal(lastCatalogSnapshot.selected_segment_index, 0);
  WorkbenchNavigation.admit(ruleBoot, 'gantt', lastCatalogSnapshot);
  workspaceGate = (_planRef, scope) => scope.range_start === '2026-10-13T08:00:00';
  find(find(settledRangeTree, CatalogUI.Catalog).actions, 'button', props => typeof props['aria-label'] === 'string' && props['aria-label'].startsWith('编辑计划时间范围')).onClick();
  settledRangeTree = await settleFollow(settledRangePage, settledRangeProps);
  find(settledRangeTree, 'input', props => props['aria-label'] === '读取开始时间').onChange({ target: { value: '2026-10-13T08:00:00' } });
  settledRangeTree = await settleFollow(settledRangePage, settledRangeProps);
  find(settledRangeTree, 'form').onSubmit({ preventDefault() {} });
  settledRangeTree = await settleFollow(settledRangePage, settledRangeProps);
  assert.equal(lastCatalogSnapshot.range_start, settledRangeStart, 'R2-1: 同版新范围读取在途不覆盖已落定范围');
  assert.equal(lastCatalogSnapshot.range_end, settledRangeEnd);
  assert.equal(lastCatalogSnapshot.selected_task_ref, v3Task.task_ref, 'R2-1: 同版新范围读取在途不覆盖已落定选中焦点');
  assert.equal(lastCatalogSnapshot.selected_segment_index, 0);
  const cancelRangeBtn = find(find(settledRangeTree, CatalogUI.Catalog).actions, 'button', props => props['aria-label'] === '取消计划读取');
  assert(cancelRangeBtn, 'R2-1: 同版改范围主读挂起时展示取消计划读取按钮');
  cancelRangeBtn.onClick();
  settledRangeTree = await settleFollow(settledRangePage, settledRangeProps);
  assert.equal(lastCatalogSnapshot.plan_ref, ref(3));
  assert.equal(lastCatalogSnapshot.range_start, settledRangeStart, 'R2-1: 取消新范围读取后快照保留原已落定范围');
  assert.equal(lastCatalogSnapshot.range_end, settledRangeEnd);
  assert.equal(lastCatalogSnapshot.selected_task_ref, v3Task.task_ref, 'R2-1: 取消新范围读取后快照保留原选中工序焦点');
  assert.equal(lastCatalogSnapshot.selected_segment_index, 0);
  WorkbenchNavigation.admit(ruleBoot, 'gantt', lastCatalogSnapshot);
  workspaceGate = null;
  settledRangePage.unmount();
  // B4-R0：TrialCatalog.latestOfficialPlanRef 请求 size=1 并复用 PlanSelectionModel.defaultPlan。
  {
    const tcReads = [];
    let tcPlans = [catalogPlan(7)];
    const tcContext = vm.createContext({ window: {}, React: hooks().React, AbortController, DOMException, __wbStubs: {
      'TrialAPI.js': {}, 'TrialControls.jsx': {}, 'WorkbenchTerms.js': {}, 'WorkbenchGuards.js': {}, 'WorkbenchReferences.jsx': { WorkbenchReference: 'ref' },
      'RunHistoryAPI.js': {}, 'RunCandidateAPI.js': {}, 'shared/session/query.js': { useQuery() {} },
      'shared/session/preview-session.js': { usePublishedPreview() {} }, 'shared/session/write-basis.js': { useWriteExpiry() {} },
      'PlanAPI.js': { async catalog(scope) { tcReads.push(JSON.parse(JSON.stringify(scope))); return { data: { plans: tcPlans } }; } }
    } });
    load(tcContext, 'PlanSelectionModel.js');
    const Tc = load(tcContext, 'TrialCatalog.jsx');
    assert.equal(await Tc.latestOfficialPlanRef(), ref(7));
    assert.deepEqual(tcReads, [{ collection: 'history', size: 1 }]);
    tcPlans = [];
    assert.equal(await Tc.latestOfficialPlanRef(), null);
  }
  }

  {
  const fileHooks = hooks(), sentTokens = [], preview = { can_confirm: true, preview_ref: 'preview', expires_at: new Date(Date.now() + 600000).toISOString(), write_context: { write_token: 'p'.repeat(32) }, rows: [], summary: { total: 3, changed: 3 } };
  const command = commandStub({ phase: 'idle', stale: false, error: null, isUnconfirmed: () => false, frozen: () => null, abandon() {}, clearRejection: () => true, runRefresh: fn => fn(),
    submit: (kind, action, ref, context) => { sentTokens.push(context.write_token); } });
  const fileStubs = { 'FieldControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error', Feedback: 'feedback' }, 'ResourceControls.jsx': { Button: 'button', Icon: 'icon' } };
  const fileContext = vm.createContext({ window: { addEventListener() {}, removeEventListener() {} }, __wbStubs: fileStubs, React: fileHooks.React, AbortController });
  let previewForms = [], downloadSnapshots = [], refreshCalls = 0, downloadStaleOnce = false;
  const xlsxBytes = new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0x00]);
  const { downloads } = browser(fileContext, routeFetch({
    'POST /api/workbench/v1/execution/files/preview': call => {
      // 导入预检只交文件：按工序永久编号核对当前正式计划，不带页面读票。
      previewForms.push(Array.from(call.body.keys()));
      return envelope(preview);
    },
    'POST /api/workbench/v1/execution/files/*': call => {
      downloadSnapshots.push([call.path.split('/').at(-1), call.body.snapshot_ref]);
      if (downloadStaleOnce) { downloadStaleOnce = false; return json(failure('snapshot_stale', '现场记录已变化，请刷新后重试。'), 409); }
      return file(xlsxBytes, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', { 'Content-Disposition': 'attachment; filename="field.xlsx"' });
    },
  }));
  load(fileContext, 'shared/ui/file-input.js');
  load(fileContext, 'shared/session/write-basis.js');
  load(fileContext, 'shared/session/useImportFlow.js');
  load(fileContext, 'shared/ui/ImportDialogShell.jsx');
  const FieldFiles = load(fileContext, 'FieldFiles.jsx');
  const fileProps = { command, scope: {}, snapshot: 'snapshot-1', onRefreshSnapshot: async () => 'snapshot-' + (++refreshCalls + 1), onClose() {}, reload: async () => {}, onImported() {} };
  const expandPure = node => {
    if (!node || typeof node !== 'object') return node;
    if (Array.isArray(node)) return node.map(expandPure);
    if (typeof node.type === 'function') return expandPure(node.type(node.props || {}));
    return node.props && node.props.children !== undefined ? { ...node, props: { ...node.props, children: expandPure(node.props.children) } } : node;
  };
  const renderFile = () => expandPure(fileHooks.render(() => FieldFiles(fileProps)));
  let fileTree = renderFile(); find(fileTree, 'input').onChange({ target: { files: [{ name: '报工.xlsx', size: 10 }] } }); fileTree = renderFile();
  await find(find(fileTree, 'modal').footer, 'button', props => props.children.includes('开始预检')).onClick(); fileTree = renderFile();
  assert.deepEqual(previewForms, [['file']]);
  assert(find(fileTree, 'p', props => props.children.includes('预检通过，尚未写入报工。')));
  // 确认送出 P1，被明确判过期：命令会话交出这次终拒（实际送出的票），预检会话按票撤下这份预检，只能重新预检。
  find(find(fileTree, 'modal').footer, 'button', props => props.children.includes('确认导入')).onClick();
  assert.deepEqual(sentTokens, ['p'.repeat(32)]);
  const staleImport = Object.assign(new Error('预检之后报工记录有变化，报工还没有写入。请点「重新预检」。'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] });
  Object.assign(command, { phase: 'rejected', stale: true, error: staleImport, rejection: Object.freeze({ writeToken: sentTokens.at(-1), error: staleImport }) });
  fileTree = renderFile(); fileHooks.flush();
  assert(!find(find(fileTree, 'modal').footer, 'button', props => props.children.includes('确认导入')), 'A rejected import must be prechecked again before another confirmation');
  assert(!find(fileTree, 'p', props => props.children.includes('预检通过，尚未写入报工。')), '确认被拒后不再显示预检通过');
  // 过期拒绝后重新预检照样只交文件，不续读页面快照。
  await find(find(fileTree, 'modal').footer, 'button', props => props.children.includes('重新预检')).onClick(); fileTree = renderFile();
  assert.equal(refreshCalls, 0); assert.deepEqual(previewForms, [['file'], ['file']]);
  // 服务端复用同串票时，重新预检发布的新预检不被已处理过的那笔拒绝连坐。
  assert.equal(find(find(fileTree, 'modal').footer, 'button', props => props.children.includes('确认导入')).disabled, false);
  Object.assign(command, { phase: 'idle', stale: false, error: null, rejection: null }); fileTree = renderFile();
  await find(fileTree, 'button', props => props.children.includes('重新预检')).onClick(); fileTree = renderFile();
  assert.equal(refreshCalls, 0); assert.equal(previewForms.length, 3);
  // MINOR 6: 确认被判过期后，下载模板先续读页面快照；导出沿用最新快照，遇 snapshot_stale 自动续读重试一次。
  await find(fileTree, 'button', props => props.children.includes('下载模板')).onClick(); fileTree = renderFile();
  assert.equal(refreshCalls, 1); assert.deepEqual(downloadSnapshots.at(-1), ['template', 'snapshot-2']);
  downloadStaleOnce = true;
  await find(fileTree, 'button', props => props.children.includes('导出当前范围')).onClick(); fileTree = renderFile();
  assert.equal(refreshCalls, 2); assert.deepEqual(downloadSnapshots.slice(-2), [['export', 'snapshot-2'], ['export', 'snapshot-3']]);
  assert.deepEqual(downloads.map(d => d.filename), ['field.xlsx', 'field.xlsx']);
  // 导入确收后按回执重读现场记录（reload）：读回进行中锁住全部关闭入口；读回成功自动关窗，导入提示只交回一次；
  // 读回失败留窗显示 SavedResult，手动关窗经 dismiss 补交一次提示后关窗。
  const imported = [], closes = [], reloads = [];
  let releaseReload = null, failReload = null;
  command.reset = () => true;
  Object.assign(fileProps, { onImported: (notice, permissions) => imported.push([notice, permissions]), onClose: () => closes.push('close'),
    reload: () => new Promise((resolve, reject) => { reloads.push(command.result.receipt_ref); releaseReload = () => failReload ? reject(failReload) : resolve(); }) });
  const importReceipt = receiptRef => ({ ok: true, result: 'committed', receipt_ref: receiptRef, replayed: false, warnings: [],
    data: { summary: { total: 3, changed: 2, unchanged: 1 }, machine_permissions_added: [] } });
  const settleFile = async () => { renderFile(); fileHooks.flush(); await turns(); return renderFile(); };
  const closeButton = tree => find(find(tree, 'modal').footer, 'button', props => props.children.includes('关闭'));
  command.phase = 'done'; command.result = importReceipt('r'.repeat(32)); fileTree = await settleFile();
  assert(!find(fileTree, 'p', props => props.children.includes('预检通过，尚未写入报工。')), '导入完成后不再显示预检通过');
  assert(find(fileTree, 'div', props => props.className === 'field-files-summary')); assert(find(fileTree, 'table'));
  assert.strictEqual(find(fileTree, 'feedback').command, command);
  // 窗内的结算状态只由 SavedResult 说；导入说明不画在窗内，读回成功的同一步交回宿主并请宿主关窗（失败手关经 dismiss 补交）。
  assert(find(fileTree, 'p', props => props.role === 'status' && props.children.includes('正在刷新现场记录…')));
  assert.deepEqual(reloads, ['r'.repeat(32)], '确收后按这张回执重读一次现场记录');
  assert.deepEqual([find(fileTree, 'modal').locked, closeButton(fileTree).disabled], [true, true], '读回进行中锁住全部关闭入口');
  assert.equal(await find(fileTree, 'modal').onClose(), false); assert.equal(await closeButton(fileTree).onClick(), false);
  assert.deepEqual([imported, closes], [[], []], '读回进行中关窗被拒，也不提前交付提示');
  // 读回成功：不等窗口再画一帧，结算回调里就把导入提示交回宿主并请宿主关窗，宿主随即卸下导入窗。
  releaseReload(); await turns();
  assert.deepEqual(imported, [['已导入报工文件（写入 2 行）', []]], '读回成功的同一步把导入提示与新增设备授权交回宿主');
  assert.deepEqual(closes, ['close'], '读回成功的同一步请宿主关窗');
  fileTree = await settleFile(); fileTree = await settleFile();
  assert.deepEqual([imported.length, closes.length, reloads.length], [1, 1, 1], '同一张回执只结算、交付一次');
  failReload = Object.assign(new Error('现场记录读取失败。'), { code: 'internal' });
  command.result = importReceipt('s'.repeat(32)); fileTree = await settleFile(); releaseReload(); fileTree = await settleFile();
  assert.deepEqual(reloads, ['r'.repeat(32), 's'.repeat(32)]);
  assert(find(fileTree, 'p', props => props.role === 'alert' && props.children.join('').startsWith('已保存成功，但现场记录还没刷新到最新。')), '读回失败留窗说明已保存');
  assert(find(fileTree, 'button', props => props.children.includes('刷新保存结果')));
  assert.deepEqual([find(fileTree, 'modal').locked, closeButton(fileTree).disabled, imported.length, closes.length], [false, false, 1, 1], '读回失败不自动关窗，关闭入口放开');
  assert.equal(await closeButton(fileTree).onClick(), true);
  assert.deepEqual(imported.at(-1), ['已导入报工文件（写入 2 行）', []]); assert.deepEqual([imported.length, closes.length], [2, 2], '手动关窗补交一次提示后关窗');
  await find(fileTree, 'modal').onClose();
  assert.deepEqual([imported.length, closes.length], [2, 3], '同一张回执的补交只发生一次');
  fileHooks.unmount();
  }

  // Result/constraint/preparation task selection uses the same guarded detail-opening action.
  const trialHooks = hooks(), trialData = { draft_ref: 'draft', base: { candidate_ref: 'c'.repeat(48) },
    base_identity: { candidate_ref: 'c'.repeat(48), kind: 'candidate', display_name: '候选 2', completeness: 'complete' }, name: '试调', status: 'editing',
    baseline: { version: null },
    baseline_freshness: { current: true, baseline: { plan_ref: null, version: null }, current_official: { plan_ref: null, version: null }, message: null },
    time_scope: { start: timeScope.range_start, end: timeScope.range_end }, comparison: {}, tasks: [], validation: { constraints_status: 'valid' },
    write_context: { write_token: 'w'.repeat(32), expires_at: null, capabilities: {}, blocked_reasons: [] } };
  let mayLeave = true, guardCalls = 0, trialCommands = { busy: false, isUnconfirmed: () => false, clearRejection() {} };
  const trialWindow = { addEventListener() {}, removeEventListener() {} };
  const trialStubs = { 'TrialAPI.js': {}, 'TrialContract.js': {},
    'TrialControls.jsx': { Button: 'button', ErrorBox: 'error', Modal: 'modal', Issues: 'issues' },
    'TrialSession.js': { useCommands: () => trialCommands }, 'shared/session/query.js': { useQuery: () => ({ result: { data: trialData, meta: {} }, loading: false, error: null }) },
    'WorkbenchGuards.js': { useDirtyGuard() {}, confirmLeave: async () => { guardCalls++; return mayLeave; } }, 'WorkbenchReferences.jsx': { default: 'reference', WorkbenchReference: 'reference' },
    'WorkbenchCaption.jsx': { useCaption() {} }, 'WorkbenchFormat.js': { dateTime: String, compactRange: () => '时间范围', rangeWithTitle: () => ({ text: '时间范围', title: '时间范围' }) }, 'WorkbenchTerms.js': { delivery_coverage: () => '', actions: { query_result: '查询结果' }, trial_draft_status: String, trial_constraint_status: String },
    'TrialCatalog.jsx': { Directory: 'trial-directory', Create: 'trial-create' }, 'TrialGantt.jsx': 'trial-gantt', 'TrialDetails.jsx': 'trial-details', 'TrialResults.jsx': { Summary: 'trial-summary', Results: 'trial-results' },
    'GanttPresentationUI.jsx': { ExpandableFrame: 'expandable-frame', Axis: 'axis' } };
  const trialContext = vm.createContext({ window: trialWindow, __wbStubs: trialStubs, React: trialHooks.React, document: { documentElement: {} } });
  const TrialWorkspace = load(trialContext, 'TrialWorkspace.jsx');
  trialCommands.ledger = mod(trialContext, 'shared/session/write-basis.js').createBasisLedger();
  const renderTrial = () => trialHooks.render(() => TrialWorkspace.TrialWorkspaceSession({ initialTarget: { draft_ref: 'draft' }, onTargetChange() {}, renderAdoption: () => null }));
  let trialTree = renderTrial(); assert(!find(trialTree, 'trial-details'), '首屏不展开试调详情');
  await find(trialTree, 'trial-gantt').onInspect('task-one', { side: 'original' }); trialTree = renderTrial();
  assert.equal(find(trialTree, 'trial-details').selected, 'task-one');
  assert.equal(find(trialTree, 'trial-details').selectedSide, 'original', 'Gantt original-side inspect opens details on original side');
  await find(trialTree, 'trial-details').onCollapse(); trialTree = renderTrial(); assert(!find(trialTree, 'trial-details'), '收起后不再显示试调详情');
  await find(trialTree, 'trial-results').onSelect('task-one'); trialTree = renderTrial();
  assert.equal(find(trialTree, 'trial-details').selected, 'task-one');
  assert.equal(find(trialTree, 'trial-details').selectedSide, 'current');
  mayLeave = false; await find(trialTree, 'trial-results').onSelect('task-two'); trialTree = renderTrial();
  assert.equal(find(trialTree, 'trial-details').selected, 'task-one');
  mayLeave = true; await find(trialTree, 'trial-details').onCollapse(); trialTree = renderTrial(); assert(!find(trialTree, 'trial-details'), '收起后不再显示试调详情');
  const beforeReopen = guardCalls; await find(trialTree, 'trial-results').onSelect('task-one'); trialTree = renderTrial();
  assert.equal(find(trialTree, 'trial-details').selected, 'task-one'); assert.equal(guardCalls, beforeReopen);
  {
    // 试调页的页面快照：打开的草稿或方案读取落定才写快照并发布侧栏，读取中或读取失败都不写（只留宿主写下的历史条目）；
    // 没有打开目标的列表页立即发布；带新建来源（base）进来、还没建出草稿时不写。包装层 navigate 把 options 原样交给壳层。
    const snapshotHooks = hooks(), trialSnapshots = [], trialBack = { view: 'gantt', context: { plan_ref: planA } };
    let trialRead = { result: null, loading: true, error: null };
    const snapshotContext = vm.createContext({ window: trialWindow, React: snapshotHooks.React, document: { documentElement: {} }, __wbStubs: { ...trialStubs,
      'TrialContract.js': { target() {} }, 'shared/session/query.js': { useQuery: () => trialRead },
      'WorkbenchPageContext.jsx': { useSnapshot: (value, ready) => trialSnapshots.push({ value: JSON.parse(JSON.stringify(value)), ready }) } } });
    const SnapshotTrial = load(snapshotContext, 'TrialWorkspace.jsx');
    const snapshotOf = initialTarget => {
      trialSnapshots.length = 0;
      snapshotHooks.render(() => SnapshotTrial.TrialWorkspaceSession({ initialTarget, onTargetChange() {}, renderAdoption: () => null }), JSON.stringify(initialTarget));
      return trialSnapshots.at(-1);
    };
    const draftTarget = { draft_ref: 'draft', return_to: trialBack };
    assert.equal(snapshotOf(draftTarget).ready, false, '草稿读取中不写快照');
    trialRead = { result: null, loading: false, error: Object.assign(new Error('试调草稿读取失败。'), { code: 'internal' }) };
    assert.equal(snapshotOf(draftTarget).ready, false, '草稿读取失败不写快照');
    trialRead = { result: { data: trialData, meta: {} }, loading: false, error: null };
    assert.deepEqual(snapshotOf(draftTarget), { value: { draft_ref: 'draft', return_to: trialBack }, ready: true }, '草稿读取落定后写快照，带上返回链');
    trialRead = { result: null, loading: true, error: null };
    assert.deepEqual(snapshotOf({}), { value: {}, ready: true }, '没有打开目标的列表页立即发布');
    assert.equal(snapshotOf({ base: { plan_ref: planA } }).ready, false, '带新建来源进来、还没建出草稿时不写快照');
    snapshotHooks.unmount();
    const shellNavigations = [], returnBack = { returnBack: true };
    const wrapped = SnapshotTrial.WorkbenchTrialWorkspace({ initialTarget: draftTarget, onNavigate: (...args) => shellNavigations.push(args), renderAdoption: () => null, onTargetChange() {} });
    wrapped.props.onNavigate('gantt', { plan_ref: planA }, returnBack); wrapped.props.onNavigate('history', { source: 'run_history' }, returnBack);
    assert.deepEqual(JSON.parse(JSON.stringify(shellNavigations)), [['gantt', { plan_ref: planA, return_to: trialBack }, returnBack], ['history', { source: 'run_history' }, returnBack]],
      '试调页跳转沿用试调的返回链，回到历史走势本身时不挂');
    assert(shellNavigations.every(args => args[2] === returnBack), '包装层把 navigate 的 options 原样交给壳层');
  }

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
  resourceForms.SavedNotice = 'resource-saved-notice'; resourceForms.savedNotice = (kind, operation, result, issues) => ({ kind, operation, receipt: result.receipt_ref, issues });
  const resourceTables = () => null; resourceTables.Pager = 'resource-pager';
  const resourceContract = { nodes: { machine: { kind: 'machine', label: '设备', chain: 'internal' }, operator: { kind: 'operator', label: '人员', chain: 'internal' } },
    statuses: { machine: [], operator: [] }, object: value => value !== null && typeof value === 'object' && !Array.isArray(value),
    own: (value, key) => Object.prototype.hasOwnProperty.call(value, key), query: value => value,
    blocked: () => '',
    stale: error => !!error && ['stale_write', 'snapshot_stale'].includes(error.code) };
  const resourceWindow = { addEventListener() {}, removeEventListener() {} };
  const resourceStubs = { 'resource-contract.js': resourceContract, 'ResourceControls.jsx': { Button: 'button', Icon: 'icon', ErrorBox: 'error', Issues: 'issues', Modal: 'modal' },
    'ResourceForms.jsx': resourceForms, 'ResourceTables.jsx': resourceTables, 'ResourceRail.jsx': 'resource-rail', 'ResourceMetrics.jsx': 'resource-metrics',
    'ResourceTableFilterModel.js': { rules: filters => filters }, 'WorkbenchPageContext.jsx': { useSnapshot: (...args) => resourceSnapshots.push(args) } };
  const resourceContext = vm.createContext({ window: resourceWindow, __wbStubs: resourceStubs, React: resourceHooks.React, AbortController, DOMException });
  withTransport(resourceContext, resourceRoutes); load(resourceContext, 'shared/session/command-session.js'); const ResourceAPI = load(resourceContext, 'resource-api.js'); ResourceAPI.useCounts = () => ({ summary: { reload() {}, reloadAndWait: async () => {} } });
  const ResourceWorkspace = load(resourceContext, 'ResourceWorkspace.jsx');
  const opReadView = ResourceWorkspace.navigation({ source: 'production', kind: 'operator', read_view: {
    scope: { query: '', status: '', page: 1, size: 20, sort: 'max_concurrent_machines', direction: 'desc', column_filters: { max_concurrent_machines: { mode: 'include', values: ['2'] } } },
    selected_refs: [], sort_active: true, detail: null } });
  assert.equal(opReadView.error, undefined, 'operator read_view 必须允许按 max_concurrent_machines 排序与列筛选');
  assert.equal(opReadView.context.read_view.scope.sort, 'max_concurrent_machines');
  const badMachineReadView = ResourceWorkspace.navigation({ source: 'production', kind: 'machine', read_view: {
    scope: { query: '', status: '', page: 1, size: 20, sort: 'max_concurrent_machines', direction: 'asc' },
    selected_refs: [], sort_active: true, detail: null } });
  assert(badMachineReadView.error, 'machine read_view 必须拒绝不属于设备的 max_concurrent_machines 列');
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
  assert.deepEqual(resourceRequests.slice(2).map(value => [value.kind, value.page, value.snapshot_ref]), [['machine', 1, null], ['machine', 2, resourceSnapshot('machine')]],
    'Saving a related operator refreshes only the visible current machine list via page 1 ticket then page 2 without an unconsumed operator list read');
  assert.deepEqual(resourceDetails, [{ kind: 'machine', ref: machineRef }, { kind: 'operator', ref: operatorRef }, { kind: 'operator', ref: operatorRef }]);
  assert.equal(find(resourceTree, resourceForms), null, 'The saved form closes once its receipt refresh succeeds');
  assert.deepEqual(find(resourceTree, 'resource-saved-notice').notice, { kind: 'operator', operation: 'update', receipt: 'd'.repeat(32), issues: undefined },
    'The host reports the saved receipt after the list and the saved record are read again');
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
    load(context, 'shared/session/command-session.js'); const OpResourceAPI = load(context, 'resource-api.js'); OpResourceAPI.useCounts = () => ({ summary: { reload() {}, reloadAndWait: async () => {} } });
    const OpForms = load(context, 'ResourceForms.jsx').ResourceForms;
    const OpWorkspace = load(context, 'ResourceWorkspace.jsx');
    const ref = '3'.repeat(48), supplierRef = '4'.repeat(48), requests = [], details = [], saved = [], writes = [];
    const writeContext = { write_token: 'op-type-token', capabilities: { 'op_type.create': true, 'op_type.update': true, 'op_type.delete': true }, blocked_reasons: [] };
    const makeEntity = (kind, fields = {}) => ({ ref: kind === 'supplier' ? supplierRef : ref, business_code: kind === 'supplier' ? 'SUPPLIER' : 'F01-BOTH',
      label: kind === 'supplier' ? '供应商' : '两用工种', status: kind === 'supplier' ? 'active' : null, fields, relationships: {}, issues: [], write_context: writeContext });
    let entity = existing ? makeEntity('op_type', { category: 'both', default_merge_mode: 'separate', remark: '原备注' }) : null;
    const snapshot = () => String(requests.length).padStart(32, '0');
    // 保存后的详情重读可以安排一次失败，或先挂起、由用例决定何时应答。
    let failDetail = false, heldDetail = null, heldAnswer = null;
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
      if (failDetail) { failDetail = false; throw new Error('detail read failed'); }
      const answer = () => envelope(kind === 'supplier' ? makeEntity('supplier') : entity, { snapshot_ref: snapshot() });
      if (!heldDetail) return answer();
      heldAnswer = heldDetail.then(answer); return heldAnswer;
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
    async function send() { await find(form(), 'form').onSubmit({ preventDefault() {}, currentTarget: { elements: [] } }); await settle(); }
    // 读回成功即关窗：编辑窗消失，宿主给出这次回执的保存提示。
    async function submit() { await send(); assert.equal(editor(), null, 'The saved form closes once its receipt refresh succeeds'); return find(tree, OpForms.SavedNotice).notice; }
    const anyProps = (node, matches) => { if (!node || !node.props) return null; if (matches(node.props)) return node.props; for (const child of node.props.children.flat(Infinity)) { const result = anyProps(child, matches); if (result) return result; } return null; };
    await settle();
    return { Forms: OpForms, SavedResult: mod(context, 'shared/ui/SavedResult.jsx').SavedResult, ref, requests, details, writes, editor, form, change, send, submit, settle,
      notice: () => find(tree, OpForms.SavedNotice), failNextDetail: () => { failDetail = true; },
      // 等挂起的读回应答完、读回流程走完再看界面。
      answered: async () => { await heldAnswer; await settle(); await settle(); },
      holdDetail: () => { let release; heldDetail = new Promise(resolve => { release = resolve; }); return () => { heldDetail = null; release(); }; },
      create: async () => { anyProps(tree, props => typeof props.onCreate === 'function').onCreate(); await settle(); formHooks = hooks(); },
      edit: async () => { find(tree, tables).onOpen(initialNode === 'supplier' ? supplierRef : ref); await settle();
        if (initialNode === 'supplier') { find(tree, OpForms.Detail).onRelated('op_type', ref, 'external'); await settle(); }
        find(tree, OpForms.Detail).onEdit(); await settle(); formHooks = hooks(); },
      // 单条删除没有勾选，危险色的「确认删除」直接提交。
      remove: async () => { find(tree, tables).onOpen(ref); await settle(); find(tree, OpForms.Detail).onDelete(); await settle(); formHooks = hooks();
        assert.equal(find(form(), 'input', props => props.type === 'checkbox'), null, 'Single delete has no acknowledgement checkbox'); },
      dispose: () => { workspaceHooks.unmount(); if (formHooks) formHooks.unmount(); }
    };
  }
  for (const [node, category] of [['op_int', 'internal'], ['op_ext', 'external']]) {
    const both = await opTypeWorkspace(node);
    await both.create(); both.change('business_code', 'F01-BOTH'); both.change('label', '两用工种'); both.change('category', 'both');
    const created = await both.submit();
    assert.equal(both.writes.at(-1).input.fields.category, 'both');
    assert.deepEqual([created.message, both.details.at(-1)], ['保存已完成。', { kind: 'op_type', ref: both.ref }], 'Create reads the saved record back before closing');
    await both.edit(); assert.equal(both.editor().category, category, 'Entering edit preserves the source list for a both entity');
    await find(both.form(), 'Button', props => [].concat(props.children).includes('刷新最新资料')).onClick(); await both.settle(); assert.equal(both.editor().category, category, 'Context reload preserves the source list');
    both.change('label', '已更新的两用工种'); const updated = await both.submit();
    assert.deepEqual([updated.message, both.details.at(-1)], ['保存已完成。', { kind: 'op_type', ref: both.ref }]);
    await both.remove(); const detailReads = both.details.length; const removed = await both.submit();
    assert.deepEqual([removed.message, both.details.length], ['删除已完成。', detailReads], 'Delete closes after the list refresh without reading the removed record');
    assert.deepEqual(both.requests.map(request => request.category), Array(both.requests.length).fill(category));
    assert.deepEqual(both.writes.map(write => write.action), ['create', 'update', 'delete']); both.dispose();
  }
  {
    // 保存自动关窗：读回失败时窗口保持，显示已确认的回执与「刷新保存结果」，重读成功再关窗，不重新提交；
    // 读回途中关窗被拒，读回落定后自动关窗并给保存提示；之后新开的窗口没有回执要结算。
    const flow = await opTypeWorkspace('op_ext');
    await flow.create(); flow.change('business_code', 'F02-EXT'); flow.change('label', '外协工种'); flow.change('category', 'external');
    flow.failNextDetail(); await flow.send();
    assert(flow.editor() && flow.editor().settlement.error, 'A failed readback keeps the saved form open with the failure');
    assert.equal(flow.editor().command.phase, 'done', 'The open form still shows the confirmed receipt');
    assert.equal(flow.notice(), null, 'No saved notice before the readback succeeds');
    const writesBeforeRetry = flow.writes.length, retry = find(flow.form(), flow.SavedResult);
    assert.equal(retry.settlement.error, flow.editor().settlement.error);
    // 重读要等下一次渲染提交后才发出，先触发再推进渲染。
    retry.settlement.retry(); await flow.settle();
    assert.equal(flow.editor(), null, 'Refreshing the saved result closes the form once the readback succeeds');
    assert.equal(flow.writes.length, writesBeforeRetry, 'Refreshing the saved result does not resend the write');
    assert.equal(flow.notice().notice.message, '保存已完成。');
    await flow.edit(); flow.change('label', '慢读外协工种'); const release = flow.holdDetail(); await flow.send();
    assert.equal(flow.editor().settlement.loading, true, 'The readback is still pending');
    flow.editor().onClose(); await flow.settle(); assert(flow.editor(), 'Closing is refused while the readback is pending');
    assert.equal(flow.editor().settlement.loading, true);
    release(); await flow.answered();
    assert.equal(flow.editor(), null, 'The pending readback closes the form once it lands');
    assert.equal(flow.notice().notice.message, '保存已完成。');
    await flow.create(); const fresh = flow.editor().settlement;
    assert.deepEqual([fresh.loading, fresh.done, fresh.error], [false, false, null], 'The new window has no receipt to settle');
    flow.dispose();
  }
  {
    // 批次保存自动关窗：编辑窗确收后宿主按该次回执重读列表与打开的批次，读取成功即关窗并给可关闭的保存提示；
    // 读取失败时窗口保持，「刷新保存结果」只重读不重提交；读回途中关窗被拒，读回落定后自动关窗；之后新开的编辑窗没有回执要结算。
    const batchHooks = hooks(), batchRef = '5'.repeat(48);
    const batchContext = vm.createContext({ window: { crypto: { getRandomValues: bytes => bytes.fill(5) }, addEventListener() {}, removeEventListener() {} },
      __wbStubs: { 'ResourceControls.jsx': Object.fromEntries(['Button', 'Icon', 'Modal', 'ErrorBox', 'Issues', 'Pager', 'Field'].map(name => [name, name])),
        'WorkbenchGuards.js': { useDirtyGuard: () => 'batch-guard', confirmLeave: async () => true },
        'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ unlockSidebar() {}, consumeEntry() {} }) },
        'BatchDetail.jsx': 'batch-detail', 'BatchTable.jsx': 'batch-table', 'BatchForms.jsx': { BaseEditor: 'batch-base-editor', Preview: 'batch-preview' },
        'BatchOperationEditor.jsx': 'batch-operation-editor', 'BatchMaterialEditor.jsx': 'batch-material-editor', 'BatchFiles.jsx': 'batch-files' },
      React: batchHooks.React, AbortController, DOMException });
    let listFails = 0, heldList = null, receipts = 0;
    const reads = { list: 0, detail: 0 }, writes = [], batchToken = { write_token: 'batch-token', capabilities: { 'batch.update': true, 'batch.create': true }, blocked_reasons: [] };
    withTransport(batchContext, {
      'POST /api/workbench/v1/entities/batch/query': async () => {
        reads.list++;
        if (listFails) { listFails--; throw new Error('list read failed'); }
        if (heldList) await heldList;
        return envelope({ entities: [], create_context: batchToken, page: { number: 1, size: 20, total: 0, pages: 1 } });
      },
      'GET /api/workbench/v1/entities/batch/*': () => { reads.detail++; return envelope({ ref: batchRef, business_code: 'B-SAVE', label: '批次', write_context: batchToken }); },
      'POST /api/workbench/v1/entities/batch/*/update': call => {
        writes.push(call.body.input); receipts++;
        return { ok: true, result: 'committed', receipt_ref: String(receipts).padStart(32, 'e'), replayed: false, warnings: [], data: { entity_ref: batchRef } };
      }
    });
    const BatchSavedForms = load(batchContext, 'ResourceForms.jsx'), { BatchWorkspace } = load(batchContext, 'BatchWorkspace.jsx');
    let batchTree;
    const renderBatch = () => { batchTree = batchHooks.render(() => BatchWorkspace({ initialContext: { entity_ref: batchRef }, onNav() {} })); batchHooks.flush(); return batchTree; };
    const settleBatch = async () => { for (let n = 0; n < 6; n++) { renderBatch(); await new Promise(resolve => setImmediate(resolve)); } return renderBatch(); };
    const baseEditor = () => find(batchTree, 'batch-base-editor'), savedNotice = () => find(batchTree, BatchSavedForms.SavedNotice);
    async function saveBatch(remark) {
      const current = baseEditor();
      await current.command.submit('batch', 'update', batchRef, current.basis.current.data.write_context, { fields: { remark } });
      renderBatch(); assert.equal(baseEditor().command.phase, 'done');
      // 宿主按确收回执自己结算，重读要等下一次渲染提交后才发出。
      await settleBatch();
    }
    await settleBatch(); find(batchTree, 'batch-detail').onEdit(); renderBatch();
    const readsBefore = { ...reads }; await saveBatch('保存后关窗');
    assert.equal(baseEditor(), null, 'The saved batch editor closes once the list and the opened batch are read again');
    assert.deepEqual([reads.list - readsBefore.list, reads.detail - readsBefore.detail], [1, 1]);
    assert.equal(savedNotice().notice.message, '保存已完成。');
    savedNotice().onClose(); renderBatch(); assert.equal(savedNotice(), null, 'The saved notice can be dismissed');
    find(batchTree, 'batch-detail').onEdit(); renderBatch(); listFails = 1; await saveBatch('读回失败');
    assert(baseEditor() && baseEditor().settlement.error, 'A failed readback keeps the batch editor open with the failure');
    assert.equal(baseEditor().command.phase, 'done', 'The batch editor still shows the confirmed receipt'); assert.equal(savedNotice(), null);
    const batchWrites = writes.length; baseEditor().settlement.retry(); await settleBatch();
    assert.equal(baseEditor(), null, 'Refreshing the saved result closes the batch editor after the readback succeeds');
    assert.equal(writes.length, batchWrites, 'Refreshing the saved result does not resend the batch write');
    assert.equal(savedNotice().notice.message, '保存已完成。');
    find(batchTree, 'batch-detail').onEdit(); renderBatch();
    let releaseList; heldList = new Promise(resolve => { releaseList = resolve; }); await saveBatch('慢读');
    assert.equal(baseEditor().settlement.loading, true, 'The batch readback is still pending');
    savedNotice().onClose(); baseEditor().onClose(); renderBatch(); assert(baseEditor(), 'Closing is refused while the batch readback is pending');
    assert.equal(savedNotice(), null, 'No saved notice before the readback lands');
    heldList = null; releaseList(); await settleBatch(); await settleBatch();
    assert.equal(baseEditor(), null, 'The pending readback closes the batch editor once it lands');
    assert.equal(savedNotice().notice.message, '保存已完成。');
    find(batchTree, 'batch-detail').onEdit(); renderBatch(); assert(baseEditor(), 'A new batch editor opens');
    const freshBatch = baseEditor().settlement;
    assert.deepEqual([freshBatch.loading, freshBatch.done, freshBatch.error, baseEditor().command.phase], [false, false, null, 'idle']);
    batchHooks.unmount();
  }
  {
    // 工艺详情「用此零件新增批次」：批次页列表读到后只打开一次新增窗并预选这道零件；取消、刷新列表都不会再弹，
    // 页面记忆里没有这个键，开窗后立即从当前历史条目剥掉（consumeEntry），F5 或返回本页都不会再弹；坏的零件引用直接报失效、不开窗。
    const createHooks = hooks(), partRef = '8'.repeat(48), consumed = [];
    const createContext = vm.createContext({ window: { crypto: { getRandomValues: bytes => bytes.fill(8) }, addEventListener() {}, removeEventListener() {} },
      __wbStubs: { 'ResourceControls.jsx': Object.fromEntries(['Button', 'Icon', 'Modal', 'ErrorBox', 'Issues', 'Pager', 'Field'].map(name => [name, name])),
        'WorkbenchGuards.js': { useDirtyGuard: () => 'batch-guard', confirmLeave: async () => true },
        'WorkbenchPageContext.jsx': { useSnapshot: value => remembered.push(value), usePageLocate: () => ({ unlockSidebar() {}, consumeEntry: keys => consumed.push(keys) }) },
        'BatchDetail.jsx': 'batch-detail', 'BatchTable.jsx': 'batch-table', 'BatchForms.jsx': { BaseEditor: 'batch-base-editor', Preview: 'batch-preview' },
        'BatchOperationEditor.jsx': 'batch-operation-editor', 'BatchMaterialEditor.jsx': 'batch-material-editor', 'BatchFiles.jsx': 'batch-files' },
      React: createHooks.React, AbortController, DOMException });
    const remembered = [];
    let listReads = 0;
    const scheduledRef = '4'.repeat(48);
    withTransport(createContext, { 'POST /api/workbench/v1/entities/batch/query': () => {
      listReads++;
      return envelope({ entities: [], create_context: { write_token: 'create-token', capabilities: { 'batch.create': true }, blocked_reasons: [] }, page: { number: 1, size: 20, total: 0, pages: 1 } });
    }, 'GET /api/workbench/v1/entities/batch/*': () => envelope({ ref: scheduledRef, business_code: 'B-RUN', label: '去排产批次', write_context: { write_token: 'detail-token', capabilities: {}, blocked_reasons: [] } }) });
    const { BatchWorkspace: CreateWorkspace } = load(createContext, 'BatchWorkspace.jsx');
    let createTree, createInitial = { create_part_ref: partRef };
    const renderCreate = () => { createTree = createHooks.render(() => CreateWorkspace({ initialContext: createInitial, onNav() {} })); createHooks.flush(); return createTree; };
    const settleCreate = async () => { for (let n = 0; n < 6; n++) { renderCreate(); await new Promise(resolve => setImmediate(resolve)); } return renderCreate(); };
    const createEditor = () => find(createTree, 'batch-base-editor');
    renderCreate(); renderCreate(); assert.equal(createEditor(), null, 'The preset create editor waits until the batch list is read');
    assert.deepEqual(consumed, [], 'The preset part stays in the history entry until the editor opens');
    await settleCreate();
    assert.deepEqual([createEditor().creating, createEditor().partRef], [true, partRef], 'The create editor opens with the part from the process page');
    assert.equal(JSON.stringify(consumed), JSON.stringify([['create_part_ref']]), 'Opening the preset editor consumes the one-shot intent from the history entry once');
    assert(remembered.every(value => !('create_part_ref' in value)), 'Page memory never keeps the preset part');
    createEditor().onClose(); await settleCreate();
    assert.equal(createEditor(), null, 'Cancelling the preset create editor does not reopen it');
    const readsBeforeRetry = listReads; find(createTree, 'batch-table').onRetry(); await settleCreate();
    assert(listReads > readsBeforeRetry, 'The list is read again');
    assert.equal(createEditor(), null, 'Refreshing the list does not reopen the preset create editor');
    assert.equal(consumed.length, 1, 'Cancelling or refreshing does not consume the entry again');
    find(createTree, 'Button', props => [].concat(props.children).includes('新增批次')).onClick(); renderCreate();
    assert.deepEqual([createEditor().creating, createEditor().partRef], [true, undefined], 'The ordinary create button has no preset part');
    createHooks.unmount();
    const badHooks = hooks(); createContext.React = badHooks.React; createInitial = { create_part_ref: 'bad-ref' };
    const { BatchWorkspace: BadWorkspace } = mod(createContext, 'BatchWorkspace.jsx');
    let badTree = badHooks.render(() => BadWorkspace({ initialContext: createInitial, onNav() {} })); badHooks.flush();
    await new Promise(resolve => setImmediate(resolve)); badTree = badHooks.render(() => BadWorkspace({ initialContext: createInitial, onNav() {} }));
    assert.match(find(badTree, 'ErrorBox', props => props.error).error.message, /^要新增批次的零件已失效/);
    assert.equal(find(badTree, 'batch-base-editor'), null, 'A broken preset part opens no editor');
    badHooks.unmount();

    // 批次详情「去排产」：复用排产范围 batch_refs 只排这一个批次；返回信封带回这个批次、原列表筛选和本页的来处，回来后仍能返回值班台。
    const dashboardBack = { view: 'dashboard', context: { scope: { category: 'all' }, tab: 'items' } }, scheduled = [];
    const filteredView = { scope: { query: 'B-R', status: 'pending' }, selected_refs: [], entity_ref: scheduledRef, sort_state: null };
    const visit = async initialContext => {
      const visitHooks = hooks(); createContext.React = visitHooks.React;
      const { BatchWorkspace: VisitWorkspace } = mod(createContext, 'BatchWorkspace.jsx');
      let tree; const render = () => { tree = visitHooks.render(() => VisitWorkspace({ initialContext, onNav: (...args) => scheduled.push(args) })); visitHooks.flush(); return tree; };
      for (let n = 0; n < 6; n++) { render(); await new Promise(resolve => setImmediate(resolve)); }
      return { tree: render(), unmount: visitHooks.unmount };
    };
    const detailVisit = await visit({ read_view: filteredView, return_to: dashboardBack });
    find(detailVisit.tree, 'batch-detail').onSchedule(); detailVisit.unmount();
    const [[runView, runContext]] = scheduled;
    assert.equal(runView, 'run');
    assert.equal(JSON.stringify(runContext.scope), JSON.stringify({ source: 'production', batch_refs: [scheduledRef] }), 'Only the opened batch is scheduled');
    assert.equal(runContext.return_to.view, 'batches');
    assert.equal(runContext.return_to.context.read_view.entity_ref, scheduledRef, 'Returning reopens the same batch');
    assert.deepEqual([runContext.return_to.context.read_view.scope.query, runContext.return_to.context.read_view.scope.status], ['B-R', 'pending'], 'Returning keeps the list filter');
    assert.equal(JSON.stringify(runContext.return_to.context.return_to), JSON.stringify(dashboardBack), 'Returning keeps where the batch page came from');
    WorkbenchNavigation.admit(ruleBoot, 'run', runContext);
    const backVisit = await visit(runContext.return_to.context);
    assert.equal(find(backVisit.tree, 'batch-detail') !== null, true, 'The batch page reopens the batch detail');
    backVisit.unmount();
    // 排产检查页：从批次详情进来时工具栏有「返回批次」，按返回信封回到原批次；没有来处时不显示。
    const runHooks = hooks(), runLinks = [];
    const runPageContext = vm.createContext({ window: {}, React: runHooks.React, AbortController, DOMException,
      __wbStubs: { 'RunJobControls.jsx': { default: { Button: 'button' } }, 'PreflightWorkspace.jsx': { default: 'preflight-workspace' },
        ...Object.fromEntries(['RunCandidateWorkspace.jsx', 'RunAdoptionAction.jsx', 'RunJobPanel.jsx', 'RunHistoryWorkspace.jsx', 'PlanWorkspace.jsx'].map(name => [name, { default: name }])) } });
    const { RunWorkspace } = load(runPageContext, 'SchedulingWorkspace.jsx');
    const backButton = page => find(page.props.actions, 'button', props => [].concat(props.children).includes('返回批次'));
    const fromBatch = RunWorkspace({ variant: 'preflight', initialContext: runContext, onNavigate: (...args) => runLinks.push(args) });
    assert.equal(fromBatch.type, 'preflight-workspace');
    backButton(fromBatch).onClick();
    assert.equal(JSON.stringify(runLinks), JSON.stringify([['batches', runContext.return_to.context]]), 'Returning lands on the batch the run was opened from');
    assert.equal(backButton(RunWorkspace({ variant: 'preflight', initialContext: {}, onNavigate() {} })), null, 'Without a batch source there is no return button');

    // 新增窗按预选零件同时建草稿和未改动基线：预选本身不算未保存修改，改成别的零件才算。
    const formHooks = hooks(), guardDirty = [];
    const formContext = vm.createContext({ window: {}, React: formHooks.React, AbortController, DOMException,
      __wbStubs: { 'ResourceControls.jsx': { ...Object.fromEntries(['Button', 'Modal', 'ErrorBox', 'Issues'].map(name => [name, name])), focusFirstInvalid: () => false },
        'BatchControls.jsx': { BaseFields: 'base-fields', display: String, rawDateEntry: () => null, rawDateEntries: () => null },
        'WorkbenchGuards.js': { useDirtyGuard: options => { guardDirty.push(options.dirty); return 'form-guard'; }, confirmLeave: async () => true },
        'ResourceForms.jsx': { Feedback: 'feedback' }, 'WorkbenchReferences.jsx': { WorkbenchReference: 'reference' },
        'shared/session/query.js': { useQuery: () => ({ result: envelope({ parts: [{ ref: partRef, business_code: 'P-08', label: '预选零件' }, { ref: '9'.repeat(48), business_code: 'P-09', label: '别的零件' }] }), error: null, loading: false }) },
        'shared/session/preview-session.js': { useGuardedRun: () => ({ loading: false, run() {} }) }, 'BatchAPI.js': {} } });
    const { BaseEditor } = load(formContext, 'BatchForms.jsx');
    const formCommand = commandStub({ phase: 'idle', busy: false, refreshing: false, unconfirmed: false, error: null, result: null, clearRejection() {}, reset: () => true });
    const createBasis = { current: envelope({ entities: [], create_context: { write_token: 'create-token', capabilities: { 'batch.create': true }, blocked_reasons: [] } }), loadFailed: false, usable: () => true, publish() {}, fail() {} };
    const renderForm = extra => formHooks.render(() => BaseEditor({ creating: true, basis: createBasis, subjectRetired: false, command: formCommand, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {} }, ...extra }), extra.partRef || 'plain');
    let formTree = renderForm({ partRef });
    assert.equal(find(formTree, 'base-fields').value.part_ref, partRef, 'The draft starts with the preset part');
    assert.equal(guardDirty.at(-1), false, 'The preset part alone is not an unsaved change');
    const presetFields = find(formTree, 'base-fields'); presetFields.setValue({ ...presetFields.value, part_ref: '9'.repeat(48) }); formTree = renderForm({ partRef });
    assert.equal(guardDirty.at(-1), true, 'Choosing another part is an unsaved change');
    formTree = renderForm({});
    assert.deepEqual([find(formTree, 'base-fields').value.part_ref, guardDirty.at(-1)], ['', false], 'The ordinary create editor starts without a part');
    formHooks.unmount();
  }
  {
    // 外协收发视图：挂现有外协组件，把 outsourcing_ref 与 return_to 交给 OutsourcingWorkspace 以接页面记忆协议；
    // 从值班台进来时「返回值班台」按 return_to 回到离开时的值班台位置，没有来处时不显示返回。
    const shellHooks = hooks(), stubbed = ['DashboardWorkspace.jsx', 'SystemLive.jsx', 'ResourceLive.jsx', 'BatchWorkspace.jsx', 'SchedulingWorkspace.jsx',
      'ReportWorkspace.jsx', 'ReviewWorkspace.jsx', 'CalibrationWorkspace.jsx', 'MasterOverviewWorkspace.jsx', 'FieldWorkspace.jsx', 'ActualGanttWorkspace.jsx',
      'TrialWorkspace.jsx', 'TrialAdoptionAction.jsx', 'WorkbenchControlStyles.jsx', 'WorkbenchControls.jsx', 'WorkbenchNumberControls.jsx', 'WorkbenchGuardHost.jsx',
      'WorkbenchBoundary.jsx', 'WorkbenchCaption.jsx', 'WorkbenchPageContext.jsx', 'WorkbenchScrollShadows.js', 'shared/runtime/theme.js'];
    const shellContext = vm.createContext({ window: { addEventListener() {}, removeEventListener() {} }, React: shellHooks.React,
      __wbStubs: { ...Object.fromEntries(stubbed.map(name => [name, { default: name }])), 'OutsourcingWorkspace.jsx': { default: 'outsourcing-workspace' },
        'ResourceControls.jsx': { Button: 'button', Icon: 'icon', default: { Button: 'button', Icon: 'icon' } } } });
    const { OutsourcingView } = load(shellContext, 'shell/main.jsx'), outsourcingRef = '6'.repeat(48), navigations = [];
    const dashboardPlace = { scope: { category: 'external' }, tab: 'items', item_ref: '7'.repeat(48), history_page: 1 };
    const returnTo = { view: 'dashboard', context: dashboardPlace };
    const located = shellHooks.render(() => OutsourcingView({ initialContext: { outsourcing_ref: outsourcingRef, return_to: returnTo },
      onNavigate: (...args) => navigations.push(args) }));
    assert.deepEqual(Object.keys(find(located, 'outsourcing-workspace')).filter(key => key !== 'children').sort(), ['batchRef', 'operationRef', 'outsourcingRef', 'returnTo']);
    assert.equal(find(located, 'outsourcing-workspace').outsourcingRef, outsourcingRef, 'The view locates the registration it was opened for');
    assert.deepEqual(find(located, 'outsourcing-workspace').returnTo, returnTo, 'The view passes return_to so page memory keeps the return target');
    find(located, 'button', props => [].concat(props.children).includes('返回值班台')).onClick();
    assert.deepEqual(navigations, [['dashboard', dashboardPlace]], 'Returning lands on the original handling item');
    const fromSidebar = shellHooks.render(() => OutsourcingView({ initialContext: {}, onNavigate() {} }));
    assert.equal(find(fromSidebar, 'outsourcing-workspace').outsourcingRef, undefined, 'Opening from the sidebar shows the registration list');
    assert.equal(find(fromSidebar, 'outsourcing-workspace').returnTo, undefined, 'Opening from the sidebar carries no return target');
    assert.equal(find(fromSidebar, 'button'), null, 'Without a source page there is no return button');
    shellHooks.unmount();

    // 外协页记忆快照准入：切选、收起省略 outsourcing_ref、纯空对象都合法；保留 return_to 时同样合法。
    const refA = 'a'.repeat(48), refB = 'b'.repeat(48);
    WorkbenchNavigation.admit(ruleBoot, 'outsourcing', { outsourcing_ref: refA, return_to: returnTo });
    WorkbenchNavigation.admit(ruleBoot, 'outsourcing', { outsourcing_ref: refB, return_to: returnTo });
    WorkbenchNavigation.admit(ruleBoot, 'outsourcing', { return_to: returnTo });
    WorkbenchNavigation.admit(ruleBoot, 'outsourcing', { outsourcing_ref: refB });
    WorkbenchNavigation.admit(ruleBoot, 'outsourcing', { batch_ref: refA, operation_ref: refB, return_to: returnTo });
    WorkbenchNavigation.admit(ruleBoot, 'outsourcing', {});
  }
  {
    // 设备、人员、供应商的编辑窗也有备注框：草稿带出原备注，改了才进写入载荷，清空就写 null；没改备注时不带它。
    const remarkHooks = hooks(), remarkSubmits = [];
    const remarkContext = vm.createContext({ window: {}, React: remarkHooks.React, AbortController, DOMException,
      __wbStubs: { 'ResourceControls.jsx': { ...Object.fromEntries(['Button', 'Icon', 'ErrorBox', 'Issues', 'Status', 'Modal', 'Choice', 'Relation', 'Field'].map(name => [name, name])), focusFirstInvalid() {} },
        'WorkbenchGuards.js': { useDirtyGuard: () => 'remark-form', confirmLeave: async () => true }, 'ResourceDetailRelations.jsx': 'detail-relations',
        'shared/session/preview-session.js': { useGuardedRun: () => ({ loading: false, run() {} }) } } });
    const RemarkForms = load(remarkContext, 'ResourceForms.jsx').ResourceForms;
    const remarkCommand = commandStub({ phase: 'idle', busy: false, refreshing: false, unconfirmed: false, error: null, result: null, clearRejection() {}, reset: () => true,
      submit: async (...args) => { remarkSubmits.push(JSON.stringify(args[4])); } });
    const remarkToken = { write_token: 'remark-token', capabilities: {}, blocked_reasons: [] };
    const remarkRelations = { machine: { op_type_refs: [], group_ref: null }, operator: { skill_refs: [], shift_profile_ref: null, skills_declared: true }, supplier: { op_type_refs: [] } };
    for (const [index, kind] of ['machine', 'operator', 'supplier'].entries()) {
      const remarkEntity = { ref: String(index + 5).repeat(48), business_code: 'R-' + kind, label: '备注资料', status: 'active',
        fields: { remark: '原备注', ...(kind === 'supplier' ? { default_days: 2 } : kind === 'operator' ? { max_concurrent_machines: 1 } : {}) }, relationships: remarkRelations[kind], issues: [], write_context: remarkToken };
      const remarkBasis = { current: envelope(remarkEntity), loadFailed: false, usable: () => true, publish() {}, fail() {} };
      const renderRemark = () => remarkHooks.render(() => RemarkForms({ kind, action: 'update', basis: remarkBasis, readLatest() {}, command: remarkCommand,
        onClose() {}, settlement: { loading: false, done: false, error: null, retry() {} }, openCatalog() {} }), kind);
      const remarkBox = () => find(renderRemark(), 'textarea', props => props.name === 'remark');
      const submitRemark = async () => find(renderRemark(), 'form').onSubmit({ preventDefault() {}, currentTarget: { elements: [] } });
      assert.equal(remarkBox().value, '原备注', kind + ' edit form shows the saved remark');
      find(renderRemark(), 'input', props => props.name === 'label').onChange({ target: { value: '改名资料' } });
      await submitRemark();
      remarkBox().onChange({ target: { value: ' 新备注 ' } }); await submitRemark();
      remarkBox().onChange({ target: { value: '' } }); await submitRemark();
      assert.deepEqual(remarkSubmits.splice(0), [JSON.stringify({ label: '改名资料' }), JSON.stringify({ label: '改名资料', fields: { remark: '新备注' } }),
        JSON.stringify({ label: '改名资料', fields: { remark: null } })], kind + ' sends the remark only when it changed');
    }
    // 人员同时看机上限（max_concurrent_machines）表单、校验、三方合并、列表列、浏览位置与导入预览契约。
    const ResC = remarkContext.__wbRuntime.getModule('resource-contract.js').default;
    assert.equal(ResC.fieldLabels('operator').max_concurrent_machines, '同时看机上限（台）');
    const createdOpDraft = ResC.draft('operator', null);
    assert.equal(createdOpDraft.fields.max_concurrent_machines, '1', '新增人员同时看机上限默认为 1');
    createdOpDraft.business_code = 'OP-1'; createdOpDraft.label = '张师傅'; createdOpDraft.fields.status = 'active';
    assert.equal(ResC.input('operator', createdOpDraft, null).fields.max_concurrent_machines, 1);
    for (const badVal of ['', ' ', '0', '-1', '17', '1.5', '2.0', 'abc']) {
      const badDraft = { ...createdOpDraft, fields: { ...createdOpDraft.fields, max_concurrent_machines: badVal } };
      assert.throws(() => ResC.input('operator', badDraft, null), err => Array.isArray(err.fields) && err.fields.some(f => f.path === 'fields.max_concurrent_machines'),
        '非法同时看机上限必须被拒绝: ' + JSON.stringify(badVal));
    }
    const opBefore = { ref: '7'.repeat(48), business_code: 'OP-1', label: '张师傅', status: 'active',
      fields: { remark: '', max_concurrent_machines: 2 }, relationships: remarkRelations.operator, issues: [], write_context: remarkToken };
    const opAfter = { ...opBefore, fields: { remark: '远端备注', max_concurrent_machines: 2 } };
    const opOrig = ResC.draft('operator', opBefore);
    const opLocal = { ...opOrig, fields: { ...opOrig.fields, max_concurrent_machines: '4' } };
    assert.equal(ResC.input('operator', opLocal, opBefore).fields.max_concurrent_machines, 4);
    const opRebased = ResC.rebaseDraft('operator', opLocal, opOrig, opAfter);
    assert.deepEqual([opRebased.draft.fields.max_concurrent_machines, opRebased.draft.fields.remark, opRebased.conflicts.length], ['4', '远端备注', 0],
      '远端只改备注、本地改同时看机上限时三方合并保留双方修改');
    const opDecimalKeep = ResC.rebaseDraft('operator', { ...opOrig, fields: { ...opOrig.fields, max_concurrent_machines: '2.0' } }, opOrig, opAfter);
    assert.deepEqual([opDecimalKeep.draft.fields.max_concurrent_machines, opDecimalKeep.conflicts.length], ['2.0', 0],
      'base=2、local="2.0"、fresh=2 时按整数等价规则判定本地有改且远端未改，保留 "2.0" 不被静默抹平');
    const opAfterCap3 = { ...opBefore, fields: { remark: '', max_concurrent_machines: 3 } };
    const opDecimalConflict = ResC.rebaseDraft('operator', { ...opOrig, fields: { ...opOrig.fields, max_concurrent_machines: '3.0' } }, opOrig, opAfterCap3);
    assert.deepEqual([opDecimalConflict.draft.fields.max_concurrent_machines, Array.from(opDecimalConflict.conflicts)], ['3', ['同时看机上限（台）']],
      'base=2、local="3.0"、fresh=3 时三方不等价，采用远端 "3" 并记录冲突');
    const opRender = remarkHooks.render(() => RemarkForms({ kind: 'operator', action: 'update',
      basis: { current: envelope(opBefore), loadFailed: false, usable: () => true, publish() {}, fail() {} },
      readLatest() {}, command: remarkCommand, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {} }, openCatalog() {} }), 'op-concurrent');
    const opCapInput = find(opRender, 'input', props => props.name === 'max_concurrent_machines');
    assert.deepEqual([opCapInput.type, opCapInput.min, opCapInput.max, opCapInput.step, opCapInput.value], ['number', 1, 16, 1, '2']);
    const FileC = load(remarkContext, 'ResourceFileContract.js').create('operator');
    assert.equal(FileC.displayValue('max_concurrent_machines', 3), '3 台');
    const Tables = load(remarkContext, 'ResourceTables.jsx').ResourceTables;
    const opTableTree = remarkHooks.render(() => Tables({ kind: 'operator', entities: [opBefore], selected: [], onSelect() {}, onOpen() {}, onDelete() {},
      scope: { query: '', status: '', column_filters: {} }, matchingCount: 1, sort: 'max_concurrent_machines', direction: 'desc', sortActive: true, onSort() {}, onColumnFilter() {} }), 'op-table');
    assert(find(opTableTree, 'th', props => props['data-column'] === 'max_concurrent_machines'), '人员列表必须包含 max_concurrent_machines 列');
    remarkHooks.unmount();
  }
  const relatedBoth = await opTypeWorkspace('supplier', true);
  await relatedBoth.edit(); assert.equal(relatedBoth.editor().category, 'external'); relatedBoth.change('label', '供应商详情中的两用工种'); await relatedBoth.submit();
  assert.deepEqual(relatedBoth.requests.map(request => [request.kind, request.category || null]), [['supplier', null], ['supplier', null]],
    'Saving a related both entity refreshes only the visible parent supplier list without an unconsumed op_type list read'); relatedBoth.dispose();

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
    CommandResourceAPI.useCounts = () => ({ summary: { reload() {}, reloadAndWait: async () => {} } });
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
  const sharedData = { tasks: [firstTask, secondTask], resources, scope: { range_start: null, range_end: null }, plan_span: { start: stamp(8), end: stamp(12) }, time_scope: { range_start: stamp(8), range_end: stamp(12) },
    projections: { calendar: { resources: [] }, occupancy: { resources: [] }, baseline: { state: 'unavailable' }, delivery_risks: { items: [] } } };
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
  const fullView = { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null, collapsed: {} };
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
  const initialActual = actualWindow.initial(allActual);
  assert(Number.isFinite(initialActual.zoom) && Number.isFinite(initialActual.centerTime));
  const recentActual = actualWindow.recentFocus(allActual);
  assert(recentActual && Number.isFinite(recentActual.centerTime) && recentActual.groupId === allActual.latestReport.groupId);
  assert.equal(timeReads, actualTimes, 'Default windows and recent focus reuse the model time facts');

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
  // 候选一侧按 run/candidate_baseline.py 的 candidate_interval 投影（原安排段的字段之外带保留原因与自己的缺口列表）。同一道工序两侧都在，是可对照行。
  const first = candidateTasks[0];
  const baselineFacts = BM.prepare({ comparisons: [{ operation_ref: first.operation_ref, row_ref: first.row_ref, batch_ref: first.batch_ref, batch_label: first.batch_label,
    piece_id: first.piece_id, sequence: first.sequence, process_label: first.process_label, data_gaps: [], status: 'matched', comparison_available: true,
    delta: { start_hours: 1, end_hours: 1, elapsed_hours: 0, machine_changed: false, operator_changed: false, supplier_changed: false, effective_processing_hours: null },
    candidate: { ...baselineSegment(first, first.row_ref, 8, 10), retention_reason: 'none', data_gaps: [] }, baseline_segment: baselineSegment(first, 'baseline-first', 7, 9) }] });
  const candidateTimes = timeReads, candidateGroups = CM.groupPrepared(candidateFacts, 'machine', null), baselineGroups = BM.groupPrepared(baselineFacts, 'machine', null, candidateFacts.range);
  const selectedCandidate = CM.selectPrepared(candidateGroups, 'first', null), withBaseline = BM.selectPrepared(selectedCandidate, baselineGroups, 'first', null, true);
  assert.equal(graphBuilds, 0); assert.strictEqual(selectedCandidate.taskIndex, candidateFacts.taskIndex);
  const narrowCandidate = BM.layoutPrepared(withBaseline, 640), wideCandidate = BM.layoutPrepared(withBaseline, 2000);
  assert.strictEqual(narrowCandidate.barLocations.get(SL.barKey('first', null)).item, wideCandidate.barLocations.get(SL.barKey('first', null)).item);
  CM.matching(candidateFacts, 'second', null); CM.selectPrepared(candidateGroups, 'second', null);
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

  // The handler hint reads on mount, then consumes the actual local write result of a confirmed form.
  const hintHooks = hooks(), hintStorage = memoryStorage([['aps_workbench_handler_v1', '甲']]); let hintReads = 0;
  hintStorage.onAccess = (method, _key, phase) => { if (method === 'getItem' && phase === 'before') hintReads++; };
  const hintWindow = { localStorage: hintStorage, addEventListener() {}, removeEventListener() {} };
  const hintContext = vm.createContext({ window: hintWindow, React: hintHooks.React });
  const hintMemory = load(hintContext, 'WorkbenchHandlerMemory.js');
  const renderHint = value => hintHooks.render(() => ({ hint: hintMemory.useHint(value), form: hintMemory.useFormMemory() }));
  assert(renderHint('甲').hint.includes('预填')); hintHooks.flush(); assert.equal(renderHint('乙').hint, ''); assert.equal(hintReads, 1);
  renderHint('乙').form.confirmed('乙'); const saved = renderHint('乙');
  assert(saved.hint.includes('预填')); assert.equal(saved.form.notice, ''); assert.equal(hintReads, 1);
  hintStorage.failSet = new Error('disk'); renderHint('丙').form.confirmed('丙'); const unsaved = renderHint('丙');
  assert(unsaved.hint.includes('无法写入')); assert(unsaved.form.notice.includes('无法写入')); assert.equal(hintReads, 1); hintHooks.unmount();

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
      ['当前阶段', '工时定额状态', '工时定额齐全时间']);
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
    browser(entryContext, routeFetch({ 'POST /api/workbench/v1/process/*/route-preview': () => envelope({ can_confirm_route: true, operations: [{ sequence: 10, op_type_name: '铣削' }], diagnostics: [] }) }));
    const References = load(entryContext, 'WorkbenchReferences.jsx'), RouteEntry = load(entryContext, 'ProcessRouteEntry.jsx');
    const { useWriteBasis } = load(entryContext, 'shared/session/write-basis.js');
    const part = (label, snapshot) => ({ data: { ref: '7'.repeat(48), business_code: 'P-1', fields: { route_raw: '10: ' + label },
      operations: [{ sequence: 10, label, status: 'active' }] }, meta: { snapshot_ref: snapshot } });
    // 宿主（ProcessDetail）持有零件详情读取，录入窗口经 basis 读当前资料；宿主发布新读取就是最新资料到达。
    const entryRead = part('车削', 'snapshot-1');
    const entryProps = { guardOwner: 'entry-g', active: true, disabled: false, reloadingPart: false, settlement: { loading: false, done: false, error: null, retry() {} }, subjectRetired: false, command: commandStub({ locked: false, phase: 'idle', error: null, isUnconfirmed: () => false, frozen: () => null, runRefresh: fn => fn(), abandon() {}, clearRejection() {} }), onClose() {}, onDirty() {}, onReloadPart: async () => null };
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
      'shared/session/query.js': { useQuery() {} }, 'RunBaselineAPI.js': {}, 'WorkbenchFormat.js': {} });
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
    const detailStubs = read => ({ 'ProcessContract.js': { workflowStateLabel: () => '待确认', groupIndex: () => new Map(), sourceLabel: String, groupCycle: () => '' },
      'shared/network/transport.js': { read: async () => { throw internal; } },
      'shared/session/command-session.js': { useCommand: () => detailCommand },
      'shared/session/query.js': { useQuery: () => ({ result: read, error: null, loading: false, reload() {} }) },
      'ProcessStageEditor.jsx': { location: () => ({}), usePage: () => ({ rows: [], page: { number: 1 } }), useFocus() {}, Search: 'search', Pager: 'pager', Confirmation: 'confirmation', Groups: 'groups', value: String },
      'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error', Issues: 'issues' }, 'WorkbenchReferences.jsx': { WorkbenchReference: 'reference' },
      'ProcessControls.jsx': 'file-buttons', 'WorkbenchTerms.js': {},
      'WorkbenchGuards.js': { useDirtyGuard() {} }, 'ResourceForms.jsx': { Feedback: 'feedback', SavedNotice: 'saved-notice' }, 'ProcessSourceEditor.jsx': 'source-editor', 'ProcessHoursEditor.jsx': 'hours-editor',
      'ProcessRouteEntry.jsx': 'route-entry', 'ProcessFileActions.jsx': 'file-actions' });
    const detailContext = fresh(detailHooks.React, detailStubs(detailRead));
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
    // 文件窗确收后由宿主按回执结算：读回要等下一次渲染提交后才发出。
    find(detailTree, 'file-actions').onCommitted({ receipt_ref: 'r'.repeat(32), warnings: [], data: { summary: { new: 0, update: 1, unchanged: 0 } } });
    renderDetail(); detailHooks.flush(); await answered(); detailTree = renderDetail();
    const DetailSaved = mod(detailContext, 'shared/ui/SavedResult.jsx').SavedResult, fileWindow = find(detailTree, 'file-actions');
    assert.equal(find(detailTree, DetailSaved), null, 'The detail no longer repeats the saved result behind the file window');
    assert.strictEqual(fileWindow.settlement.error, internal);
    const fileSavedView = DetailSaved({ settlement: fileWindow.settlement, subject: '工艺详情' });
    assert.strictEqual(find(fileSavedView, 'error', props => props.error).error, internal);
    assert(find(fileSavedView, 'p', props => props.role === 'alert' && props.children.join('').startsWith('已保存成功，但工艺详情还没刷新到最新。')));
    const createButton = tree => find(tree, 'button', props => [].concat(props.children).includes('用此零件新增批次'));
    assert.equal(createButton(detailTree), null, 'A part whose process is not ready offers no create-batch shortcut');
    detailHooks.unmount();
    // 工艺就绪后「用此零件新增批次」在只读浏览和维护两种状态都能点，带这道零件去批次页；「查看汇总」只在维护时出现。
    const readyRead = { ...detailRead, data: { ...detailEntity, workflow: { ...detailEntity.workflow, stage: 'ready', ready: true } } }, navigations = [];
    for (const navigationReadOnly of [true, false]) {
      const readyHooks = hooks(), readyContext = fresh(readyHooks.React, detailStubs(readyRead));
      browser(readyContext, routeFetch({}));
      const ReadyDetail = load(readyContext, 'ProcessDetail.jsx');
      const readyProps = { partRef: detailEntity.ref, onClose() {}, onCommitted() {}, onNavigate: (...args) => navigations.push(args), navigationReadOnly };
      const renderReady = () => readyHooks.render(() => { const session = ReadyDetail(readyProps); return session.type(session.props); });
      renderReady(); readyHooks.flush(); const readyTree = renderReady();
      createButton(readyTree).onClick();
      assert.equal(!!find(readyTree, 'button', props => [].concat(props.children).includes('查看汇总')), !navigationReadOnly);
      readyHooks.unmount();
    }
    assert.equal(JSON.stringify(navigations), JSON.stringify([['batches', { create_part_ref: detailEntity.ref }], ['batches', { create_part_ref: detailEntity.ref }]]));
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
    'shared/ui/icons.jsx': { WorkbenchIcon: 'wb-icon', TransferIcon: 'transfer-icon' },
    'WorkbenchReferences.jsx': { WorkbenchError: 'workbench-error' }, 'WorkbenchFormat.js': { number: String, resourceLabel: (code, label) => code && label ? code + ' · ' + label : (label || code || '未知') }
  };
  const choiceTimers = new Map(); let choiceTimerSeq = 0; const choiceQueries = [];
  const fakeSetTimeout = (fn, ms) => { const id = ++choiceTimerSeq; choiceTimers.set(id, { fn, ms }); return id; };
  const fakeClearTimeout = id => { choiceTimers.delete(id); };
  const flushChoiceTimers = () => { const pending = Array.from(choiceTimers.entries()); choiceTimers.clear(); for (const [, t] of pending) t.fn(); };
  const choiceContext = vm.createContext({ window: {}, __wbStubs: choiceStubs, React: choiceHooks.React, AbortController, DOMException, queueMicrotask, setTimeout: fakeSetTimeout, clearTimeout: fakeClearTimeout });
  // 选项读取走真实资源 API 与 transport；应答体沿用 choiceEntities 这个数组本身，才能数出输入时有没有从应答重建选项。
  browser(choiceContext, routeFetch({ 'GET /api/workbench/v1/entities/op_type': call => {
    choiceRequests++;
    choiceQueries.push({ ...call.query });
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
  const renderChoice = async () => {
    for (let i = 0; i < 4; i++) {
      choiceTree = choiceHooks.render(() => ChoiceResourceControls.Choice(choiceProps));
      choiceHooks.flush();
      await answered();
    }
  };
  let choiceTree;
  await renderChoice();
  assert.equal(choiceRequests, 1);
  const searchInput = () => find(choiceTree, 'input', props => props['aria-label'] === '搜索可做工种');
  const originalReadsBeforeTyping = choiceOriginalReads, entityMapsBeforeTyping = choiceEntityMaps;
  for (const text of ['车', '车削', '车削精']) {
    searchInput().onChange({ target: { value: text } });
    choiceTree = choiceHooks.render(() => ChoiceResourceControls.Choice(choiceProps));
    choiceHooks.flush();
  }
  assert.equal(choiceOriginalReads - originalReadsBeforeTyping, 0, 'Typing in Choice search box does not rebuild originalByRef');
  assert.equal(choiceEntityMaps - entityMapsBeforeTyping, 0, 'Typing in Choice search box does not rebuild options from response entities');
  assert.equal(choiceRequests, 1, 'P10: 250ms 防抖到期前快速连续输入不发重复请求');
  assert.equal(choiceTimers.size, 1);
  assert.equal(Array.from(choiceTimers.values())[0].ms, 250);
  flushChoiceTimers();
  await renderChoice();
  assert.equal(choiceRequests, 2, 'P10: 防抖到期后仅以最终词发一次请求');
  assert.equal(choiceQueries.at(-1).query, '车削精');
  assert.equal(choiceQueries.at(-1).page, '1');
  assert.equal(choiceQueries.at(-1).snapshot_ref, undefined);
  // IME 中文合成期间不发请求、合成态 Enter 交还输入法，合成结束后 250ms 发一次查询
  let enterPrevented = false;
  searchInput().onCompositionStart();
  searchInput().onChange({ target: { value: 'mo' } });
  choiceTree = choiceHooks.render(() => ChoiceResourceControls.Choice(choiceProps)); choiceHooks.flush();
  searchInput().onKeyDown({ key: 'Enter', preventDefault() { enterPrevented = true; } });
  assert.equal(enterPrevented, false, 'P10: IME 合成态 Enter 交还输入法，不拦截');
  assert.equal(choiceTimers.size, 0, 'P10: IME 合成期间不挂防抖定时器');
  assert.equal(choiceRequests, 2, 'P10: IME 合成期间发 0 次请求');
  searchInput().onCompositionEnd({ target: { value: '磨削' } });
  choiceTree = choiceHooks.render(() => ChoiceResourceControls.Choice(choiceProps)); choiceHooks.flush();
  assert.equal(choiceTimers.size, 1, 'P10: IME 合成结束后挂单次 250ms 防抖');
  flushChoiceTimers();
  await renderChoice();
  assert.equal(choiceRequests, 3);
  assert.equal(choiceQueries.at(-1).query, '磨削');
  // 撤回为已生效词复用当前结果，发 0 次请求
  searchInput().onChange({ target: { value: '磨' } });
  choiceTree = choiceHooks.render(() => ChoiceResourceControls.Choice(choiceProps)); choiceHooks.flush();
  searchInput().onChange({ target: { value: '磨削' } });
  choiceTree = choiceHooks.render(() => ChoiceResourceControls.Choice(choiceProps)); choiceHooks.flush();
  assert.equal(choiceTimers.size, 0, 'P10: 撤回为已生效词取消防抖并复用当前结果');
  assert.equal(choiceRequests, 3);
  // 清空走同一防抖入口
  searchInput().onChange({ target: { value: '' } });
  choiceTree = choiceHooks.render(() => ChoiceResourceControls.Choice(choiceProps)); choiceHooks.flush();
  flushChoiceTimers();
  await renderChoice();
  assert.equal(choiceRequests, 4);
  assert.equal(choiceQueries.at(-1).query, undefined);
  // 非合成态 Enter 阻止外层表单提交并立即查询，不再 250ms 后重发
  enterPrevented = false;
  searchInput().onChange({ target: { value: '车' } });
  choiceTree = choiceHooks.render(() => ChoiceResourceControls.Choice(choiceProps)); choiceHooks.flush();
  searchInput().onKeyDown({ key: 'Enter', preventDefault() { enterPrevented = true; } });
  assert.equal(enterPrevented, true, 'P10: 非合成态 Enter 阻止外层表单提交');
  assert.equal(choiceTimers.size, 0, 'P10: Enter 立即查询后清掉挂起防抖，避免二次发包');
  await renderChoice();
  assert.equal(choiceRequests, 5);
  assert.equal(choiceQueries.at(-1).query, '车');
  choiceHooks.unmount();
  // 单选 Choice <select> 声明 data-wb-select-search="external"，WorkbenchSelectMenu 识别该属性关闭内置搜索框（普通 >8 项 <select> 保留内置搜索框）
  {
    const menuHooks = hooks();
    const menuCtx = vm.createContext({
      window: {},
      document: { getElementById: () => null },
      MutationObserver: class { observe() {} disconnect() {} },
      React: menuHooks.React,
      setTimeout: fakeSetTimeout,
      clearTimeout: fakeClearTimeout,
      __wbStubs: {
        'WorkbenchControlBridge.js': {
          rows: () => Array.from({ length: 12 }, (_, idx) => ({ index: idx, label: '选项' + idx, disabled: false })),
          label: () => '设备组',
        },
        'ResourceControls.jsx': { Icon: 'icon' },
      },
    });
    const SelectMenu = load(menuCtx, 'WorkbenchSelectMenu.jsx').WorkbenchSelectMenu;
    const mkOwner = attrVal => ({
      selectedIndex: 0,
      getAttribute: name => name === 'data-wb-select-search' ? attrVal : null,
      setAttribute() {},
      removeAttribute() {},
    });
    const externalTree = menuHooks.render(() => SelectMenu({ owner: mkOwner('external'), id: 'ext-menu', menuRef: { current: null }, onCommit() {} }), 'ext-menu');
    assert.equal(find(externalTree, 'input', props => props.className === 'wb-popup-search'), null, 'P10: data-wb-select-search="external" 关闭下拉内置搜索框');
    const plainTree = menuHooks.render(() => SelectMenu({ owner: mkOwner(null), id: 'plain-menu', menuRef: { current: null }, onCommit() {} }), 'plain-menu');
    assert(find(plainTree, 'input', props => props.className === 'wb-popup-search'), 'P10: 普通长列表 <select>（>8 项）继续保留下拉内置搜索框');
    menuHooks.unmount();
  }

  {
    // 工艺页「新增工种」窗：挂真实 ProcessOpTypeCreate、ResourceForms、命令会话与写后读结算（SavedResult），只替换网络应答。
    // 确收后按这次回执读回新工种详情：读到就关窗，并把回执交给父页一次；读回失败窗口留着，说明已保存并给「刷新保存结果」，
    // 只重读、不重新提交；同一张回执只自动读回一次；读回途中关窗也只交付一次，卸载后晚到的读回不再交付；没提交就取消不交付。
    const opTypeRef = '5'.repeat(48), opTypeCalls = { list: 0, detail: 0, create: 0 };
    const opTypeToken = { write_token: 'op-type-create', capabilities: { 'op_type.create': true }, blocked_reasons: [] };
    let opTypeDetailFails = false, opTypeDetailHeld = null;
    const opTypeContext = vm.createContext({ window: { crypto: { getRandomValues: bytes => bytes.fill(3) }, addEventListener() {}, removeEventListener() {} },
      __wbStubs: { 'ResourceControls.jsx': { ...Object.fromEntries(['Button', 'Icon', 'ErrorBox', 'Issues', 'Status', 'Modal', 'Choice', 'Relation', 'Field'].map(name => [name, name])), focusFirstInvalid() {} },
        'WorkbenchGuards.js': { useDirtyGuard: () => 'op-type-create', confirmLeave: async () => true } },
      React: hooks().React, AbortController, DOMException });
    withTransport(opTypeContext, {
      'GET /api/workbench/v1/entities/*': () => { opTypeCalls.list++;
        return envelope({ entities: [], create_context: opTypeToken, page: { number: 1, size: 20, total: 0, pages: 1, sort: [] } }, { snapshot_ref: 'l'.repeat(32) }); },
      'GET /api/workbench/v1/entities/*/*': async call => {
        opTypeCalls.detail++; assert.equal(call.path.split('/').at(-1), opTypeRef, 'The readback reads the created operation type');
        if (opTypeDetailFails) { opTypeDetailFails = false; throw new Error('detail read failed'); }
        if (opTypeDetailHeld) await opTypeDetailHeld;
        return envelope({ ref: opTypeRef, business_code: 'OP-NEW', label: '新工种', status: null, fields: { category: 'internal' }, relationships: {}, issues: [], write_context: opTypeToken },
          { snapshot_ref: 'd'.repeat(32) });
      },
      'POST /api/workbench/v1/entities/op_type/**': call => {
        assert.equal(call.path.split('/').at(-1), 'create'); opTypeCalls.create++;
        return { ok: true, result: 'committed', receipt_ref: String(opTypeCalls.create).padStart(32, 'c'), data: { entity_ref: opTypeRef }, warnings: [] };
      }
    });
    const OpTypeCreate = load(opTypeContext, 'ProcessOpTypeCreate.jsx').ProcessOpTypeCreate;
    const OpTypeForms = mod(opTypeContext, 'ResourceForms.jsx').ResourceForms, OpTypeSaved = mod(opTypeContext, 'shared/ui/SavedResult.jsx').SavedResult;
    // 父页（ProcessDetail）开窗：记下交付的回执与关窗；form() 是窗内表单这一轮的渲染结果。
    function openOpTypeCreate() {
      const host = hooks(), events = []; opTypeContext.React = host.React;
      const props = { onClose: () => events.push('close'), onCommitted: receipt => events.push(receipt.receipt_ref) };
      let tree = null, formTree = null;
      const render = () => {
        tree = host.render(() => OpTypeCreate(props), 'create');
        const formProps = find(tree, OpTypeForms);
        formTree = formProps ? host.render(() => OpTypeForms(formProps), 'form') : null;
        host.flush(); return formTree;
      };
      const settle = async () => { for (let n = 0; n < 6; n++) { render(); await new Promise(resolve => setImmediate(resolve)); } return render(); };
      return { events, settle, unmount: host.unmount,
        formProps: () => find(tree, OpTypeForms), saved: () => find(formTree, OpTypeSaved),
        async submit() {
          const change = (type, name, value) => { find(render(), type, field => field.name === name).onChange({ target: { value } }); };
          change('input', 'business_code', 'OP-NEW'); change('input', 'label', '新工种'); change('select', 'category', 'internal');
          await find(render(), 'form').onSubmit({ preventDefault() {}, currentTarget: { elements: [] } }); return settle();
        } };
    }
    const receiptOf = n => String(n).padStart(32, 'c');
    let opTypeWindow = openOpTypeCreate(); await opTypeWindow.settle();
    assert.equal(opTypeCalls.list, 1, 'The create window reads its own create list once');
    await opTypeWindow.submit();
    assert.deepEqual(opTypeWindow.events, [receiptOf(1), 'close'], 'A successful readback hands the receipt to the parent once and closes the window');
    assert.deepEqual([opTypeCalls.create, opTypeCalls.detail], [1, 1], 'The confirmed create reads the new operation type back once');
    await opTypeWindow.settle();
    assert.deepEqual([opTypeCalls.detail, opTypeWindow.events.length], [1, 2], 'Re-rendering the same receipt does not settle it again');
    opTypeWindow.unmount();

    opTypeWindow = openOpTypeCreate(); await opTypeWindow.settle(); opTypeDetailFails = true; await opTypeWindow.submit();
    assert.deepEqual(opTypeWindow.events, [], 'A failed readback keeps the window open and hands nothing to the parent');
    const failedSaved = opTypeWindow.saved(); assert(failedSaved && failedSaved.settlement.error, 'The open window shows the readback failure');
    const failedView = OpTypeSaved(failedSaved);
    assert(find(failedView, 'p', props => [].concat(props.children).join('').startsWith('已保存成功，但列表和详情还没刷新到最新')), 'The window says the save is confirmed');
    find(failedView, 'Button', props => [].concat(props.children).includes('刷新保存结果')).onClick(); await opTypeWindow.settle();
    assert.deepEqual(opTypeWindow.events, [receiptOf(2), 'close'], 'Refreshing the saved result settles the same receipt and closes the window');
    assert.deepEqual([opTypeCalls.create, opTypeCalls.detail], [2, 3], 'Refreshing the saved result only reads again and never resends the create');
    opTypeWindow.unmount();

    opTypeWindow = openOpTypeCreate(); await opTypeWindow.settle();
    let releaseOpType; opTypeDetailHeld = new Promise(resolve => { releaseOpType = resolve; }); await opTypeWindow.submit();
    assert.equal(opTypeWindow.saved().settlement.loading, true, 'The readback is still pending');
    opTypeWindow.formProps().onClose();
    assert.deepEqual(opTypeWindow.events, [], 'Closing is refused while the readback is pending');
    opTypeDetailHeld = null; releaseOpType(); await answered(); await opTypeWindow.settle();
    assert.deepEqual(opTypeWindow.events, [receiptOf(3), 'close'], 'The pending readback hands the receipt over once and closes the window');
    await opTypeWindow.settle(); assert.deepEqual(opTypeWindow.events, [receiptOf(3), 'close'], 'The settled receipt is handed over only once');
    opTypeWindow.unmount();
    // 读回失败后手动关窗：经 dismiss 向父页补交这张回执一次再关窗，再关一次不重复交付。
    opTypeWindow = openOpTypeCreate(); await opTypeWindow.settle(); opTypeDetailFails = true; await opTypeWindow.submit();
    assert.deepEqual(opTypeWindow.events, []); assert(opTypeWindow.saved().settlement.error);
    opTypeWindow.formProps().onClose(); opTypeWindow.formProps().onClose();
    assert.deepEqual(opTypeWindow.events, [receiptOf(4), 'close', 'close'], 'Dismissing a failed readback hands the receipt over once before closing');
    opTypeWindow.unmount();

    opTypeWindow = openOpTypeCreate(); await opTypeWindow.settle(); opTypeWindow.formProps().onClose();
    assert.deepEqual(opTypeWindow.events, ['close'], 'Cancelling before saving closes without handing anything to the parent');
    opTypeWindow.unmount();
  }
  }

  {
  // Actual read failures retain the existing range form and its selected resource.
  const actualHooks = hooks(), rangeHooks = hooks(), actualReads = [], actualPlan = '4'.repeat(48), actualResource = '5'.repeat(48), otherResource = '6'.repeat(48);
  let actualGraphBuilds = 0;
  const actualFailure = Object.assign(Error('现场实际甘特数据超过读取容量，请缩小范围。'), { code: 'query_too_large', status: 413 });
  const actualWindow = { matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }) };
  const actualStubs = { 'FieldContract.js': { quantityReasons: {}, states: { partial: '部分报工' }, date: String, quantity: value => String(value) },
    'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Modal: 'modal' }, 'PlanAPI.js': {}, 'ActualGanttAPI.js': {},
    'WorkbenchTerms.js': { current_official: '当前正式计划', data_as_of: String, plan_version: String }, 'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ unlockSidebar() {}, scrollRestored: true, locateBoard: false, consumeLocateBoard() {} }) }, 'WorkbenchCaption.jsx': { useCaption() {} },
    'WorkbenchControls.jsx': { EmptyState: 'empty', usePrintLayout: () => false }, 'GanttPresentation.js': { axis: () => ({ ticks: [] }) }, 'GanttPresentationUI.jsx': { Axis: 'axis' },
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
    // 页面范围准入：不带 plan_ref 是跟随当前最新正式计划，准入后原样作为页面范围；来源任务只随所看的那一版计划成立。
    const followScope = { plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13', batch_ids: ['B1'] };
    assert.strictEqual(ActualContract.scope(followScope), followScope, '跟随最新正式计划的页面范围准入后原样交回');
    assert.throws(() => ActualContract.scope({ task_ref: singleTaskRef }), /来源范围缺少计划，请选择计划。/);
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
    const catalogScopes = [], resolvedLoads = [], singleSourceRef = 'c'.repeat(48);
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
    // 跟随最新正式计划时来源任务没有所属的计划版本：入口（顶层所选或查看范围里的来源任务）直接说明缺少计划，不解析最新计划也不读取。
    for (const initialContext of [{ task_ref: singleSourceRef }, { scope: { task_ref: singleSourceRef } }]) {
      const strayHooks = hooks(); let strayTree;
      for (let index = 0; index < 4; index++) {
        actualContext.React = strayHooks.React;
        strayTree = strayHooks.render(() => ActualWorkspace.ActualGanttSession({ initialContext, onNavigate() {} }));
        strayHooks.flush(); await turns();
      }
      assert.deepEqual([catalogScopes.length, resolvedLoads.length], [2, 1], '缺少计划的来源任务不解析最新正式计划、不读取现场甘特：' + JSON.stringify(initialContext));
      assert.equal(find(strayTree, 'error').error.message, '来源范围缺少计划，请选择计划。', JSON.stringify(initialContext));
      strayHooks.unmount();
    }
    // 跟随最新正式计划的范围表单：页面范围不带计划，「清除来源范围」交回空范围，照常解析最新正式计划读整份计划。
    const clearHooks = hooks(), clearRangeHooks = hooks(); let clearTree, clearRangeTree;
    const clearProps = { initialContext: { scope: { plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13' } }, onNavigate() {} };
    const renderClear = async () => {
      for (let index = 0; index < 5; index++) {
        actualContext.React = clearHooks.React;
        clearTree = clearHooks.render(() => ActualWorkspace.ActualGanttSession(clearProps));
        clearHooks.flush(); await turns();
      }
      actualContext.React = clearRangeHooks.React;
      clearRangeTree = clearRangeHooks.render(() => ActualControls.Range(find(clearTree, ActualControls.Range))); clearRangeHooks.flush();
    };
    await renderClear();
    assert.deepEqual(resolvedLoads.at(-1), { plan_ref: actualPlan, plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13' });
    find(clearRangeTree, 'button', props => props['aria-label'] === '清除来源范围').onClick();
    await renderClear();
    assert.equal(find(clearTree, 'error').error, null, '跟随态清除来源范围不报计划无效');
    assert.deepEqual(resolvedLoads.at(-1), { plan_ref: actualPlan }, '跟随态清除来源范围按最新正式计划读整份计划');
    assert.equal(catalogScopes.length, 4, '跟随态换范围在当次读取里重新解析最新正式计划');
    clearHooks.unmount(); clearRangeHooks.unmount();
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
    const dashSnapshots = [], pageContextStub = actualStubs['WorkbenchPageContext.jsx'], outerSnapshot = pageContextStub.useSnapshot, outerLocate = pageContextStub.usePageLocate;
    let dashUnlocks = 0;
    pageContextStub.useSnapshot = (value, ready) => { if (value) dashSnapshots.push({ value: JSON.parse(JSON.stringify(value)), ready }); };
    pageContextStub.usePageLocate = () => ({ ...outerLocate(), unlockSidebar() { dashUnlocks += 1; } });
    await renderDash(dashProps);
    assert.deepEqual(singleReads, [{ plan_ref: actualPlan, task_ref: lateTargetRef }],
      'Dashboard task_ref navigation binds scope.task_ref before reading the ledger');
    assert(find(dashRangeTree, 'span', p => p.className === 'fg-muted' && Array.isArray(p.children) && p.children.includes('仅看来源任务')),
      'Range displays single-task source hint when scope.task_ref is active');
    // 来源任务钻取态（scope.task_ref）照常写当前历史条目（F5、前进后退回到这次钻取里所选的工序）；它永远不进侧栏记忆由壳层的
    // publishSidebar 入口兜住（runtime 导航段覆盖），页面不再按钻取态关发布。持久的查看状态 actual_view.view 只存查看偏好，所选工序与报工只在顶层。
    const drillSnapshot = dashSnapshots.at(-1);
    assert.deepEqual([drillSnapshot.ready, drillSnapshot.value.task_ref, drillSnapshot.value.scope.task_ref], [true, lateTargetRef, lateTargetRef],
      'The source-task drill writes the history entry with its selection');
    assert.equal(dashUnlocks, 0, 'Entering the source-task drill never unlocks the sidebar');
    assert.deepEqual(['selected', 'report'].filter(key => key in drillSnapshot.value.actual_view.view), [], 'The kept view state carries no selection or report');
    // 钻取态里用户点工具栏定位、为露出工序放宽搜索词：同样是钻取态里的局部操作，不解开侧栏锁。
    find(dashTree, ActualControls.Toolbar).patch({ query: '无此工序' });
    await renderDash(dashProps);
    find(dashTree, ActualControls.Toolbar).onLocate();
    await renderDash(dashProps);
    assert.deepEqual([find(dashTree, ActualControls.Toolbar).view.query, dashUnlocks], ['', 0], 'Locating inside the source-task drill relaxes the query without unlocking the sidebar');
    // 单任务跳转成功后，用户主动应用排除该任务的完工日期筛选，正常展示 0 道工序空筛选态，不再误报找不到来源任务。
    find(dashRangeTree, 'input', p => p['aria-label'] === '计划完工开始日').onChange({ target: { value: '2026-10-25' } });
    find(dashRangeTree, 'input', p => p['aria-label'] === '计划完工结束日').onChange({ target: { value: '2026-10-26' } });
    await renderDash(dashProps);
    find(dashRangeTree, 'form').onSubmit({ preventDefault() {} });
    await renderDash(dashProps);
    assert.deepEqual(singleReads.at(-1), {
      plan_ref: actualPlan, task_ref: lateTargetRef, plan_finish_date_from: '2026-10-25', plan_finish_date_to: '2026-10-26',
    });
    assert.equal(dashUnlocks, 0, 'Applying a date range while the source-task scope stays active does not unlock the sidebar');
    assert.equal(find(dashTree, 'error').error, null, 'Empty result after user date filter on a single-task jump must not raise initial-jump error');
    assert.equal(find(dashTree, 'actual-rows').model.items.length, 0);
    find(dashRangeTree, 'button', p => p['aria-label'] === '清除来源范围').onClick();
    await renderDash(dashProps);
    assert.deepEqual(singleReads.at(-1), { plan_ref: actualPlan }, 'Clearing source scope drops task_ref to load the full plan');
    const clearedSnapshot = dashSnapshots.at(-1);
    assert.deepEqual([clearedSnapshot.ready, 'task_ref' in clearedSnapshot.value.scope, dashUnlocks], [true, false, 1], 'Clearing the source scope unlocks the sidebar once');
    assert.deepEqual(['selected', 'report'].filter(key => key in clearedSnapshot.value.actual_view.view), []);
    // 回到普通态后用户点工具栏定位、为露出所选工序清掉了搜索词：放宽搜索与筛选改的是侧栏记忆键，和手改筛选同一规则解开侧栏锁。
    find(dashTree, ActualControls.Toolbar).patch({ query: '无此工序' });
    await renderDash(dashProps);
    assert.equal(dashUnlocks, 2, 'Typing a query in the ordinary view unlocks the sidebar');
    find(dashTree, ActualControls.Toolbar).onLocate();
    await renderDash(dashProps);
    assert.deepEqual([find(dashTree, ActualControls.Toolbar).view.query, dashUnlocks], ['', 3], 'A user locate that relaxes the query unlocks the sidebar once');
    find(dashTree, ActualControls.Toolbar).onLocate();
    await renderDash(dashProps);
    assert.equal(dashUnlocks, 3, 'A user locate that relaxes nothing leaves the sidebar lock alone');
    pageContextStub.useSnapshot = outerSnapshot; pageContextStub.usePageLocate = outerLocate;
    dashHooks.unmount(); dashRangeHooks.unmount();

    // 不带 report_ref 的 task_ref 跳转（在多行多日宽轴上）首屏自动横纵滚动定位到目标工序。
    const savedResizeObserver = actualContext.ResizeObserver;
    actualContext.ResizeObserver = class { observe() {} disconnect() {} };
    const scrollHooks = hooks();
    const scrollBoard = { scrollLeft: 0, scrollTop: 0, clientWidth: 1000, clientHeight: 240, scrollIntoView() {} };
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
    'GanttPresentationUI.jsx': { ExpandableFrame: 'expandable-frame', Axis: 'axis' },
    'WorkbenchReferences.jsx': { default: 'reference', WorkbenchReference: 'reference' },
    'WorkbenchTerms.js': { current_official: '当前正式计划', plan_version: String }, 'FieldContract.js': { quantityReasons: {} },
    'WorkbenchPageContext.jsx': { useSnapshot: (value, ready) => { if (ready) formalSnapshots.push(value); }, usePageLocate: () => ({ unlockSidebar() {}, scrollRestored: true, savedScroll: () => false, locateBoard: false, consumeLocateBoard() {} }) }, 'WorkbenchCaption.jsx': { useCaption() {} }, 'WorkbenchControls.jsx': { EmptyState: 'empty' } };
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
  // act(session, rerender) 在卸载前继续操作同一个会话：点击后调 rerender() 渲染一轮，拿到新的会话树。
  const openFormal = async (initialContext, view = 'gantt', act = null) => {
    const formalHooks = hooks(), formalPage = planPage(formalContext, FormalPlanWorkspace); let center, work, session = null;
    WorkbenchNavigation.admit(ruleBoot, view, initialContext);
    for (let index = 0; index < 4; index++) {
      formalContext.React = formalHooks.React;
      center = FormalScheduling.PlanCenterWorkspace({ view, variant: WorkbenchNavigation.variant(ruleBoot, view, initialContext), initialContext, onNavigate: (target, context) => formalLinks.push({ target, context }) });
      work = find(center, FormalPlanWorkspace.PlanWorkspace);
      if (work) { session = formalPage.render(work); formalPage.flush(); }
      await turns();
    }
    if (act) act(session, () => { const tree = formalPage.render(work); formalPage.flush(); return tree; });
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
  const batchOne = formalRef(0xb1), deferredBatch = formalRef(0xb2), deferredNotice = '该批次在这份计划里没有已排工序，没有改选其他工序。';
  formalPlan = planFor([formalTask(formalRef(0x10), formalRef(0x40), 'B-10'), formalTask(formalRef(0x11), formalRef(0x41), 'B-1')],
    [deliveryRow(formalRef(0xb10), 'B-10'), deliveryRow(batchOne, 'B-1'), deliveryRow(deferredBatch, 'B-2', { completion_state: 'deferred', deferred_operation_count: 1 })]);
  const batchGantt = find((await openFormal({ plan_ref: actualPlan, selected_batch_ref: batchOne })).session, 'plan-gantt');
  assert.equal(batchGantt.selected.task.batch_id, 'B-1'); assert.equal(batchGantt.selected.locate, true); assert.equal(batchGantt.query, '');
  const deferred = await openFormal({ plan_ref: actualPlan, selected_batch_ref: deferredBatch });
  assert.equal(find(deferred.session, 'plan-gantt').selected, null, 'A batch without scheduled tasks selects nothing else');
  assert.equal(find(deferred.session, 'error', props => props.error).error.message, deferredNotice);
  assert(!('selected_task_ref' in formalSnapshots.at(-1)) && !('selected_batch_ref' in formalSnapshots.at(-1)));
  // 风险表点击与批次恢复同走 selectBatch：深链找不到批次时提示并保留传入的搜索词；再点已排 B-1、整批待料 B-2 后，搜索词换成 B-2，详情及其「调整此工序」与页面记忆都不再指 B-1。
  await openFormal({ plan_ref: actualPlan, selected_batch_ref: formalRef(0xb9), query: '轴' }, 'analysis', (session, rerender) => {
    const notice = tree => find(tree, 'error', props => props.error), memory = () => formalSnapshots.at(-1);
    assert.equal(notice(session).error.message, '这份计划里找不到该批次，没有改选其他工序。'); assert.equal(memory().query, '轴'); assert(!find(session, 'task-detail'));
    find(session, 'projection-tables').onBatch(batchOne); session = rerender(); const detail = find(session, 'task-detail');
    assert.deepEqual([detail.selected.task.task_ref, detail.query, memory().selected_task_ref, memory().query, notice(session)], [formalRef(0x11), 'B-1', formalRef(0x11), 'B-1', null]);
    find(session, 'projection-tables').onBatch(deferredBatch); session = rerender();
    assert.equal(find(session, 'task-detail'), null, 'The whole-batch-deferred click drops the B-1 detail and its 调整此工序 action');
    assert.equal(notice(session).error.message, deferredNotice); assert.equal(memory().query, 'B-2'); assert(!('selected_task_ref' in memory()), 'The page memory no longer locates B-1');
  });

  // DashboardWorkspace.openTarget(n, current) opens a source no longer evaluated with only { return_to } because the server returns context: {}.
  const overviewReturn = { view: 'dashboard', context: { scope: { category: 'delivery', status: 'all', query: '', sort: 'subject', direction: 'asc', size: 20 }, tab: 'items', item_ref: formalRef(0xd1), history_page: 1 } };
  const readsBeforeOverview = formalReads.length, overview = await openFormal({ return_to: overviewReturn });
  assert.equal(formalCatalog.autoSelect, false, 'The overview entry does not auto-select the current official plan');
  assert.equal(formalReads.length, readsBeforeOverview);
  formalButton(overview.work, '返回').onClick(); assert.equal(formalLinks.at(-1).target, 'dashboard'); assert.strictEqual(formalLinks.at(-1).context, overviewReturn.context);
  // R1-2：显式带 follow_latest:true 与 return_to 时解耦自动跟随最新正式计划；互斥组合与非 true 取值分别被导航准入与计划取值校验拒绝。
  const explicitFollow = await openFormal({ follow_latest: true, return_to: overviewReturn }, 'analysis');
  assert.equal(formalCatalog.autoSelect, true, 'Explicit follow_latest:true auto-selects even when return_to is present');
  formalButton(explicitFollow.work, '返回').onClick(); assert.equal(formalLinks.at(-1).target, 'dashboard'); assert.strictEqual(formalLinks.at(-1).context, overviewReturn.context);
  await assert.rejects(openFormal({ follow_latest: true, plan_ref: actualPlan }, 'analysis'), invalidRestore);
  const badFollowValue = await openFormal({ follow_latest: false }, 'analysis');
  assert.equal(badFollowValue.work, null, 'Non-true follow_latest is rejected by APSPlanNavigation.accept');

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
  const outsideTaskRef = 'e'.repeat(48), outsideOpRef = 'f'.repeat(48);
  const hoverGraph = {
    state: 'available',
    reason: null,
    scope: 'full_plan',
    nodes: [
      { task_ref: selectedRef, operation_ref: navigationTask.operation_ref, batch_id: navigationTask.batch_id, piece_id: navigationTask.piece_id,
        sequence: navigationTask.sequence, process_label: navigationTask.process_label, start: navigationTask.start, end: navigationTask.end,
        predecessor_operation_refs: [], segments: [], reservation: null },
      { task_ref: outsideTaskRef, operation_ref: outsideOpRef, batch_id: navigationTask.batch_id, piece_id: navigationTask.piece_id,
        sequence: 20, process_label: '精加工', start: '2026-10-12T10:00:00', end: '2026-10-12T12:00:00',
        predecessor_operation_refs: [navigationTask.operation_ref], segments: [], reservation: null },
    ],
    critical_task_refs: [selectedRef, outsideTaskRef],
    critical_edges: [{ from_task_ref: selectedRef, to_task_ref: outsideTaskRef, edge_type: 'process' }],
  };
  let pendingHoverLoad = null;
  const hoverPayload = input => ({
    meta: { as_of: '2026-10-12T12:00:00', snapshot_ref: 'hover-1000-snapshot' },
    data: {
      scope: input,
      plan: { plan_ref: actualPlan, display_name: '正式计划', kind: 'official', is_current_official: true, version: 1 },
      resources: [{ ref: actualResource, label: '当前设备' }, { ref: plannedOperator, label: '计划人员' }],
      items: [hoverItem],
      task_count: 1,
      axis_span: { start: navigationTask.start, end: '2026-10-12T16:00:00' },
      execution_summary: { complete: 0, reported: 1, pending: 0, average_finish_deviation_minutes: null },
      gantt_graph: hoverGraph
    }
  });
  actualStubs['ActualGanttAPI.js'].load = async input => {
    if (pendingHoverLoad) {
      const wait = pendingHoverLoad;
      pendingHoverLoad = null;
      await wait.promise;
    }
    return hoverPayload(input);
  };
  Object.assign(actualWindow, { innerWidth: 1280, innerHeight: 800 });
  load(actualContext, 'GanttPresentation.js');
  load(actualContext, 'GanttGraph.js');
  const RealRouteList = load(actualContext, 'GanttRouteList.jsx').default;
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
  const expandChild = (childHooks, node, path = 'root') => {
    if (Array.isArray(node)) return node.map((item, idx) => expandChild(childHooks, item, path + '.' + idx));
    if (!node || typeof node !== 'object') return node;
    if (typeof node.type === 'function') {
      actualContext.React = childHooks.React;
      const rendered = childHooks.render(() => node.type(node.props), path);
      childHooks.flush();
      actualContext.React = hoverHooks.React;
      return expandChild(childHooks, rendered, path + '>');
    }
    return { ...node, props: { ...node.props, children: expandChild(childHooks, node.props && node.props.children, path) } };
  };
  const renderChild = (childHooks, Component, props) => expandChild(childHooks, { type: Component, props });
  const routeHooks = hooks(), chainHooks = hooks();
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
  // 真实多工序可用工艺图：通过渲染后的 GanttRouteList 真实点击范围外工序触发提示；同一计划换范围、刷新、改选报工或 focusRecent() 成功均清除旧提示。
  const outsideNotice = () => find(hoverTree, 'p', p => p.role === 'status' && p.children.join('').includes('这道工序不在当前'));
  const renderRouteList = () => {
    const routeProps = find(hoverTree, RealRouteList);
    assert(routeProps, 'Details panel renders real GanttRouteList');
    return { props: routeProps, tree: renderChild(routeHooks, RealRouteList, routeProps) };
  };
  const outside = async () => {
    const routeTree = renderRouteList().tree;
    const outsideBtn = find(routeTree, 'button', p => p['aria-label'] === '定位工序 分件 27 · 20 精加工');
    assert(outsideBtn && !outsideBtn.disabled, 'Real GanttRouteList renders enabled button for out-of-scope operation');
    outsideBtn.onClick();
    hoverTree = await renderHoverActual();
    assert(outsideNotice(), '点击真实工艺路线里的范围外工序按钮产生了范围提示');
  };
  await outside();
  find(hoverTree, ActualControls.Range).onApply({ plan_ref: actualPlan, plan_finish_date_from: '2026-10-12' });
  hoverTree = await renderHoverActual();
  assert(find(hoverTree, 'error').error && outsideNotice(), '无效范围没有改变当前读取结果');
  find(hoverTree, ActualControls.Range).onApply({ plan_ref: actualPlan });
  hoverTree = await renderHoverActual();
  assert.equal(find(hoverTree, 'error').error, null);
  assert.equal(outsideNotice(), null, '同一计划清除来源范围即撤下旧提示');
  await outside();
  find(hoverTree, 'button', p => p['aria-label'] === '刷新实际甘特').onClick();
  hoverTree = await renderHoverActual();
  assert.equal(outsideNotice(), null, '同一计划刷新后撤下旧提示');
  await outside();
  find(hoverTree, 'select', p => p['aria-label'] === '选择报工详情').onChange({ target: { value: hoverReports[1].report_ref } });
  hoverTree = await renderHoverActual();
  assert.equal(outsideNotice(), null, '改选报工后撤下旧提示');
  // focusRecent() 成功定位时清除旧定位提示。
  await outside();
  find(hoverTree, ActualControls.Toolbar).onFocusRecent();
  hoverTree = await renderHoverActual();
  assert.equal(outsideNotice(), null, 'focusRecent() 成功定位后清除旧定位提示');
  // 刷新在途（!result）时 5 个主动定位入口（含工具栏「定位最近报工」）全部禁用，刷新完成后自动恢复可点（Safety + Liveness）。
  const chainDetails = find(hoverTree, 'details', p => p.children && p.children[0] && p.children[0].props.children.join('') === '计划关键链');
  assert(chainDetails, 'Available critical graph renders 计划关键链 details section');
  chainDetails.onToggle({ currentTarget: { open: true } });
  hoverTree = await renderHoverActual();
  const locateReportBtn = () => find(hoverTree, 'button', p => Array.isArray(p.children) && p.children.join('') === '定位本次报工');
  const renderChain = () => {
    const chainProps = find(hoverTree, ActualControls.Chain);
    assert(chainProps, 'Expanded 计划关键链 renders Chain');
    return { props: chainProps, tree: renderChild(chainHooks, ActualControls.Chain, chainProps) };
  };
  const chainButtons = chainTree => {
    const all = [];
    const walk = node => {
      if (!node || typeof node !== 'object') return;
      if (node.type === 'button' && node.props && node.props.className === 'fg-chain-node') all.push(node.props);
      for (const child of (node.props && node.props.children ? node.props.children : []).flat(Infinity)) walk(child);
    };
    walk(chainTree);
    return all;
  };
  assert.equal(find(hoverTree, ActualControls.Toolbar).canLocateSelected, true);
  assert.equal(find(hoverTree, ActualControls.Toolbar).focusTarget.available, true, '有当前结果时工具栏「定位最近报工」可用');
  assert.equal(locateReportBtn().disabled, false, '有当前结果和报工时「定位本次报工」可点');
  assert.equal(renderRouteList().props.disabled, false, '有当前结果时 GanttRouteList 可点');
  {
    const beforeChain = renderChain(), btns = chainButtons(beforeChain.tree);
    assert(btns.length >= 2 && btns.every(b => !b.disabled), '有当前结果时关键链节点全部可点');
  }
  let releaseRefresh;
  pendingHoverLoad = { promise: new Promise(resolve => { releaseRefresh = resolve; }) };
  find(hoverTree, 'button', p => p['aria-label'] === '刷新实际甘特').onClick();
  hoverTree = await renderHoverActual();
  assert.equal(find(hoverTree, ActualControls.Toolbar).canLocateSelected, false, '刷新在途（!result）工具栏定位选中工序不可点');
  assert.equal(find(hoverTree, ActualControls.Toolbar).focusTarget.available, false, '刷新在途（!result）工具栏「定位最近报工」禁用');
  assert.equal(locateReportBtn().disabled, true, '刷新在途（!result）详情「定位本次报工」禁用');
  {
    const duringRoute = renderRouteList();
    assert.equal(duringRoute.props.disabled, true, '刷新在途（!result）GanttRouteList 传入 disabled=true');
    const outsideBtn = find(duringRoute.tree, 'button', p => p['aria-label'] === '定位工序 分件 27 · 20 精加工');
    assert.equal(outsideBtn.disabled, true, '刷新在途（!result）工艺路线按钮禁用');
  }
  {
    const duringChain = renderChain(), btns = chainButtons(duringChain.tree);
    assert.equal(duringChain.props.disabled, true, '刷新在途（!result）Chain 传入 disabled=true');
    assert(btns.length >= 2 && btns.every(b => b.disabled === true), '刷新在途（!result）所有 .fg-chain-node 按钮禁用');
  }
  releaseRefresh();
  hoverTree = await renderHoverActual();
  assert.equal(find(hoverTree, ActualControls.Toolbar).canLocateSelected, true, '刷新完成后工具栏定位恢复可点');
  assert.equal(find(hoverTree, ActualControls.Toolbar).focusTarget.available, true, '刷新完成后工具栏「定位最近报工」恢复可用');
  assert.equal(locateReportBtn().disabled, false, '刷新完成后「定位本次报工」恢复可点');
  assert.equal(renderRouteList().props.disabled, false, '刷新完成后 GanttRouteList 恢复可点');
  {
    const afterChain = renderChain(), btns = chainButtons(afterChain.tree);
    assert.equal(afterChain.props.disabled, false, '刷新完成后 Chain 恢复可点');
    assert(btns.length >= 2 && btns.every(b => !b.disabled), '刷新完成后所有 .fg-chain-node 恢复可点');
  }
  routeHooks.unmount(); chainHooks.unmount(); hoverHooks.unmount();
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
  const planBoard = { scrollLeft: 0, scrollTop: 0, clientWidth: 1000, clientHeight: 440, scrollIntoView() {} };
  Object.assign(OverviewPlanModel, { prepareTasks: () => ({ items: overviewTasks.map(task => ({ task, point: overviewStubs['PointContract.js'].isPoint(task), start: overviewInstant(task.start), end: overviewInstant(task.end) })) }), groupPrepared: value => value, selectPrepared: value => value, layoutPrepared(_, width) { planWidths.push(width); return { start: planStart, end: planEnd, rows: [], tasks: [],
    groupCount: 0, height: 0, barLocations: new Map(), collapsedBarGroups: new Map(), conflicts: new Set(), labels: {}, taskOrder: new Map() }; }, visibleRows: rows => rows });
  stub(overviewContext, { 'ResourceControls.jsx': { Button: 'button', Icon: 'icon', TimelineZoom: 'plan-zoom', timelineZoomKey: () => null },
    'WorkbenchFormat.js': { compactDateTime: String }, 'WorkbenchControls.jsx': { usePrintLayout: () => printing, EmptyState: 'empty' },
    'GanttPresentationUI.jsx': { ExpandableFrame: 'expandable-frame', Axis: 'axis' }, 'GanttGraphLayer.jsx': { Controls: 'graph-controls', Lines: 'graph-lines' },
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
    scope: { range_start: null, range_end: null }, plan_span: { start: conflictScope.range_start, end: conflictScope.range_end }, time_scope: conflictScope,
    projections: { baseline: { state: 'unavailable' }, delivery_risks: { items: [] }, calendar: { resources: [] }, occupancy: { state: 'available', basis: 'selected_plan_only', plan_ref: 'plan', time_scope: conflictScope, resources: [conflictResource, nonConflictOverlapResource], issues: [] } } };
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
    start: '2026-10-12T0' + hour + ':00:00', end: '2026-10-12T' + String(hour + 1).padStart(2, '0') + ':00:00', machine_ref: 'machine', machine_label: '建稿时机床', operator_ref: null, operator_label: null, issues: [], quantity: 1, batch_quantity: 1, piece_id: null,
    operation_effort: { counted_in_after: true, frozen_reason: null } }));
  // 每道任务带当前侧已结算的有效占用段（task.occupancy）；零时长点为空数组。
  trialTasks.forEach(task => { task.occupancy = [{ start: task.start, end: task.end, machine_ref: task.machine_ref, operator_ref: task.operator_ref }]; });
  trialTasks.push({ ...trialTasks[1], task_ref: 'point', start: trialTasks[1].end, event_kind: 'point', duration_seconds: 0, occupies_resources: false, occupancy: [] });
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
  const trialValues = { mode: 'machine', baseline: false, only_changed: false, query: '' }, trialPreferencePatches = [], trialLaneLabels = new Set();
  const trialGanttStubs = { 'TrialControls.jsx': { Button: 'button', Tabs: 'tabs', Pager: 'pager', timeLabel: String, number: String },
    'ResourceControls.jsx': { TimelineZoom: 'zoom', timelineZoomKey: () => null, timelineZoomStep: z => z }, 'WorkbenchControls.jsx': { usePrintLayout: () => false }, 'TrialViewState.js': { useView: () => ({ value: trialValues, change(patch) { trialPreferencePatches.push(patch); Object.assign(trialValues, patch); return true; } }), Notice: 'notice' },
    'GanttPresentationUI.jsx': { ExpandableFrame: 'expandable-frame', Axis: 'axis' }, 'GanttPresentation.js': { axis: () => ({ ticks: [] }),
      laneResource: (mode, label) => { trialLaneLabels.add(label('machine') + ' / ' + label('operator')); return ''; },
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
  const trialGanttRender = () => trialGanttHooks.render(() => TrialGantt({ data: trialGanttData, selected: trialSelected, onInspect() {}, detailsOpen: false, onToggleDetails() {} }));
  let trialGanttTree = trialGanttRender();
  assert.equal(trialBatchSets, 1); assert.equal(trialBatchChecks, 3);
  // A3：甘特条上的资源名读任务自带的名称（建稿时记下的），不按资源目录（目录里叫「机床」）取；不占人员的写明。
  assert.deepEqual([...trialLaneLabels], ['建稿时机床 / 不占设备人员']);
  find(trialGanttTree, 'div', props => props.className === 'tt-board').ref.current = { scrollLeft: 100, scrollTop: 0, clientWidth: 1000, clientHeight: 400, scrollIntoView() {}, getBoundingClientRect: () => ({ top: 0, left: 0, width: 1000, height: 400 }), querySelector: sel => sel === '.tt-corner' ? { getBoundingClientRect: () => ({ width: 100 }) } : sel === '.tt-axis' ? { offsetHeight: 52 } : null };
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
  assert.equal(trialBatchSets, 1, 'Switching the original scope off and on reuses the batch membership set'); const scopedTrialChecks = trialBatchChecks;
  trialValues.query = ' 加工 '; trialGanttTree = trialGanttRender();
  assert.equal(trialBatchSets, 1, 'Typing a search reuses the batch membership set'); assert.equal(trialBatchChecks, scopedTrialChecks + 3);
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
  // MINOR #2：资源改名后，试调搜索按条上与详情显示的冻结名、「编码 · 冻结名」和目录现名都能搜到；原安排一侧的冻结名只在打开对照时参与搜索。
  {
    const savedValues = { ...trialValues }, savedSelected = trialSelected;
    const renamed = [0, 1].map(index => ({ ...trialTasks[index], task_ref: 'renamed-' + index, batch_id: 'B-RENAMED-' + index,
      original: { ...trialTasks[index].original, machine_label: '原机床' } }));
    const renamedData = { tasks: renamed, task_count: renamed.length, scope: {}, resources: { machines: [{ ref: 'machine', business_code: 'M1', label: '五轴中心' }], operators: [] } };
    const searchRows = (query, baseline = false) => {
      Object.assign(trialValues, { mode: 'machine', baseline, only_changed: false, query });
      const tree = trialGanttHooks.render(() => TrialGantt({ data: renamedData, selected: null, onInspect() {}, detailsOpen: false, onToggleDetails() {} }));
      return ['renamed-0', 'renamed-1'].filter(ref => find(tree, 'div', props => props['data-trial-task'] === ref));
    };
    assert.deepEqual(searchRows('建稿时机床'), ['renamed-0', 'renamed-1'], '按条上显示的冻结名搜得到');
    assert.deepEqual(searchRows('M1 · 建稿时机床'), ['renamed-0', 'renamed-1'], '按「编码 · 冻结名」搜得到');
    assert.deepEqual(searchRows('五轴中心'), ['renamed-0', 'renamed-1'], '按目录现名照样搜得到');
    assert.deepEqual(searchRows('原机床'), [], '没打开对照时原安排的冻结名不参与搜索');
    assert.deepEqual(searchRows('原机床', true), ['renamed-0', 'renamed-1'], '打开对照后按原安排的冻结名搜得到');
    Object.assign(trialValues, savedValues); trialSelected = savedSelected; trialGanttTree = trialGanttRender();
  }
  // A6：「原显示范围」只表达来源实际生效的结构筛选（成对起止、批次、资源）。只有搜索词或只有分组偏好时不显示开关、也不筛行；
  // 时间窗按整道工序的选定安排或任一有效占用段判断，设备、人员只按实际占用段判断，多个条件分别判断再取交集，不要求命中同一段，命中即整道显示。
  {
    const at = clock => '2026-10-12T' + clock + ':00';
    const segment = (start, end, machine, operator) => ({ start: at(start), end: at(end), machine_ref: machine, operator_ref: operator });
    const arranged = (task_ref, batch_ref, batch_id, start, end, machine_ref, operator_ref, occupancy) => {
      const task = { ...trialTasks[0], task_ref, batch_ref, batch_id, start: at(start), end: at(end), machine_ref, operator_ref, occupancy };
      task.original = { start: task.start, end: task.end, machine_ref, operator_ref };
      return task;
    };
    // 暂停后换机重排：08:00-09:00 已在 m2/o2 上报工（历史段），余段改到 m1/o1，选定安排与尾段预约都是 13:00-15:00 的 m1/o1。
    const split = arranged('a6-split', 'batch-a', 'B1', '13:00', '15:00', 'm1', 'o1', [segment('08:00', '09:00', 'm2', 'o2'), segment('13:00', '15:00', 'm1', 'o1')]);
    const single = arranged('a6-single', 'batch-b', 'B2', '08:00', '09:00', 'm3', null, [segment('08:00', '09:00', 'm3', null)]);
    // 报工资源由 m4/o4 更正为 m5/o5：执行锚定的选定安排仍写 m4/o4，实际占用已是 m5/o5。
    const corrected = arranged('a6-corrected', 'batch-c', 'B3', '10:00', '11:00', 'm4', 'o4', [segment('10:00', '11:00', 'm5', 'o5')]);
    // 零工时点选定了设备（trialTasks[2] 的 machine），但不占设备人员，占用段为空。
    const point = { ...trialTasks[2], task_ref: 'a6-point', batch_ref: 'batch-a' };
    const scopedData = { tasks: [split, single, corrected, point], task_count: 4, resources: trialGanttData.resources };
    let scopedSelected = null;
    const renderScoped = scope => trialGanttHooks.render(() => TrialGantt({ data: { ...scopedData, scope }, selected: scopedSelected, onInspect() {}, detailsOpen: false, onToggleDetails() {} }), 'a6-scope');
    const shownRows = tree => { const refs = []; (function walk(node) { if (!node || !node.props) return; if (node.type === 'div' && node.props['data-trial-task'] !== undefined) refs.push(node.props['data-trial-task']); node.props.children.flat(Infinity).forEach(walk); })(tree); return refs.sort(); };
    const limitBox = tree => { const label = find(tree, 'label', props => props.children.includes('原显示范围')); return label && label.children.find(child => child && child.type === 'input').props; };
    trialValues.baseline = false; trialValues.only_changed = false; trialValues.query = '';
    for (const scope of [{}, { query: '' }, { query: '加工' }, { resource_type: 'operator' }]) {
      const tree = renderScoped(scope);
      assert.equal(limitBox(tree), null, '没有结构筛选时不显示「原显示范围」：' + JSON.stringify(scope));
      assert.deepEqual(shownRows(tree), ['a6-corrected', 'a6-point', 'a6-single', 'a6-split'], '没有结构筛选时不筛行：' + JSON.stringify(scope));
    }
    for (const [scope, expected, message] of [
      [{ range_start: at('08:00'), range_end: at('09:00') }, ['a6-single', 'a6-split'], '只覆盖历史占用段的时间窗也选中整道工序'],
      [{ batch_refs: [] }, [], '显式空批次表示零匹配，开关仍然有效'],
      [{ resource_type: 'machine', resource_ref: 'm2' }, ['a6-split'], '历史段占用 m2，按 m2 筛也命中整道工序'],
      [{ resource_type: 'machine', resource_ref: 'm1' }, ['a6-split'], '尾段占用 m1，按 m1 筛命中整道工序'],
      [{ resource_type: 'operator', resource_ref: 'o2' }, ['a6-split'], '人员按占用段的人员判断，历史段的 o2 也命中'],
      [{ resource_type: 'machine', resource_ref: 'm4' }, [], '报工更正后旧锚的选定设备不再算实占'],
      [{ resource_type: 'operator', resource_ref: 'o5' }, ['a6-corrected'], '报工更正后按实际占用的人员判断'],
      [{ resource_type: 'machine', resource_ref: 'machine' }, [], '零工时点不占设备，选定设备不算命中'],
      [{ resource_type: 'batch', resource_ref: 'batch-b' }, ['a6-single'], '批次资源按 batch_ref 判断'],
      [{ range_start: at('08:00'), range_end: at('09:00'), resource_type: 'machine', resource_ref: 'm1' }, ['a6-split'], '时间与资源分别判断再取交集，不要求命中同一段'],
      [{ range_start: at('09:30'), range_end: at('12:00'), batch_refs: ['batch-a'] }, ['a6-point'], '时间与批次取交集，点事件按发生时刻'],
    ]) {
      const tree = renderScoped(scope);
      assert.equal(limitBox(tree).checked, true, '结构筛选显示「原显示范围」并默认启用：' + message);
      assert.deepEqual(shownRows(tree), expected, message);
    }
    // 关掉开关只放开结构条件，搜索照常生效；被结构条件隐去的选中工序由同一条件揭示。
    let tree = renderScoped({ resource_type: 'machine', resource_ref: 'm2' });
    limitBox(tree).onChange({ target: { checked: false } }); tree = renderScoped({ resource_type: 'machine', resource_ref: 'm2' });
    assert.deepEqual(shownRows(tree), ['a6-corrected', 'a6-point', 'a6-single', 'a6-split'], '关掉「原显示范围」后显示全部工序');
    trialValues.query = 'B2'; tree = renderScoped({ resource_type: 'machine', resource_ref: 'm2' });
    assert.deepEqual(shownRows(tree), ['a6-single'], '关掉开关后搜索框照常筛选'); trialValues.query = '';
    limitBox(tree).onChange({ target: { checked: true } }); scopedSelected = 'a6-single'; tree = renderScoped({ resource_type: 'machine', resource_ref: 'm2' });
    assert(find(tree, 'div', props => props.role === 'status' && props.className === 'tt-notice'), '被结构筛选隐去的选中工序有明确提示');
    find(tree, 'button', props => props.children.includes('显示并定位选中工序')).onClick(); tree = renderScoped({ resource_type: 'machine', resource_ref: 'm2' });
    assert.equal(limitBox(tree).checked, false, '揭示被结构筛选隐去的选中工序时放开「原显示范围」');
    assert(shownRows(tree).includes('a6-single'));
  }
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
    occupancy: [],
  };
  assert.equal(load(vm.createContext({ window: {} }), 'PointContract.js').isPoint(zeroActualTask), false, 'Positive-standard zero-duration actual anchor is not a zero-hour point event');
  trialValues.baseline = true; trialValues.only_changed = false; trialValues.query = '';
  const zeroAnchorData = { ...trialGanttData, tasks: [trialTasks[0], zeroActualTask], task_count: 2 };
  const zeroAnchorTree = trialGanttHooks.render(() => TrialGantt({ data: zeroAnchorData, selected: null, onInspect: ref => zeroActualSelected.push(ref), detailsOpen: false, onToggleDetails() {} }));
  const zeroAnchorMarker = find(zeroAnchorTree, 'point', props => props['data-task-ref'] === 'zero-actual-anchor');
  assert(zeroAnchorMarker, 'Positive-standard zero-duration actual anchor renders a visible point marker');
  assert.equal(zeroAnchorMarker['data-actual-zero-anchor'], 'true');
  assert.equal(zeroAnchorMarker.tone, 'success');
  assert(zeroAnchorMarker.title.includes('报工零时长完工结案'), zeroAnchorMarker.title);
  zeroAnchorMarker.onSelect();
  assert.deepEqual(zeroActualSelected, ['zero-actual-anchor']);
  const zeroAnchorBaseline = find(zeroAnchorTree, 'button', props => props.className === 'tt-baseline' && props['data-baseline-ref'] === 'zero-actual-anchor');
  assert(zeroAnchorBaseline, 'Original positive-duration arrangement remains a baseline bar');
  assert(zeroAnchorMarker.title.endsWith('\n报工零时长完工结案 · 按实绩固定 · 不占设备人员'), zeroAnchorMarker.title);
  // B4：撤销零时长完工报工后，execution_anchor 照旧下发、issues 带 scenario_execution_anchor_outdated。几何上仍是零时长锚，
  // 保留可见可点的 critical 菱形；PointGantt.Marker 的标题与读屏标签、悬浮提示都取同一 title，改说原试调安排，不再说按实绩固定。
  const outdatedZeroTask = { ...zeroActualTask, task_ref: 'zero-actual-outdated',
    issues: [{ code: 'scenario_execution_anchor_outdated', task_ref: 'zero-actual-outdated', message: '这份试调保留的时间或资源与实际报工不同，请从当前正式计划重新发起试调。', severity: 'blocker' }] };
  const outdatedZeroData = { ...zeroAnchorData, tasks: [trialTasks[0], outdatedZeroTask] };
  const renderOutdatedZero = () => trialGanttHooks.render(() => TrialGantt({ data: outdatedZeroData, selected: null, onInspect: ref => zeroActualSelected.push(ref), detailsOpen: false, onToggleDetails() {} }));
  let outdatedZeroTree = renderOutdatedZero();
  const outdatedZeroMarker = find(outdatedZeroTree, 'point', props => props['data-task-ref'] === 'zero-actual-outdated');
  assert(outdatedZeroMarker && outdatedZeroMarker['data-actual-zero-anchor'] === 'true', 'Outdated zero-duration anchor keeps its visible point marker');
  assert.equal(outdatedZeroMarker.tone, 'critical');
  assert(outdatedZeroMarker.title.endsWith('\n原试调安排 · 报工依据已变更') && !outdatedZeroMarker.title.includes('按实绩固定'), outdatedZeroMarker.title);
  const RealMarker = load(vm.createContext({ window: {}, React: hooks().React }), 'PointGantt.jsx').Marker;
  assert.equal(RealMarker(outdatedZeroMarker).props['aria-label'], outdatedZeroMarker.title, 'Screen-reader label reads the same title');
  outdatedZeroMarker.onHover({ clientX: 200, clientY: 200 }); outdatedZeroTree = renderOutdatedZero();
  assert.deepEqual(find(outdatedZeroTree, 'div', props => props.role === 'tooltip').children, [outdatedZeroMarker.title]);
  outdatedZeroMarker.onSelect(); outdatedZeroTree = renderOutdatedZero();
  assert.deepEqual(zeroActualSelected, ['zero-actual-anchor', 'zero-actual-outdated']);
  assert(!find(outdatedZeroTree, 'div', props => props.role === 'tooltip'), 'Selecting the marker clears its hover tooltip');
  // 范围左边界含实绩锚：恰好落在 scope.range_start 上的正定额零时长实绩锚及其原安排对照条可见，落在右边界 range_end 上按半开区间排除。
  const boundaryData = { ...zeroAnchorData, scope: { range_start: '2026-10-12T10:00:00', range_end: '2026-10-12T18:00:00' } };
  const boundaryTree = trialGanttHooks.render(() => TrialGantt({ data: boundaryData, selected: null, onInspect() {}, detailsOpen: false, onToggleDetails() {} }));
  assert(find(boundaryTree, 'point', props => props['data-task-ref'] === 'zero-actual-anchor'), 'Zero-duration actual anchor at scope.range_start stays visible');
  assert(find(boundaryTree, 'button', props => props.className === 'tt-baseline' && props['data-baseline-ref'] === 'zero-actual-anchor'), 'Baseline bar stays visible alongside zero-duration actual anchor at scope.range_start');
  const rightBoundaryData = { ...zeroAnchorData, scope: { range_start: '2026-10-12T08:00:00', range_end: '2026-10-12T10:00:00' } };
  const rightBoundaryTree = trialGanttHooks.render(() => TrialGantt({ data: rightBoundaryData, selected: null, onInspect() {}, detailsOpen: false, onToggleDetails() {} }));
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
    selected: null, onInspect() {}, detailsOpen: false, onToggleDetails() {},
  }));
  assert(find(origPointTree, 'button', props => props['data-task-ref'] === 'orig-point-pos-actual'), 'Positive-duration actual anchor renders a bar');
  const origPointBaselineMarker = find(origPointTree, 'point', props => props['data-baseline-ref'] === 'orig-point-pos-actual');
  assert(origPointBaselineMarker, 'Original zero-duration point arrangement renders a visible baseline point marker even when current anchor has positive duration');
  assert.equal(origPointBaselineMarker.tone, 'before');
  assert(!find(origPointTree, 'button', props => props.className === 'tt-baseline' && props['data-baseline-ref'] === 'orig-point-pos-actual'), '零时长原安排不画成区间条');
  // 真零定额工序（准备、单件工时都是 0）的建稿零跨度完工锚补正成正时长或报工被撤销后，后端收回当前任务的点事件三键：
  // 当前任务只留旧零跨度（start === end）、execution_anchor 与锚失效问题，原安排仍带三键。两态给前端的是同一形状，
  // 甘特由 isZeroActualAnchor 画成窗口左端可点的 critical 菱形，标题与读屏标签都说原试调安排；原安排轨照旧画原点。
  const revokedPointAnchor = {
    ...trialTasks[0],
    task_ref: 'zero-standard-outdated-anchor',
    start: '2026-10-12T10:00:00',
    end: '2026-10-12T10:00:00',
    original: {
      start: '2026-10-12T10:00:00', end: '2026-10-12T10:00:00',
      machine_ref: 'machine', operator_ref: null,
      event_kind: 'point', duration_seconds: 0, occupies_resources: false,
    },
    execution_anchor: { basis: 'completed_actuals', message: '报工零时长完工结案' },
    issues: [{ code: 'scenario_execution_anchor_outdated', task_ref: 'zero-standard-outdated-anchor', message: '这份试调保留的时间或资源与实际报工不同，请从当前正式计划重新发起试调。', severity: 'blocker' }],
    locked: true,
    occupancy: [],
  };
  const RealPointContract = load(vm.createContext({ window: {} }), 'PointContract.js');
  assert(!RealPointContract.isPoint(revokedPointAnchor) && RealPointContract.isPoint(revokedPointAnchor.original), 'Only the original arrangement still carries the point event keys');
  const revokedPointSelected = [];
  const revokedPointTree = trialGanttHooks.render(() => TrialGantt({
    data: { ...trialGanttData, scope: { range_start: '2026-10-12T10:00:00', range_end: '2026-10-12T18:00:00' }, tasks: [revokedPointAnchor], task_count: 1 },
    selected: null, onInspect: ref => revokedPointSelected.push(ref), detailsOpen: false, onToggleDetails() {},
  }));
  const revokedPointMarker = find(revokedPointTree, 'point', props => props['data-task-ref'] === 'zero-standard-outdated-anchor');
  assert(revokedPointMarker && revokedPointMarker['data-actual-zero-anchor'] === 'true', 'At the window start the outdated zero-standard anchor is the zero-duration anchor marker');
  assert.equal(revokedPointMarker.tone, 'critical');
  assert(revokedPointMarker.title.endsWith('\n原试调安排 · 报工依据已变更') && !revokedPointMarker.title.includes('不占设备人员'), revokedPointMarker.title);
  assert.equal(RealMarker(revokedPointMarker).props['aria-label'], revokedPointMarker.title, 'Screen-reader label reads the same title');
  revokedPointMarker.onSelect();
  assert.deepEqual(revokedPointSelected, ['zero-standard-outdated-anchor']);
  const revokedOriginalMarker = find(revokedPointTree, 'point', props => props['data-baseline-ref'] === 'zero-standard-outdated-anchor');
  assert(revokedOriginalMarker && revokedOriginalMarker.tone === 'before', 'The original arrangement track still draws the original point');
  assert(revokedOriginalMarker.title.startsWith('原安排 · ') && revokedOriginalMarker.title.endsWith('\n零工时工序 · 0 小时 · 不占设备人员'), revokedOriginalMarker.title);
  assert(!find(revokedPointTree, 'button', props => props.className === 'tt-baseline' && props['data-baseline-ref'] === 'zero-standard-outdated-anchor'));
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
    selected: null, onInspect() {}, detailsOpen: false, onToggleDetails() {},
  }));
  const shortTrialBtn = find(shortTrialTree, 'button', props => props['data-task-ref'] === 'short-minute-trial');
  assert.equal(shortTrialBtn.style.minWidth, '4px', 'TrialGantt 正时长短条保底最小可视宽 4px');
  const shortTrialBase = find(shortTrialTree, 'button', props => props.className === 'tt-baseline' && props['data-baseline-ref'] === 'short-minute-trial');
  assert.equal(shortTrialBase.style.minWidth, '4px', 'TrialGantt 正时长原安排短条保底最小可视宽 4px');
  assert(trialLineWidths[0] > 0 && trialLineWidths[0] < 1, 'TrialGantt 条内文字阈值仍按真实比例宽度计算');
  trialGanttHooks.unmount();

  // Toolbar reuses model.counts and data.execution_summary without rescanning deadlines.
  const toolbarHooks = hooks(); let deadlineVisits = 0;
  const toolbarData = { task_count: 3, execution_summary: { complete: 1, reported: 1, pending: 1 },
    items: [{ task: { task_ref: 'one' }, deviation: { finish_late: true, unclosed: false } },
      { task: { task_ref: 'two' }, deviation: { finish_late: false, unclosed: true } },
      { task: { task_ref: 'three' }, deviation: { finish_late: false, unclosed: true } }] };
  const toolbarStubs = { 'ResourceControls.jsx': { Button: 'button', Icon: 'icon', TimelineZoom: 'zoom' }, 'WorkbenchTerms.js': { overdue: '超期' },
    'ActualGanttModel.js': { ...ActualGanttModel.default, deadlines(item) { deadlineVisits++; return ActualGanttModel.deadlines(item); },
      wire() { assert.fail('Deadlines no longer convert an unused date'); }, tickStep: () => 1, tickLabel: String } };
  const toolbarContext = vm.createContext({ window: {}, __wbStubs: toolbarStubs, React: toolbarHooks.React }); const ToolbarActualControls = load(toolbarContext, 'ActualGanttControls.jsx');
  const toolbarProps = { data: toolbarData, model: { groups: [], items: toolbarData.items, counts: { all: 3, finishLate: 1, unclosed: 2 }, shownRefs: new Set(toolbarData.items.map(item => item.task.task_ref)) }, view: { mode: 'machine', query: '', late: 'all', feedback: 'all', collapsed: {}, selected: null }, width: 640, zoom: 1, canLocateSelected: false, focusTarget: null, onFocusRecent() {}, exportReady: true };
  const toolbar = toolbarHooks.render(() => ToolbarActualControls.Toolbar(toolbarProps));
  toolbarHooks.render(() => ToolbarActualControls.Toolbar({ ...toolbarProps, width: 1000 })); assert.equal(deadlineVisits, 0);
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
  const initialized = field.initialize({ record: null, action: 'create', previousReport: field.previous(currentTask), handler: '张三', now: new Date('2030-01-01T00:00:00Z') });
  assert.equal(initialized.draft.actual_start, '2026-09-09T10:00:00');
  assert.equal(initialized.draft.actual_end, '2030-01-01T08:00:00');
  assert.equal(initialized.draft.actual_machine_ref, '');
  assert.equal(initialized.draft.actual_operator_ref, '');
  // 本机经办人记忆只在开窗时读一次：草稿与脏判断基线共用这个初值，预填本身不算改动。
  assert.deepEqual([initialized.draft.declared_operator, initialized.initialDraft.declared_operator], ['张三', '张三']);
  const createInput = (value, choice = null) => contract.input(value, { task: currentTask, record: null, action: 'create', choice });
  assert.equal(createInput(initialized.draft).actual_end, '2030-01-01T08:00:00');
  assert.equal(createInput(initialized.draft).declared_operator, '张三');
  // 缺授权二选一：选哪项就只带哪项；没选时两项都不带。
  assert.deepEqual(['temporary_cover', 'grant_machine_permission'].map(key => key in createInput(initialized.draft)), [false, false]);
  assert.equal(createInput(initialized.draft, 'temporary_cover').temporary_cover, true);
  assert.equal('grant_machine_permission' in createInput(initialized.draft, 'temporary_cover'), false);
  assert.equal(createInput(initialized.draft, 'grant_machine_permission').grant_machine_permission, true);
  // 外协工序不提交实际设备、人员和有效工时。
  const externalTask = { ...currentTask, source: 'external' };
  const externalInput = contract.input({ ...initialized.draft, effective_processing_hours: '2', actual_machine_ref: 'm', actual_operator_ref: 'o' },
    { task: externalTask, record: null, action: 'create', choice: null });
  assert.deepEqual(['actual_machine_ref', 'actual_operator_ref', 'effective_processing_hours'].map(key => key in externalInput), [false, false, false]);
  assert.equal(contract.fieldReadonly(externalTask, null, 'create', 'effective_processing_hours'), true);
  // 补齐原因选填（存空串），更正原因必填。
  const maintainedRecord = { revision_ref: 'rev-1', completed_quantity: 1, actual_start: null, actual_end: null, effective_processing_hours: null,
    actual_machine_ref: null, actual_operator_ref: null, remark: null };
  const maintainedDraft = { ...contract.draft(maintainedRecord), remark: '补记', declared_operator: '' };
  assert.equal(contract.input(maintainedDraft, { task: currentTask, record: maintainedRecord, action: 'supplement', choice: null }).reason, '');
  assert.throws(() => contract.input(maintainedDraft, { task: currentTask, record: maintainedRecord, action: 'correct', choice: null }), /请核对标红的项/);
  // 有效工时提交前只确认能解析成有限数（D6-6）；取值范围归后端，422 带字段路径标红。解析不了的才在本地标红。
  const enteredHours = hours => createInput({ ...initialized.draft, actual_start: '', actual_end: '', effective_processing_hours: hours });
  assert.equal(enteredHours('1.25').effective_processing_hours, 1.25);
  assert.equal(enteredHours('-1').effective_processing_hours, -1);
  assert.throws(() => enteredHours('abc'), /请核对标红的项/);
  // FieldContract.hours 与全站 WorkbenchFormat.magnitude 对齐：极小正工时显示「不到 0.001」，真 0 保持「0」。
  assert.deepEqual([0, 0.0002, 0.125, 1.5].map(contract.hours), ['0', '不到 0.001', '0.125', '1.5']);
  const fieldHooks = hooks(); fieldContext.React = fieldHooks.React;
  stub(fieldContext, { 'FieldControls.jsx': { Button: 'button', ErrorBox: 'error', Feedback: 'feedback', Modal: 'modal' }, 'ResourceControls.jsx': { Field: 'field', Choice: 'choice', focusFirstInvalid() {} },
    'WorkbenchHandlerMemory.js': { useHint: () => '', useFormMemory: () => ({ open: () => '' }) } });
  const FieldEditorFields = load(fieldContext, 'FieldEditorFields.jsx');
  const FieldEditor = load(fieldContext, 'FieldEditor.jsx');
  const renderFieldInputs = (overrides = {}) => fieldHooks.render(() => FieldEditorFields({
    task: currentTask, record: null, action: 'create', draft: initialized.draft, selectedResources: {}, suggestions: {}, disabled: false, first: {}, change() {}, ...overrides
  }));
  const fieldInput = (tree, label) => find(tree, 'input', props => props['aria-label'] === label);
  const fieldOutput = (tree, label) => find(tree, 'output', props => props['aria-label'] === label).children.join('');
  const regularRecord = { report_ref: 'rep-1', revision_ref: 'rev-1', report_no: 'R1', recorded_against_task_ref: 'current-task',
    completed_quantity: 0, actual_start: initialized.draft.actual_start, actual_end: initialized.draft.actual_end,
    effective_processing_hours: 1, actual_machine_ref: 'original-machine', actual_machine_label: '精密车床', actual_machine_business_code: 'M120', actual_machine_recordable_now: true,
    actual_operator_ref: 'original-operator', actual_operator_label: '张三', actual_operator_business_code: 'O09', actual_operator_recordable_now: true, remark: '原备注',
    write_context: { write_token: 'tok-1', capabilities: { correct: true, supplement: true }, blocked_reasons: [] } };
  const selectedMachineMeta = { ref: 'original-machine', business_code: 'M120', label: '精密车床', status: null, fields: {} };
  const selectedOperatorMeta = { ref: 'original-operator', business_code: 'O09', label: '张三', status: null, fields: {} };
  const changeCalls = [];
  const correctTree = renderFieldInputs({
    record: regularRecord, action: 'correct', draft: contract.draft(regularRecord),
    selectedResources: { actual_machine_ref: selectedMachineMeta, actual_operator_ref: selectedOperatorMeta },
    change: (...args) => changeCalls.push(args),
  });
  assert.equal(fieldInput(correctTree, '本次完成数量').disabled, false);
  assert.equal(find(correctTree, 'div', props => props.className === 'field-entry-grid')['data-field-columns'], 3);
  const machineChoice = find(correctTree, 'choice', props => props.field.key === 'actual_machine_ref');
  assert.equal('original' in machineChoice, false, 'FieldEditorFields 不再构造伪 original 桥接');
  assert.deepEqual(machineChoice.selectedMeta, selectedMachineMeta,
    'FieldEditorFields 透传 selectedResources.actual_machine_ref 为 Choice.selectedMeta');
  const operatorChoice = find(correctTree, 'choice', props => props.field.key === 'actual_operator_ref');
  assert.deepEqual(operatorChoice.selectedMeta, selectedOperatorMeta,
    'FieldEditorFields 透传 selectedResources.actual_operator_ref 为 Choice.selectedMeta');
  const nextMachineMeta = { ref: 'next-machine', business_code: 'M200', label: '立式加工中心', status: 'active', fields: {} };
  machineChoice.onChange('next-machine', nextMachineMeta);
  assert.deepEqual(changeCalls, [['actual_machine_ref', 'next-machine', nextMachineMeta]],
    'FieldEditorFields 向 change 透传 onChange 的第三参 selectedMeta');
  // FieldEditor 在更正模式从 record 初始化 selectedResources，在新建模式点击「复制上一条」从 previousReport 生成 selectedResources。
  {
    const editorHooks = hooks();
    fieldContext.React = editorHooks.React;
    const editorCmd = { busy: false, unconfirmed: false, stale: false, phase: 'idle', error: null, clearRejection() {} };
    const editorBasis = { usable: () => true };
    const correctEditorTree = editorHooks.render(() => FieldEditor({
      task: currentTask, record: regularRecord, action: 'correct', basis: editorBasis, command: editorCmd,
      retained: null, onDraft() {}, onRefresh() {}, onClose() {},
    }), 'editor-correct');
    const plain = value => JSON.parse(JSON.stringify(value));
    const correctFieldsEl = find(correctEditorTree, FieldEditorFields.FieldEditorFields);
    const correctExpanded = FieldEditorFields(correctFieldsEl);
    assert.deepEqual(plain(find(correctExpanded, 'choice', props => props.field.key === 'actual_machine_ref').selectedMeta), selectedMachineMeta,
      'FieldEditor 更正模式从 record 生成页外设备 selectedMeta（含 business_code/label/status:null/fields:{}）');
    assert.deepEqual(plain(find(correctExpanded, 'choice', props => props.field.key === 'actual_operator_ref').selectedMeta), selectedOperatorMeta,
      'FieldEditor 更正模式从 record 生成页外人员 selectedMeta（含 business_code/label/status:null/fields:{}）');

    const taskWithPrevious = { ...currentTask, execution: { ...currentTask.execution, reports: [regularRecord] } };
    const renderCreateEditor = () => editorHooks.render(() => FieldEditor({
      task: taskWithPrevious, record: null, action: 'create', basis: editorBasis, command: editorCmd,
      retained: null, onDraft() {}, onRefresh() {}, onClose() {},
    }), 'editor-create');
    let createEditorTree = renderCreateEditor();
    const initialCreateFields = FieldEditorFields(find(createEditorTree, FieldEditorFields.FieldEditorFields));
    assert.equal(find(initialCreateFields, 'choice', props => props.field.key === 'actual_machine_ref').selectedMeta, null);
    find(createEditorTree, 'button', props => props.children.includes('复制上一条')).onClick();
    createEditorTree = renderCreateEditor();
    const copiedFields = FieldEditorFields(find(createEditorTree, FieldEditorFields.FieldEditorFields));
    assert.deepEqual(plain(find(copiedFields, 'choice', props => props.field.key === 'actual_machine_ref').selectedMeta), selectedMachineMeta,
      'FieldEditor 新建复制上一条从 previousReport 生成设备 selectedMeta（含 business_code/label/status:null/fields:{}）');
    assert.deepEqual(plain(find(copiedFields, 'choice', props => props.field.key === 'actual_operator_ref').selectedMeta), selectedOperatorMeta,
      'FieldEditor 新建复制上一条从 previousReport 生成人员 selectedMeta（含 business_code/label/status:null/fields:{}）');
    editorHooks.unmount();
    fieldContext.React = fieldHooks.React;
  }
  // 作业时长与工时差额区分真 0 与极小非零量级，不把 1 秒时长或 0.0004 小时差额误显示为 0 小时。
  const tinySpanTree = renderFieldInputs({ draft: { ...initialized.draft, actual_start: '2026-09-09T08:00:00', actual_end: '2026-09-09T08:00:01', effective_processing_hours: '0' } });
  assert.equal(fieldOutput(tinySpanTree, '作业时长'), '不到 0.001 小时');
  assert.equal(fieldOutput(tinySpanTree, '工时差额'), '不到 0.001 小时');
  const tinyNegDiffTree = renderFieldInputs({ draft: { ...initialized.draft, actual_start: '2026-09-09T08:00:00', actual_end: '2026-09-09T09:00:00', effective_processing_hours: '1.0004' } });
  assert.equal(fieldOutput(tinyNegDiffTree, '作业时长'), '1 小时');
  assert.equal(fieldOutput(tinyNegDiffTree, '工时差额'), '-不到 0.001 小时');
  const exactZeroDiffTree = renderFieldInputs({ draft: { ...initialized.draft, actual_start: '2026-09-09T08:00:00', actual_end: '2026-09-09T09:00:00', effective_processing_hours: '1' } });
  assert.equal(fieldOutput(exactZeroDiffTree, '工时差额'), '0 小时');
  assert.equal(fieldInput(renderFieldInputs({ record: regularRecord, action: 'supplement', draft: contract.draft(regularRecord) }), '本次完成数量').disabled, true,
    'Supplement still protects an ordinary report whose known quantity is zero');
  // 已结案批次的原报工只开放有效工时和备注；数量、实际起止和设备人员保持原值。
  const closedOutTask = { ...currentTask, execution: { ...currentTask.execution, closed_out_maintenance: true } };
  const closedOutInputs = renderFieldInputs({ task: closedOutTask, record: regularRecord, action: 'correct', draft: contract.draft(regularRecord) });
  assert.deepEqual(['本次完成数量', '实际开工', '本次实际完工', '有效工时（小时）'].map(label => fieldInput(closedOutInputs, label).disabled), [true, true, true, false]);
  assert.equal(find(closedOutInputs, 'textarea', props => props['aria-label'] === '作业备注').disabled, false);
  assert.deepEqual(['actual_machine_ref', 'actual_operator_ref'].map(key => find(closedOutInputs, 'choice', props => props.field.key === key).disabled), [true, true]);
  // 外协工序不展示实际设备与人员下拉框，也不显示工时核对，固定给出不占用本厂设备人员、不填工时的说明，且入口网格按 2 栏排布不留空第三列。
  const externalInputs = renderFieldInputs({ task: externalTask, record: null, action: 'create' });
  assert.equal(find(externalInputs, 'div', props => props.className === 'field-entry-grid')['data-field-columns'], 2);
  assert(!find(externalInputs, 'choice'), 'External operation never renders machine/operator choice inputs');
  assert(!fieldInput(externalInputs, '有效工时（小时）'), 'External operation never renders the effective hours input');
  assert(!find(externalInputs, 'h4', props => props.children.join('') === '工时核对'), 'External operation hides the hours check section');
  assert.equal(find(externalInputs, 'p', props => props.role === 'note').children.join(''),
    '外协工序不占用本厂设备和人员、也不填有效工时，不用填实际设备、实际人员和有效工时；跟进人请填在经办人里。');
  // 补齐原因选填、更正原因必填；顶班记录在表单里说明沿用规则。
  const reasonField = tree => find(tree, 'field', props => props.path === 'reason');
  assert.equal(reasonField(renderFieldInputs({ record: regularRecord, action: 'supplement', draft: contract.draft(regularRecord) })).required, false);
  assert.equal(reasonField(renderFieldInputs({ record: regularRecord, action: 'correct', draft: contract.draft(regularRecord) })).required, true);
  const coverRecord = { ...regularRecord, temporary_cover: true };
  const coverNotes = renderFieldInputs({ record: coverRecord, action: 'correct', draft: contract.draft(coverRecord) });
  assert(find(coverNotes, 'p', props => props.role === 'note' && props.children.join('').startsWith('这条报工按临时顶班登记')),
    'A temporary-cover record explains when the cover carries over');
  fieldHooks.unmount();

  // 报工文件导入确收：FieldFiles 按回执调宿主 reload，丢掉旧读票重读一次现场记录；读回后交回导入提示、消费命令再关窗，关窗不再重读。
  const fieldWorkspaceHooks = hooks(), fieldWorkspaceReads = []; let fieldResets = 0, fieldListSnapshot = 'field-snapshot';
  const fileCommand = commandStub({ phase: 'idle', locked: false, isUnconfirmed: () => false, reset() { fieldResets++; this.phase = 'idle'; return true; } });
  const fieldWorkspaceStubs = { 'resource-contract.js': {}, 'FieldControls.jsx': { Button: 'button', ErrorBox: 'error', Feedback: 'feedback' },
    'WorkbenchGuards.js': { useDirtyGuard: () => ({}), confirmLeave: async () => true }, 'WorkbenchPageContext.jsx': { useSnapshot() {} }, 'WorkbenchCaption.jsx': { useCaption() {} },
    'WorkbenchTerms.js': { current_official: '当前正式计划', plan_version: String }, 'FieldContract.js': { quantityReasons: {} }, 'ResourceControls.jsx': { Pager: 'field-pager' },
    'FieldFilters.jsx': 'field-filters', 'FieldTable.jsx': 'field-table', 'FieldDetail.jsx': 'field-detail', 'FieldFiles.jsx': 'field-files',
    'resource-api.js': { create: () => ({}) } };
  const fieldWorkspaceContext = vm.createContext({ window: {}, __wbStubs: fieldWorkspaceStubs, React: fieldWorkspaceHooks.React, AbortController, DOMException });
  // FieldAPI binds its execution namespace at load; this workspace check replaces only its list answer.
  load(fieldWorkspaceContext, 'shared/session/command-session.js'); load(fieldWorkspaceContext, 'FieldAPI.js');
  stub(fieldWorkspaceContext, {
    'shared/session/command-session.js': { useCommand: () => fileCommand, useIntentKey: () => ({ unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, acquire: () => null, settle() {}, abandon() {}, clear() {} }) },
    'FieldAPI.js': {
      list: async input => {
        fieldWorkspaceReads.push({ ...input });
        const { page, size, task_ref, operation_ref, snapshot_ref, ...scope } = input;
        return { meta: { snapshot_ref: fieldListSnapshot }, data: { scope,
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
  assert.equal(find(fieldWorkspaceTree, 'field-table').opened, null, '翻页后没有展开的工序');
  await find(fieldWorkspaceTree, 'field-table').onOpen('field-task'); fieldWorkspaceTree = await settleFieldWorkspace();
  assert.equal(find(fieldWorkspaceTree, 'field-detail').snapshot, 'field-snapshot', '展开的详情跟屏上列表同一张读票');
  find(fieldWorkspaceTree, 'button', props => props.children.includes('报工文件')).onClick(); fieldWorkspaceTree = renderFieldWorkspace();
  assert(find(fieldWorkspaceTree, 'field-files'));
  // 文件导入确收：导入不带经办人，也不加人机授权（回执里加入的授权为空）。
  Object.assign(fileCommand, { phase: 'done', intent: { kind: 'execution', action: 'import_confirm', ref: 'preview', input: { preview_ref: 'preview' } },
    result: { result: 'committed', data: { summary: { total: 3, changed: 2, unchanged: 1 }, machine_permissions_added: [] } } }); fieldWorkspaceTree = renderFieldWorkspace();
  const readsBeforeFileClose = fieldWorkspaceReads.length, resetsBeforeFileClose = fieldResets, fileWindow = find(fieldWorkspaceTree, 'field-files');
  fieldListSnapshot = 'field-snapshot-imported';
  let fileReloaded = false; const fileReload = fileWindow.reload().then(() => { fileReloaded = true; });
  fieldWorkspaceTree = renderFieldWorkspace(); await turns();
  assert.equal(fileReloaded, false, 'reload 等现场记录真正读回才落定');
  fieldWorkspaceTree = await settleFieldWorkspace(); await fileReload;
  assert.equal(fieldWorkspaceReads.length, readsBeforeFileClose + 1, '导入确收后只重读一次现场记录');
  assert.equal(fieldWorkspaceReads.at(-1).snapshot_ref, undefined, '导入后的重读不带旧读票');
  assert.equal(fieldResets, resetsBeforeFileClose, 'reload 只重读，不消费命令');
  assert.equal(find(fieldWorkspaceTree, 'field-detail').snapshot, 'field-snapshot-imported', '展开的详情拿到导入后的新读票');
  assert(find(fieldWorkspaceTree, 'field-files'), '读回期间文件窗仍由 FieldFiles 自己关');
  fileWindow.onImported('已导入报工文件（写入 2 行）', []); assert.equal(fileCommand.reset(), true); fileWindow.onClose();
  fieldWorkspaceTree = await settleFieldWorkspace();
  assert.equal(fieldResets, resetsBeforeFileClose + 1); assert.equal(fieldWorkspaceReads.length, readsBeforeFileClose + 1, '关窗不再重读');
  assert.equal(find(fieldWorkspaceTree, 'p', props => props.className === 'field-note field-save-status').children.join(''), '已导入报工文件（写入 2 行），已刷新现场记录。',
    '关窗后现场记录上给出 FieldFiles 交回的导入提示');
  assert(!find(fieldWorkspaceTree, 'p', props => [].concat(props.children).join('').startsWith('这次保存同时永久加入了设备授权')), '没有加入授权时不出授权提示');
  assert(!find(fieldWorkspaceTree, 'field-files'), '关闭文件窗后不再显示报工文件');
  fieldListSnapshot = 'field-snapshot';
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
  // 宿主列表换了新票（如报工文件导入后的重读），同一道工序按新票重读、还没读回时详情接着显示上一次读回（shown，标 aria-busy），
  // 新建、补齐、更正、撤销报工和跳实际甘特一律禁用；读回当前结果（result）后才恢复可用。
  {
    const detailHooks = hooks(), detailEvents = [];
    const detailRecord = { report_ref: 'field-report', report_no: 'R-01', completed_quantity: 1, actual_start: '2026-09-10T08:00:00', actual_end: '2026-09-10T09:00:00',
      effective_processing_hours: 1, remark: null, write_context: {}, recorded_plan_relation: 'current' };
    const detailTask = { task_ref: 'field-task', operation_ref: 'field-operation', plan_ref: 'field-plan', batch_id: 'B1', operation_label: '加工', quantity: 1, batch_quantity: 1,
      execution: { execution_state: 'partial', closed_out_maintenance: false, write_context: {}, data_gaps: [], reports: [detailRecord], voided_reports: [] } };
    const settledDetail = task => { const answer = { data: { task } }; return { loading: false, error: null, result: answer, shown: answer }; };
    let detailRead = settledDetail(detailTask), detailQueryOptions = null;
    const fieldFilter = { plan_ref: 'field-plan', query: 'B1', state: 'partial', plan_finish_date_from: '2026-09-10', plan_finish_date_to: '2026-09-10', resource_type: 'machine', resource_ref: 'm2' };
    const fieldReturn = { plan_ref: 'field-plan', scope: fieldFilter, table: { page: 1, size: 20 }, task_ref: 'field-task', operation_ref: 'field-operation' };
    const detailContext = vm.createContext({ window: {}, React: detailHooks.React, __wbStubs: {
      'FieldContract.js': { pieceLabel: () => '共同工序', quantity: String, quantityReasons: {}, blocked: () => '', display: String, date: String, hours: String },
      'FieldAPI.js': {}, 'FieldControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues', State: 'state' }, 'WorkbenchControls.jsx': {},
      'GanttPresentation.js': {}, 'PlanGanttModel.js': {}, 'PointContract.js': {}, 'PointGanttModel.js': {}, 'GanttPresentationUI.jsx': {}, 'PointGantt.jsx': {},
      'WorkbenchReferences.jsx': { WorkbenchReference: 'reference' }, 'ResourceControls.jsx': { EmptyState: 'empty' }, 'FieldVoidEditor.jsx': 'void-editor', 'FieldEditor.jsx': 'editor',
      'shared/session/query.js': { useQuery: (_load, _dependencies, options) => { detailQueryOptions = options; return detailRead; } } } });
    const FieldDetail = load(detailContext, 'FieldDetail.jsx').FieldDetail;
    const detailProps = { taskRef: 'field-task', scope: fieldFilter, returnContext: fieldReturn, snapshot: 'field-snapshot', revision: 0,
      command: commandStub({ locked: false }), editor: null, taskOutOfScope: false, reportRetired: false,
      isCurrentOfficial: false, refreshing: false, progress: { locked: false },
      onTaskStatus() {}, onNavigate: (target, context) => detailEvents.push({ target, context }) };
    const renderDetail = () => detailHooks.render(() => FieldDetail(detailProps));
    const detailSection = tree => find(tree, 'section', props => props.className === 'field-detail');
    const detailActions = tree => ['新增本次报工', '现场实际甘特'].map(label => find(tree, 'button', props => props.children.includes(label)))
      .concat(['补齐 R-01', '更正 R-01', '撤销 R-01'].map(label => find(tree, 'button', props => props['aria-label'] === label))).map(button => button.disabled);
    let detailTree = renderDetail();
    assert.deepEqual({ ...detailQueryOptions }, { enabled: true, keep: 'field-task' }, '详情读取按这道工序保留展示值：换票重读期间接着显示上一次读回');
    assert.deepEqual([detailSection(detailTree)['aria-busy'], ...detailActions(detailTree)], [false, false, false, false, false, false], '读回当前结果时写动作和跳实际甘特可用');
    find(detailTree, 'button', props => props.children.includes('现场实际甘特')).onClick();
    const [{ target: detailTarget, context: detailTargetContext }] = detailEvents;
    assert.equal(detailTarget, 'fieldgantt');
    assert.deepEqual([detailTargetContext.plan_ref, detailTargetContext.task_ref, detailTargetContext.operation_ref], ['field-plan', 'field-task', 'field-operation']);
    assert.equal(JSON.stringify(detailTargetContext.scope), JSON.stringify({ plan_ref: 'field-plan', task_ref: 'field-task' }), 'The actual gantt binds the single source task scope');
    assert.equal(detailTargetContext.return_to.view, 'field');
    assert.strictEqual(detailTargetContext.return_to.context, fieldReturn, 'Returning restores the full field filter');
    detailProps.snapshot = 'field-snapshot-imported'; detailRead = { loading: true, error: null, result: null, shown: detailRead.shown }; detailTree = renderDetail();
    assert.deepEqual([detailSection(detailTree)['aria-busy'], detailSection(detailTree)['aria-label']], [true, '逐次报工 B1'], '按新票重读期间同一道工序的内容仍在，标 aria-busy');
    assert(find(detailTree, 'button', props => props['aria-label'] === '录入信息 R-01'), '重读期间逐次报工记录仍显示');
    assert.deepEqual(detailActions(detailTree), [true, true, true, true, true], '重读期间新建、补齐、更正、撤销报工和跳实际甘特全部禁用');
    detailRead = settledDetail({ ...detailTask }); detailTree = renderDetail();
    assert.deepEqual([detailSection(detailTree)['aria-busy'], ...detailActions(detailTree)], [false, false, false, false, false, false], '读回当前结果后恢复可用');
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
      'ResourceControls.jsx': {
        Pager: 'pager', Button: 'button', Modal: 'modal',
        Issues: ({ issues = [] }) => issues.length ? r4Hooks.React.createElement('div', { className: 'wb-issues', role: 'status' }, issues.map((item, idx) => r4Hooks.React.createElement('div', { key: idx }, typeof item === 'string' ? item : item.message))) : null,
      },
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
      'TrialGantt.jsx': { resourceNames: () => ref => ref || '无', drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) },
    };
    const fieldQueryStub = { useQuery: () => ({ loading: false, error: null, reload() {}, result: null, shown: null }) };
    // 现场详情展示读 shown、动作认 result：读回落定时两者是同一份结果。
    const settledFieldRead = task => { const result = { data: { task } }; return () => ({ loading: false, error: null, reload() {}, result, shown: result }); };
    let r4ResultTab = 'delivery';
    const r4Ctx = vm.createContext({ window: {}, __wbStubs: {
        ...r4Stubs,
        'shared/session/query.js': fieldQueryStub,
        'TrialAdoptionHistoryState.js': { restore: () => ({ tab: null }), readWriteError: () => null, remember() {}, subscribe: () => () => {} },
        'TrialViewState.js': { useView: () => ({ value: { result_tab: r4ResultTab }, change() { return true; }, reset() {} }), Notice: () => null },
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
    for (const name of ['shared/contract/kit.js', 'shared/csv.js', 'WorkbenchTerms.js', 'WorkbenchFormat.js', 'WorkbenchPlanImpact.jsx', 'PointContract.js', 'RunGenerationContract.js', 'RunCandidateModel.js', 'RunReasons.jsx', 'RunCandidateControls.jsx', 'RunCandidateAnalysis.jsx', 'DashboardCandidatePanels.jsx', 'RunDecisionDetails.jsx', 'TrialEditSession.js', 'TrialDetails.jsx', 'TrialResults.jsx', 'TrialExport.js', 'FieldContract.js', 'FieldDetail.jsx']) {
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
      // 全方案交付差值照后端 metric_delta：B1 从计划变成结案实绩，交付依据不同，两条差值都写不出数并带原因。
      delivery_metric_deltas: Object.fromEntries(['overdue_count', 'total_tardiness_hours'].map(key => [key, { value: null, state: 'different_coverage', direction: 'neutral',
        reference_value: 0, selected_value: 1, reference_state: 'complete', selected_state: 'complete', reason: { code: 'delivery_basis_changed', message: '交付依据或实绩时间不同' } }])),
      batches: [
        { batch_ref: closedBatchDelivery.batch_ref, batch_id: 'B1', part_label: '件一', before: plannedBatchDelivery, after: closedBatchDelivery, delay_delta_hours: null, delivery_comparable: false },
        { batch_ref: completedActualDelivery.batch_ref, batch_id: 'B3', part_label: '件三', before: completedActualDelivery, after: completedActualDelivery, delay_delta_hours: 0, delivery_comparable: true },
        { batch_ref: plannedBatchDelivery.batch_ref, batch_id: 'B2', part_label: '件二', before: plannedBatchDelivery, after: plannedBatchDelivery, delay_delta_hours: 0, delivery_comparable: true },
      ],
    };
    const analysisOverviewText = r4Hooks.render(() => textOf(CandAnalysis.Overview({ data: analysisData })), 'r4-analysis-overview');
    assert(analysisOverviewText.includes('超期批次（含实绩）') && analysisOverviewText.includes('含已结案实绩 1 批') && analysisOverviewText.includes('含已完工实绩 1 批'), analysisOverviewText);
    assert(analysisOverviewText.includes('超期批次（含实绩）变化：比较范围不同 · 交付依据或实绩时间不同') && !analysisOverviewText.includes('交付待确认'), analysisOverviewText);
    // 两侧交付指标都齐全、只是结案退出或覆盖批次不同：后端给无原因的比较范围不同，写“比较范围不同”，不写“交付待确认”。
    const coverageDeltas = Object.fromEntries(['overdue_count', 'total_tardiness_hours'].map(key => [key, { value: null, state: 'different_coverage', direction: 'neutral',
      reference_value: 0, selected_value: 1, reference_state: 'complete', selected_state: 'complete' }]));
    const coverageOverviewText = r4Hooks.render(() => textOf(CandAnalysis.Overview({ data: { ...analysisData, delivery_metric_deltas: coverageDeltas } })), 'r4-analysis-overview-coverage');
    assert(coverageOverviewText.includes('超期批次（含实绩）变化：比较范围不同') && coverageOverviewText.includes('总拖期') && !coverageOverviewText.includes('交付待确认'), coverageOverviewText);
    const analysisBatchesText = r4Hooks.render(() => textOf(CandAnalysis.Batches({ data: analysisData, onBatch() {}, onLast() {} })), 'r4-analysis-batches');
    assert(analysisBatchesText.includes('原正式计划完工时间') && analysisBatchesText.includes('候选完工时间') && !analysisBatchesText.includes('原正式计划预计完工') && !analysisBatchesText.includes('候选预计完工'), analysisBatchesText);
    assert(analysisBatchesText.includes('报工确认完工') && analysisBatchesText.includes('已结案退出') && analysisBatchesText.includes('已完工固定'), analysisBatchesText);
    // 逐批拖期变化：交付依据不同的 B1 写这一句，不写“交付待确认”。
    assert(analysisBatchesText.includes('交付依据或实绩时间不同') && !analysisBatchesText.includes('交付待确认'), analysisBatchesText);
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
    // 排产时没有正式计划：明确交期批次的超期变化写“比较基准缺失”，不写“未知”。
    const noBaselineRow = find(DashPanels.Batches({ data: { ...dashData, baseline: { available: false, baseline_ref: null } }, selected: null, onSelect() {} }), 'tr', props => props['data-comparison-batch'] === closedBatchDelivery.batch_ref);
    assert.equal(textOf(noBaselineRow.children.at(-1)), '比较基准缺失', textOf(noBaselineRow.children));
    const dashSummaryText = textOf(DashPanels.Summary({ data: dashData, onClose() {} }));
    assert(dashSummaryText.includes('超期批次（含实绩）'), dashSummaryText);
    const decRiskText = textOf(DecDetails.CurrentRisk({ row: { after: closedBatchDelivery } }));
    assert(decRiskText.includes('实际超期') && decRiskText.includes('已结案退出 · 2 道工序') && !decRiskText.includes('0 / 2 道已安排'));
    const decCompletedRiskText = textOf(DecDetails.CurrentRisk({ row: { after: completedActualDelivery } }));
    assert(decCompletedRiskText.includes('实际按期') && decCompletedRiskText.includes('已完工固定 · 1 道工序'), decCompletedRiskText);
    const decSummaryData = {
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
    };
    const decSummaryText = textOf(DecDetails.Summary({ data: decSummaryData }));
    assert(decSummaryText.includes('工序已排齐 1 / 1 批') && decSummaryText.includes('已结案退出 1 批') && decSummaryText.includes('超期批次（含实绩）'), decSummaryText);
    // 共同排齐集为空（对照没排齐、当前排齐了同一批）：共同交付只写后端原因，不出空集数值行，也不说成未指定交期；当前方案照常显示排齐与按期。
    const emptyCommonSide = { state: 'unavailable', batch_count: 0, overdue_count: null, total_tardiness_hours: null, closed_out_batch_count: 0, completed_actual_batch_count: 0, due_eligible_count: 0, known_due_count: 0, unknown_due_count: 0, excluded_due_count: 0, invalid_due_count: 0 };
    const emptyCommonText = textOf(DecDetails.Summary({ data: { ...decSummaryData, summary: {
      before: { ...decSummaryData.summary.before, state: 'unavailable', batch_count: 1, closed_out_batch_count: 0, complete_batch_count: 0, overdue_count: null, total_tardiness_hours: null, due_eligible_count: 1, known_due_count: 0, unknown_due_count: 1 },
      after: { ...decSummaryData.summary.after, batch_count: 1, closed_out_batch_count: 0, overdue_count: 0, total_tardiness_hours: 0, due_eligible_count: 1, known_due_count: 1 },
      common_completed_batch_count: 0,
      common_delivery: { scope: 'common_completed_batches', state: 'unavailable', batch_count: 0, before: emptyCommonSide, after: emptyCommonSide, delay_delta_hours: null, overdue_delta_count: null,
        reason: { code: 'common_completed_set_empty', message: '没有两份安排都已排齐工序的批次。' } },
    } } }));
    assert(emptyCommonText.includes('双方都已排齐 · 0 批没有两份安排都已排齐工序的批次。') && !emptyCommonText.includes('总拖期：') && !emptyCommonText.includes('本范围未指定交期'), emptyCommonText);
    assert(emptyCommonText.includes('工序已排齐 1 / 1 批') && emptyCommonText.includes('预计超期批次 0 · 总拖期 0 小时'), emptyCommonText);
    // 共同排齐批次都未填写交期（另一批已结案、带交期）：共同交付两侧值只写“本范围未指定交期”不带单位，两条差值写“本范围不适用”，
    // 后端原因照常显示；两侧方案总拖期只带一个“小时”。
    const unspecifiedSide = side => ({ ...side, due_eligible_count: 1, known_due_count: 1, excluded_due_count: 1 });
    const unspecifiedCommonSide = { ...emptyCommonSide, state: 'not_applicable', batch_count: 1, excluded_due_count: 1 };
    const unspecifiedCommonText = textOf(DecDetails.Summary({ data: { ...decSummaryData, summary: {
      before: unspecifiedSide(decSummaryData.summary.before), after: unspecifiedSide(decSummaryData.summary.after), common_completed_batch_count: 1,
      common_delivery: { scope: 'common_completed_batches', state: 'not_applicable', batch_count: 1, before: unspecifiedCommonSide, after: unspecifiedCommonSide, delay_delta_hours: null, overdue_delta_count: null,
        reason: { code: 'common_due_unspecified', message: '两份安排都已排齐工序的批次均未填写交期。' } },
    } } }));
    assert(unspecifiedCommonText.includes('总拖期：本范围未指定交期 → 本范围未指定交期 · 本范围不适用'), unspecifiedCommonText);
    assert.equal(unspecifiedCommonText.split('本范围未指定交期 → 本范围未指定交期 · 本范围不适用').length - 1, 2, unspecifiedCommonText);
    assert(unspecifiedCommonText.includes('两份安排都已排齐工序的批次均未填写交期。'), unspecifiedCommonText);
    assert(!['本范围未指定交期 小时', '本范围未指定交期 批', '差值待确认'].some(value => unspecifiedCommonText.includes(value)), unspecifiedCommonText);
    assert(unspecifiedCommonText.includes('总拖期 10 小时交期计算范围') && !unspecifiedCommonText.includes('小时 小时'), unspecifiedCommonText);
    const decListTree = DecDetails.BatchList({ data: { baseline: { state: 'available' }, items: [
      { ...closedBatchDelivery, before: plannedBatchDelivery, after: closedBatchDelivery, operation_change_count: 2, operation_unknown_count: 0, finish_delta_hours: null, delivery_comparable: false, color_tier: 'neutral', shift_hours: null, slack_hours: -10, machine_change_count: 0, is_pinned: false, still_overdue: false, due_date_changed: false, attribution_kind: 'plan_difference', reason_code: null, membership_state: 'both' },
      { ...completedActualDelivery, before: completedActualDelivery, after: completedActualDelivery, operation_change_count: 0, operation_unknown_count: 0, finish_delta_hours: 0, delivery_comparable: true, color_tier: 'green', shift_hours: 0, slack_hours: 14, machine_change_count: 0, is_pinned: false, still_overdue: false, due_date_changed: false, attribution_kind: 'plan_difference', reason_code: null, membership_state: 'both' },
    ] }, difference: true, selectedRef: null, onSelect() {}, onPinBatch() {}, onPinAndReplan() {}, pinBusy: false, stale: false, liveBatchState: { entries: new Map(), errors: new Map() } });
    const decListText = textOf(decListTree);
    assert(decListText.includes('完工时间 / 待料') && !decListText.includes('预计完工 / 待料'), decListText);
    assert(decListText.includes('报工确认完工') && decListText.includes('已完工固定'), decListText);
    // 批次末端：计划换成结案实绩的 B1 写交付依据不同，不写“差值待确认”；两侧同为已完工实绩的 B3 照常持平。
    assert(decListText.includes('批次末端 交付依据或实绩时间不同') && decListText.includes('批次末端 持平') && !decListText.includes('批次末端 差值待确认'), decListText);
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
    const trialEffort = (source, role, remaining) => {
      const external = source === 'external', completed = role === 'completed';
      const remain = remaining === undefined ? (completed ? 0 : 3) : remaining;
      const side = {
        source, quantity_basis: 'unknown', target_quantity: null, execution_quantity_basis: 'batch', execution_target_quantity: 3, remaining_quantity: remain,
        setup_standard_hours: null, processing_standard_hours: null, required_standard_hours: null,
        setup_state: external ? 'external' : completed ? 'already_completed' : 'unknown', requirement_role: role,
        external_cycle_days: null, external_group_id: null, external_merge_mode: null, effort_basis: null,
        state: external ? 'not_applicable' : 'unavailable', allocation_state: external ? 'external' : role,
        data_gaps: external ? [] : [{ field: 'runtime_requirement', code: 'runtime_requirement_missing', message: '这条记录未分别保存准备和加工所需的标准工时。' }],
        evidence_source: { kind: 'trial', draft_ref: 'e'.repeat(48) },
        standard: external
          ? { basis: 'archived_operation_standard', setup_standard_hours: null, unit_standard_hours: null, target_quantity: 3, remaining_quantity: remain, standard_total_hours: null, state: 'not_applicable', reason: { code: 'external_cycle', message: '外协按周期安排。' } }
          : { basis: 'archived_operation_standard', setup_standard_hours: 0, unit_standard_hours: 1, target_quantity: 3, remaining_quantity: remain, standard_total_hours: 3, state: 'complete', reason: null },
      };
      return { before: side, after: side, counted_in_after: true, frozen_reason: null };
    };
    const anchorTask = {
      task_ref: 'a'.repeat(48), row_ref: 'b'.repeat(48), operation_ref: 'c'.repeat(48), batch_ref: 'd'.repeat(48),
      source_task_ref: null, source_row_ref: null, batch_id: 'B1', process_label: '车削', part_no: 'P1', part_name: '件一',
      piece_id: null, quantity: 3, batch_quantity: 3, priority: 'normal', due_date: '2026-09-09', due_state: 'specified', due_issue: null,
      source: 'internal', machine_ref: 'm'.repeat(48), operator_ref: 'o'.repeat(48),
      start: '2026-09-09T08:00:00', end: '2026-09-09T10:00:00',
      original: { machine_ref: 'm'.repeat(48), operator_ref: 'o'.repeat(48), start: '2026-09-10T08:00:00', end: '2026-09-10T10:00:00' },
      changed: false, change_kind: 'unchanged', machine_change_pending: false,
      hours: { setup_hours: 0, unit_hours: 1, total_hours: 3, basis: 'effective_processing_hours' },
      predecessor_refs: [], predecessor_operation_refs: [], issues: [], data_gaps: [],
      edit_context: { can_change: false, blocked_reasons: [] },
      execution_anchor: { basis: 'completed_actuals', message: '已整批结案，按实际开完工时间和资源固定，正式采用时退出新计划。' },
      execution_at_creation: { target_quantity: 3, known_completed_quantity: 3, remaining_quantity: 0, execution_state: 'complete', data_quality: 'complete', target_basis: 'batch' },
      execution: { target_quantity: 3, known_completed_quantity: 3, remaining_quantity: 0, execution_state: 'complete', data_quality: 'complete', target_basis: 'batch' },
      operation_effort: trialEffort('internal', 'completed'),
    };
    const r4BaseIdentity = { kind: 'official', plan_ref: '1'.repeat(48), version: 1, display_name: '正式采用方案' };
    const TrialEditSession = mod(r4Ctx, 'TrialEditSession.js');
    const renderTrialDetail = (props, identity) => r4Hooks.render(() => {
      const writeState = TrialEditSession.useDraftWriteState({ basis: { usable: () => true }, data: props.data, commands: props.commands });
      const editSession = TrialEditSession.useTrialEditSession({ data: props.data, commands: props.commands, guardOwner: identity, writeState });
      return TrialDetail({ ...props, editSession });
    }, identity);
    const detailTree = renderTrialDetail({
      data: { status: 'editing', draft_ref: 'e'.repeat(48), base: { candidate_ref: null }, base_identity: r4BaseIdentity, write_context: { capabilities: {} }, tasks: [anchorTask], resources: { machines: [], operators: [], authorizations: [] } },
      selected: anchorTask.task_ref, commands: {}, onSelect() {}, onRecheck() {}, inspectFocus: { current: null }, onCollapse() {},
    }, 'r4-trial-detail');
    const primaryFacts = textOf(find(detailTree, 'dl', props => props.className === 'tt-facts').children);
    assert(primaryFacts.includes('实际开工T:2026-09-09T08:00:00'));
    assert(primaryFacts.includes('实际完工T:2026-09-09T10:00:00'));
    assert(!primaryFacts.includes('预计开工T:2026-09-09T08:00:00'));
    const origFactsText = textOf(find(detailTree, 'details', props => props.className === 'wb-gantt-detail-section' && textOf(props.children).includes('原安排与保存时的工时')).children);
    const findFn = (node, name) => !node || typeof node !== 'object' ? null : Array.isArray(node) ? node.map(c => findFn(c, name)).find(Boolean) : typeof node.type === 'function' && node.type.name === name ? node : findFn(node.props && node.props.children, name);
    const refsElOf = tree => findFn(tree, 'References');
    const noticeOf = tree => { const notice = find(tree, 'p', props => props.className === 'tt-notice'); return notice && textOf(notice.children); };
    assert.equal(noticeOf(detailTree), anchorTask.execution_anchor.message);
    const refsText = textOf(refsElOf(detailTree));
    assert(refsText.includes('当前实际开工') && refsText.includes('当前实际完工') && refsText.includes('原安排开工') && refsText.includes('原安排完工') && !refsText.includes('原预计开工'), refsText);
    assert(origFactsText.includes('原安排开工') && origFactsText.includes('原安排完工') && !origFactsText.includes('原预计开工'), origFactsText);
    // R9 MINOR 6 & R7-A8：试调四态时间文案——已完工实绩、同组外协借锚、在制续占（wip_continuation）与无锚计划各自准确表述。
    const mergedExternalTask = {
      ...anchorTask, task_ref: 'e'.repeat(48), source: 'external',
      machine_ref: null, operator_ref: null,
      original: { ...anchorTask.original, machine_ref: null, operator_ref: null },
      hours: { setup_hours: null, unit_hours: null, total_hours: null, basis: 'calendar_days', days: 2 },
      operation_effort: trialEffort('external', 'retained'),
      execution_anchor: { basis: 'merged_external_actuals', message: '同合并外协组已证实实际周期，按同组实绩固定。' },
    };
    const mergedTree = renderTrialDetail({
      data: { status: 'editing', draft_ref: 'e'.repeat(48), base: { candidate_ref: null }, base_identity: r4BaseIdentity, write_context: { capabilities: {} }, tasks: [mergedExternalTask], resources: { machines: [], operators: [], authorizations: [] } },
      selected: mergedExternalTask.task_ref, commands: {}, onSelect() {}, onRecheck() {}, inspectFocus: { current: null }, onCollapse() {},
    }, 'r4-trial-detail-merged');
    const mergedPrimaryText = textOf(find(mergedTree, 'dl', props => props.className === 'tt-facts').children);
    const mergedRefsText = textOf(refsElOf(mergedTree));
    assert(mergedPrimaryText.includes('同组实绩固定开工') && mergedPrimaryText.includes('同组实绩固定完工') && !mergedPrimaryText.includes('实际开工') && !mergedPrimaryText.includes('预计开工'), mergedPrimaryText);
    assert(mergedRefsText.includes('同组实绩固定开工') && mergedRefsText.includes('同组实绩固定完工') && mergedRefsText.includes('原安排开工'), mergedRefsText);
    assert.equal(noticeOf(mergedTree), mergedExternalTask.execution_anchor.message);
    const wipExec = { target_quantity: 3, known_completed_quantity: 1, remaining_quantity: 2, execution_state: 'in_progress', data_quality: 'complete', target_basis: 'batch' };
    const wipContinuationTask = {
      ...anchorTask, task_ref: '8'.repeat(48),
      hours: { setup_hours: 0, unit_hours: 1, total_hours: 2, basis: 'effective_processing_hours' },
      execution_at_creation: wipExec, execution: wipExec,
      operation_effort: trialEffort('internal', 'execution', 2),
      execution_anchor: { basis: 'wip_continuation', message: '已在制开工，按报工继续占用当前设备人员至预计完工。' },
    };
    const wipTree = renderTrialDetail({
      data: { status: 'editing', draft_ref: 'e'.repeat(48), base: { candidate_ref: null }, base_identity: r4BaseIdentity, write_context: { capabilities: {} }, tasks: [wipContinuationTask], resources: { machines: [], operators: [], authorizations: [] } },
      selected: wipContinuationTask.task_ref, commands: {}, onSelect() {}, onRecheck() {}, inspectFocus: { current: null }, onCollapse() {},
    }, 'r7-a8-trial-detail-wip');
    const wipPrimaryText = textOf(find(wipTree, 'dl', props => props.className === 'tt-facts').children);
    const wipRefsText = textOf(refsElOf(wipTree));
    assert(wipPrimaryText.includes('续占开始T:2026-09-09T08:00:00') && wipPrimaryText.includes('预计完工T:2026-09-09T10:00:00') && !wipPrimaryText.includes('预计开工') && !wipPrimaryText.includes('实际开工'), wipPrimaryText);
    assert(wipRefsText.includes('当前续占开始') && wipRefsText.includes('当前预计完工') && !wipRefsText.includes('当前预计开工') && !wipRefsText.includes('当前实际开工'), wipRefsText);
    assert.equal(noticeOf(wipTree), wipContinuationTask.execution_anchor.message);
    // B4：核对已报执行锚失效（scenario_execution_anchor_outdated）的工序：execution_anchor 照旧下发，但时间只是原安排，
    // 不显示锚提示条，主表与编号依据都回到预计时间，不说成实际或同组实绩固定（试调甘特与结果表同口径，见各自 B4 段）。
    const outdatedIssue = { code: 'scenario_execution_anchor_outdated', message: '这份试调保留的时间或资源与实际报工不同，请从当前正式计划重新发起试调。', severity: 'blocker' };
    for (const [anchoredTask, identity] of [[anchorTask, 'r4-trial-detail-outdated'], [mergedExternalTask, 'r4-trial-detail-merged-outdated'], [wipContinuationTask, 'r7-a8-trial-detail-wip-outdated']]) {
      const outdatedTask = { ...anchoredTask, issues: [{ ...outdatedIssue, task_ref: anchoredTask.task_ref }] };
      const outdatedTree = renderTrialDetail({
        data: { status: 'editing', draft_ref: 'e'.repeat(48), base: { candidate_ref: null }, base_identity: r4BaseIdentity, write_context: { capabilities: {} }, tasks: [outdatedTask], resources: { machines: [], operators: [], authorizations: [] } },
        selected: outdatedTask.task_ref, commands: {}, onSelect() {}, onRecheck() {}, inspectFocus: { current: null }, onCollapse() {},
      }, identity);
      assert.equal(noticeOf(outdatedTree), null, identity);
      const outdatedPrimaryText = textOf(find(outdatedTree, 'dl', props => props.className === 'tt-facts').children);
      assert(outdatedPrimaryText.includes('预计开工T:2026-09-09T08:00:00') && outdatedPrimaryText.includes('预计完工T:2026-09-09T10:00:00')
        && !outdatedPrimaryText.includes('实际开工') && !outdatedPrimaryText.includes('实际完工') && !outdatedPrimaryText.includes('同组实绩固定') && !outdatedPrimaryText.includes('续占开始'), outdatedPrimaryText);
      const outdatedRefsText = textOf(refsElOf(outdatedTree));
      assert(outdatedRefsText.includes('当前预计开工') && outdatedRefsText.includes('当前预计完工') && !outdatedRefsText.includes('当前实际')
        && !outdatedRefsText.includes('同组实绩固定') && !outdatedRefsText.includes('当前续占开始'), outdatedRefsText);
    }
    // 真零定额工序的建稿零跨度完工锚失效（补正成正时长或报工撤销）：当前任务不带点事件三键，详情不说本工序 0 小时、不占设备人员，
    // 不出锚提示，开完工回到预计时间。仍成立的零时长完工锚带着三键，详情照旧写明 0 小时占用与实际开完工。
    const zeroPointKeys = { event_kind: 'point', duration_seconds: 0, occupies_resources: false };
    const revokedPointTask = {
      ...anchorTask, task_ref: '7'.repeat(48), start: '2026-09-09T10:00:00', end: '2026-09-09T10:00:00',
      original: { ...anchorTask.original, start: '2026-09-09T10:00:00', end: '2026-09-09T10:00:00', ...zeroPointKeys },
      hours: { setup_hours: 0, unit_hours: 0, total_hours: 0, basis: 'effective_processing_hours' },
      issues: [{ ...outdatedIssue, task_ref: '7'.repeat(48) }],
    };
    const pointDetail = (task, identity) => {
      const tree = renderTrialDetail({
        data: { status: 'editing', draft_ref: 'e'.repeat(48), base: { candidate_ref: null }, base_identity: r4BaseIdentity, write_context: { capabilities: {} }, tasks: [task], resources: { machines: [], operators: [], authorizations: [] } },
        selected: task.task_ref, commands: {}, onSelect() {}, onRecheck() {}, inspectFocus: { current: null }, onCollapse() {},
      }, identity);
      return { notice: noticeOf(tree), facts: textOf(find(tree, 'dl', props => props.className === 'tt-facts').children) };
    };
    const revokedPointDetail = pointDetail(revokedPointTask, 'r4-trial-detail-zero-standard-outdated');
    assert.equal(revokedPointDetail.notice, null);
    assert(!revokedPointDetail.facts.includes('本工序占用') && !revokedPointDetail.facts.includes('不占设备人员') && !revokedPointDetail.facts.includes('零工时工序'), revokedPointDetail.facts);
    assert(revokedPointDetail.facts.includes('预计开工T:2026-09-09T10:00:00') && revokedPointDetail.facts.includes('预计完工T:2026-09-09T10:00:00'), revokedPointDetail.facts);
    const validPointDetail = pointDetail({ ...revokedPointTask, ...zeroPointKeys, issues: [] }, 'r4-trial-detail-zero-standard-valid');
    assert(validPointDetail.facts.includes('本工序占用0 小时 · 不占设备人员') && validPointDetail.facts.includes('实际完工T:2026-09-09T10:00:00'), validPointDetail.facts);
    const plannedTask = { ...anchorTask, task_ref: '9'.repeat(48), execution_anchor: null, operation_effort: trialEffort('internal', 'retained') };
    const plannedTree = renderTrialDetail({
      data: { status: 'editing', draft_ref: 'e'.repeat(48), base: { candidate_ref: null }, base_identity: r4BaseIdentity, write_context: { capabilities: {} }, tasks: [plannedTask], resources: { machines: [], operators: [], authorizations: [] } },
      selected: plannedTask.task_ref, commands: {}, onSelect() {}, onRecheck() {}, inspectFocus: { current: null }, onCollapse() {},
    }, 'r4-trial-detail-planned');
    const plannedRefsText = textOf(refsElOf(plannedTree));
    assert(plannedRefsText.includes('当前预计开工') && plannedRefsText.includes('当前预计完工') && plannedRefsText.includes('原安排开工'), plannedRefsText);
    const execSectionOf = tree => find(tree, 'details', props => props.className === 'wb-gantt-detail-section' && textOf(props.children).includes('执行依据'));
    const officialDraftExecText = textOf(execSectionOf(detailTree).children);
    assert(officialDraftExecText.includes('建草稿时的报工记录') && officialDraftExecText.includes('本次读取的报工记录'), officialDraftExecText);
    const candidateSavedTree = renderTrialDetail({
      data: { status: 'saved', draft_ref: 'e'.repeat(48), scenario_ref: 's'.repeat(48), base: { candidate_ref: 'f'.repeat(48) }, base_identity: { kind: 'candidate', candidate_ref: 'f'.repeat(48), display_name: '候选1' }, write_context: { capabilities: {} }, tasks: [anchorTask], resources: { machines: [], operators: [], authorizations: [] } },
      selected: anchorTask.task_ref, commands: {}, onSelect() {}, onRecheck() {}, inspectFocus: { current: null }, onCollapse() {},
    }, 'r4-trial-detail-cand');
    const candidateSavedExecText = textOf(execSectionOf(candidateSavedTree).children);
    assert(candidateSavedExecText.includes('候选生成时的报工记录') && candidateSavedExecText.includes('保存方案时的报工记录'), candidateSavedExecText);
    const trialClosedImpact = {
      batch_ref: '1'.repeat(48), batch_id: 'B1', plan_code: 'P1', part_no: 'P1', part_name: '件一', part_label: 'P1 · 件一', quantity: 3, priority: 'normal',
      due_date: '2026-09-08', due_state: 'specified', due_issue: null,
      is_pinned: false, color_tier: 'neutral', old_finish_at: '2026-09-09T10:00:00', new_finish_at: '2026-09-09T10:00:00',
      shift_hours: 0, slack_hours: -10, delay_delta_hours: 0, machine_change_count: 0, op_total: 1, op_changed: 0, op_changes_state: 'complete',
      change_kinds: [], attention_kinds: [], comparable: true, still_overdue: true, due_date_changed: false, attribution_kind: 'plan_difference', reason_code: null, membership_state: 'both',
      before: closedBatchDelivery, after: closedBatchDelivery,
    };
    const trialCompletedImpact = {
      ...trialClosedImpact, batch_ref: '3'.repeat(48), batch_id: 'B3', part_name: '件三', part_label: 'P1 · 件三',
      due_date: '2026-09-12', color_tier: 'green', old_finish_at: '2026-09-11T16:00:00', new_finish_at: '2026-09-11T16:00:00',
      slack_hours: 14, still_overdue: false, before: completedActualDelivery, after: completedActualDelivery,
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
      deltas: Object.fromEntries(Object.keys(trialMetrics).map(key => [key, { value: 0, state: 'comparable', direction: 'equal', reference_value: 0, selected_value: 0,
        reference_state: trialMetrics[key].state, selected_state: trialMetrics[key].state }])),
      role_totals: { before: completedRoles, after: completedRoles }, coverage: { before: completedCoverage, after: completedCoverage },
      closed_out_operations: [] };
    const trialChangeSide = { changed_machine_count: 0, conflict: false, conflict_count: 0, count: 0, covered_operation_refs: [anchorTask.operation_ref], events: [], issues: [],
      known_changed_machine_count: 0, known_count: 0, metric_version: 'type_changeover_v2', source: 'saved_arrangement_sequence', state: 'complete', unknown_count: 0 };
    const trialChangeovers = { metric_version: 'type_changeover_v2', scope: 'complete_trial', before: trialChangeSide, after: trialChangeSide };
    const trialData = {
      name: '试调结案', status: 'editing', draft_ref: 'e'.repeat(48), scenario_ref: null, updated_at: '2026-09-10T08:00:00',
      base: { candidate_ref: 'f'.repeat(48) }, base_identity: { candidate_ref: 'f'.repeat(48), kind: 'candidate', display_name: '候选1', completeness: 'complete' },
      validation: { constraints_status: 'valid', issues: [] }, task_count: 1, tasks: [anchorTask], unplanned_operations: [],
      change_history: [], resources: { machines: [], operators: [], authorizations: [] },
      capacity: { start: '2026-09-09T08:00:00', end: '2026-09-10T10:00:00', resources: [] },
      impacts: [trialClosedImpact, trialCompletedImpact],
      impact_summary: { red: 0, orange: 0, yellow: 0, green: 1, neutral: 1 },
      comparison: {
        changeovers: 0, changeover_reason: null, changed_operations: 0, moved_operations: 0,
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
        impacts: [trialCompletedImpact],
        impact_summary: { red: 0, orange: 0, yellow: 0, green: 1, neutral: 0 },
        comparison: {
          ...trialData.comparison,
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
    assert(trialResultsText.includes('无变化或提前') && trialResultsText.includes('不可比或待排齐'), trialResultsText);
    // B4：全部工序表头与试调详情共用 TrialContract.hasValidExecutionAnchor——仍有效的实绩锚（含同组外协借锚）按开完工时间表述；
    // 锚已失效的只是原试调安排，表头回到预计开工 / 预计完工。
    r4ResultTab = 'tasks';
    const taskHeaderText = (tasks, identity) => textOf(r4Hooks.render(() => TrialRes.Results({ data: { ...trialData, tasks, task_count: tasks.length }, onSelect() {} }), identity));
    for (const [tasks, identity] of [[[anchorTask], 'r4-trial-tasks-anchored'], [[mergedExternalTask], 'r4-trial-tasks-merged'], [[wipContinuationTask], 'r7-a8-trial-tasks-wip']]) {
      const text = taskHeaderText(tasks, identity);
      assert(text.includes('开工时间') && text.includes('完工时间') && !text.includes('预计开工') && !text.includes('预计完工'), identity + ': ' + text);
    }
    const outdatedTasks = [anchorTask, mergedExternalTask].map(task => ({ ...task, issues: [{ ...outdatedIssue, task_ref: task.task_ref }] }));
    const outdatedTasksText = taskHeaderText(outdatedTasks, 'r4-trial-tasks-outdated');
    assert(outdatedTasksText.includes('预计开工') && outdatedTasksText.includes('预计完工') && !outdatedTasksText.includes('开工时间') && !outdatedTasksText.includes('完工时间'), outdatedTasksText);
    const revokedPointTasksText = taskHeaderText([revokedPointTask], 'r4-trial-tasks-zero-standard-outdated');
    assert(revokedPointTasksText.includes('预计开工') && revokedPointTasksText.includes('预计完工') && !revokedPointTasksText.includes('开工时间'), revokedPointTasksText);
    const trialCsv = TrialExp.csv({
      ...trialData,
      impacts: [
        trialClosedImpact,
        trialCompletedImpact,
        {
          ...trialClosedImpact, batch_ref: '2'.repeat(48), batch_id: '2609', part_name: '=件二', part_label: 'P2 · =件二',
          color_tier: 'green', op_changed: 1, machine_change_count: 0,
          old_finish_at: '2026-09-10T10:00:00.250000', new_finish_at: '2026-09-10T10:00:00.250000', shift_hours: 0,
          before: plannedBatchDelivery, after: plannedBatchDelivery,
        },
      ],
    }).text;
    assert(trialCsv.includes('对比基准预计完工 / 报工确认完工') && trialCsv.includes('试调预计完工 / 报工确认完工'));
    // 文本就是文本：纯数字批号与公式前缀的文本加一撇，数量、工时按数写；时刻把 T 换成空格并保留小数秒；是否写“是 / 否”。
    assert(trialCsv.includes(',"\'2609","\'=件二",3,"普通","2026-09-08","2026-09-10 10:00:00.250000","2026-09-10 10:00:00.250000",0,0,"是","否",1,0,"预计按期","无变化或提前",'), trialCsv);
    // R2-A04：已退出本次试调的 reference_only 批次（after=null, op_changes_state='unavailable'），
    // TrialResults 批次对比表显示「已退出本次试调」/「不适用」，TrialExport.csv 的试调完工/超期/提前量/工序调整/换设备均为空单元格（绝不写「否」）。
    const exitedImpact = {
      ...trialClosedImpact,
      batch_ref: '4'.repeat(48), batch_id: 'B-EXIT', part_name: '件四', part_label: 'P4 · 件四',
      due_date: '2026-09-12', due_state: 'specified', due_issue: null,
      color_tier: 'neutral', membership_state: 'reference_only',
      old_finish_at: '2026-09-10T10:00:00', new_finish_at: null, shift_hours: null,
      op_changed: 0, machine_change_count: null, op_changes_state: 'unavailable',
      comparable: false, still_overdue: false,
      before: plannedBatchDelivery, after: null,
    };
    r4ResultTab = 'delivery';
    const exitedResultsTree = r4Hooks.render(() => TrialRes.Results({ data: { ...trialData, impacts: [trialClosedImpact, trialCompletedImpact, exitedImpact],
      impact_summary: { red: 0, orange: 0, yellow: 0, green: 1, neutral: 2 } }, onSelect() {} }), 'r2-a04-exited-results');
    const deliveryTableEl = outsourcingNodes(exitedResultsTree).find(n => n.props && n.props.label === '批次交付对比' && Array.isArray(n.props.columns));
    assert(deliveryTableEl, 'R2-A04: 批次对比表必须存在');
    const exitedRowData = deliveryTableEl.props.rows.find(r => r.batch_id === 'B-EXIT');
    assert(exitedRowData, 'R2-A04: 批次对比表必须包含已退出批次行');
    const exitedCellMap = Object.fromEntries(deliveryTableEl.props.columns.map(([label, fn]) => [label, textOf(fn(exitedRowData))]));
    assert.equal(exitedCellMap['试调工序安排 / 完工时间'], '已退出本次试调', 'R2-A04: 试调工序安排 / 完工时间显示「已退出本次试调」: ' + JSON.stringify(exitedCellMap));
    assert.equal(exitedCellMap['完工变化'], '已退出本次试调', 'R2-A04: 完工变化显示「已退出本次试调」');
    assert.equal(exitedCellMap['交付状态'], '已退出本次试调', 'R2-A04: 交付状态显示「已退出本次试调」');
    assert.equal(exitedCellMap['超期（小时）'], '不适用', 'R2-A04: 超期（小时）显示「不适用」');
    // R2-A12：TrialResults 交付表徽章挂载 .rd-badge.rd-tier-*
    const tierColFn = deliveryTableEl.props.columns[0][1];
    for (const row of deliveryTableEl.props.rows) {
      const cellEl = tierColFn(row);
      const renderedCell = cellEl && typeof cellEl.type === 'function' ? cellEl.type(cellEl.props) : cellEl;
      const badge = outsourcingNodes(renderedCell).find(node => node.type === 'span' && node.props && node.props['data-color-tier']);
      assert(badge, 'R2-A12: 交付表每行都应渲染带 data-color-tier 的影响档位徽章');
      const tier = badge.props['data-color-tier'];
      const cls = String(badge.props.className || '').split(/\s+/);
      assert(cls.includes('rd-badge') && cls.includes('rd-tier-' + tier), 'R2-A12: 交付表徽章必须挂载 .rd-badge.rd-tier-' + tier + ': ' + badge.props.className);
    }
    const exitedCsvText = TrialExp.csv({ ...trialData, impacts: [exitedImpact], impact_summary: { red: 0, orange: 0, yellow: 0, green: 0, neutral: 1 } }).text;
    const parseCsvLine = line => {
      const cells = [];
      let cur = '', inQuote = false;
      for (let i = 0; i < line.length; i++) {
        const ch = line[i];
        if (inQuote) {
          if (ch === '"' && line[i + 1] === '"') { cur += '"'; i++; }
          else if (ch === '"') inQuote = false;
          else cur += ch;
        } else if (ch === '"') inQuote = true;
        else if (ch === ',') { cells.push(cur); cur = ''; }
        else cur += ch;
      }
      cells.push(cur);
      return cells;
    };
    const exitedCsvLines = exitedCsvText.replace(/^\uFEFF/, '').trim().split('\r\n');
    assert.equal(exitedCsvLines.length, 2, 'R2-A04: 导出表头 + 1 条退出批次行');
    const exitedHeaderCells = parseCsvLine(exitedCsvLines[0]);
    const exitedRowCells = parseCsvLine(exitedCsvLines[1]);
    const csvCol = name => {
      const idx = exitedHeaderCells.indexOf(name);
      assert(idx >= 0, 'Missing CSV header: ' + name);
      return exitedRowCells[idx];
    };
    assert.equal(csvCol('批次'), 'B-EXIT');
    assert.equal(csvCol('对比基准预计完工 / 报工确认完工'), '2026-09-10 10:00:00');
    assert.equal(csvCol('试调预计完工 / 报工确认完工'), '', 'R2-A04: 退出批次试调完工为空单元格');
    assert.equal(csvCol('超期（小时）'), '', 'R2-A04: 退出批次超期小时为空单元格');
    assert.equal(csvCol('预计完工提前（小时，负数为延后）'), '', 'R2-A04: 退出批次提前量为空单元格');
    assert.equal(csvCol('工序调整'), '', 'R2-A04: 退出批次工序调整必须为空单元格，绝不写成「否」');
    assert.equal(csvCol('换设备'), '', 'R2-A04: 退出批次换设备必须为空单元格，绝不写成「否」');
    assert.equal(csvCol('调整工序数'), '', 'P8-B5: 退出批次调整工序数为空单元格，绝不写成 0');
    assert.equal(csvCol('换设备工序数'), '', 'P8-B5: 退出批次换设备工序数为空单元格，绝不写成 0');
    assert.equal(csvCol('交付风险'), '已退出本次试调');
    assert.equal(csvCol('试调工序安排'), '已退出本次试调');
    assert.equal(csvCol('试调已安排部分预计完工'), '', 'R2-A04: 退出批次试调部分完工为空单元格');
    assert.equal(csvCol('试调其他未安排工序'), '', 'R2-A04: 退出批次试调其他未安排为空单元格');
    assert.equal(csvCol('试调缺料未安排工序'), '', 'R2-A04: 退出批次试调缺料未安排为空单元格');
    // 已保存方案导出使用 trial_scenario_status（已保存），且支持试调方案来源编号。
    const savedScenarioCsv = TrialExp.csv({ ...trialData, status: 'saved', scenario_ref: 's'.repeat(48), saved_at: '2026-09-10T09:00:00',
      base: { scenario_ref: '9'.repeat(48) } }).text;
    assert(savedScenarioCsv.includes(',"已保存",') && savedScenarioCsv.includes('"试调方案：' + '9'.repeat(48) + '"'), savedScenarioCsv);
    // A6/A11：三道不同工序在同一台设备上起止相同，两条重叠说明各写两端的工序、安排和设备永久编号，读得出是哪一对；两端按这一侧的安排号
    // 定位（原安排认原安排号 original.row_ref，当前试调认 row_ref），起止保留秒数，现有列不变。背景实绩端由 test_trial_whole_batch_deferred 的真实结案实绩锁定。
    const [opX, opY, opZ, rowX, rowY, rowZ, chgMachine, srcX, srcY, srcZ] = ['4', '5', '6', '7', '8', 'e', 'f', 'a', 'b', 'c'].map(c => c.repeat(48));
    const chgTask = (operation_ref, row_ref, source_row_ref) => ({ task_ref: row_ref, row_ref, operation_ref, original: { row_ref: source_row_ref } });
    const conflictAt = (previous, next, previousRow, nextRow) => ({ code: 'arrangement_conflict', message: '设备上的不同工序安排重叠。',
      machine_ref: chgMachine, machine_label: '一号车床', previous_operation_ref: previous, next_operation_ref: next, previous_row_ref: previousRow, next_row_ref: nextRow,
      previous_segment_index: null, next_segment_index: null, previous_display_segment_index: null, next_display_segment_index: null,
      previous_start: '2026-09-09T08:00:00', previous_end: '2026-09-09T09:00:30', next_start: '2026-09-09T08:00:00', next_end: '2026-09-09T09:00:30' });
    const changeSide = issues => ({ count: null, known_count: 0, unknown_count: 0, conflict_count: issues.length, issues, events: [] });
    const changeCsv = TrialExp.changeovers({ name: '同机三工序', draft_ref: 'd'.repeat(48),
      tasks: [chgTask(opX, rowX, srcX), chgTask(opY, rowY, srcY), chgTask(opZ, rowZ, srcZ)], comparison: { changeover_common: {
      before: changeSide([conflictAt(opX, opY, srcX, srcY)]),
      after: changeSide([conflictAt(opX, opY, rowX, rowY), conflictAt(opX, opZ, rowX, rowZ)]) } } }).text;
    const sameTime = ' 2026-09-09 08:00:00 至 2026-09-09 09:00:30';
    const conflictText = (previous, next) => '设备上的不同工序安排重叠。（设备 一号车床，设备编号 ' + chgMachine + '：前序工序 ' + previous + sameTime + '；后序工序 ' + next + sameTime + '）';
    for (const expected of [conflictText(opX + '（安排 ' + rowX + '）', opY + '（安排 ' + rowY + '）'), conflictText(opX + '（安排 ' + rowX + '）', opZ + '（安排 ' + rowZ + '）'),
      conflictText(opX + '（安排 ' + srcX + '）', opY + '（安排 ' + srcY + '）')]) assert(changeCsv.includes(expected), 'A6: 试调换型 CSV 的冲突说明写全两端身份: ' + expected + '\n' + changeCsv);
    assert.equal(changeCsv.split('\r\n')[0], '\uFEFF' + ['方案', '安排侧', '记录类型', '工种切换次数（次）', '已知切换（次）', '未知工序数', '冲突数', '设备',
      '前工种', '后工种', '前序开工', '前序完工', '后序开工', '后序完工', '重叠', '缺项说明', '设备编号', '前工序编号', '后工序编号', '前安排编号', '后安排编号',
      '草稿编号', '试调方案编号'].map(name => '"' + name + '"').join(','), 'A6: 试调换型 CSV 列不变');
    // B6：历史记录渲染顺延后道列表。
    r4ResultTab = 'history';
    const trialHistoryTree = r4Hooks.render(() => TrialRes.Results({
      data: {
        ...trialData,
        change_history: [{
          change_ref: 'h'.repeat(48), task_ref: anchorTask.task_ref,
          before: { machine_ref: anchorTask.machine_ref, operator_ref: anchorTask.operator_ref, start: '2026-09-09T08:00:00', end: '2026-09-09T10:00:00' },
          after: { machine_ref: anchorTask.machine_ref, operator_ref: anchorTask.operator_ref, start: '2026-09-09T10:00:00', end: '2026-09-09T12:00:00' },
          cascaded: [{
            task_ref: mergedExternalTask.task_ref,
            before: { machine_ref: null, operator_ref: null, start: '2026-09-09T10:00:00', end: '2026-09-09T12:00:00' },
            after: { machine_ref: null, operator_ref: null, start: '2026-09-09T12:00:00', end: '2026-09-09T14:00:00' },
          }],
          validation: { constraints_status: 'warning', issues: [] }, recorded_at: '2026-09-10T08:30:00', local_operator: '王工',
        }],
      },
      onSelect() {},
    }), 'r4-trial-history-cascaded');
    const trialHistoryText = textOf(trialHistoryTree);
    assert(trialHistoryText.includes('同步顺延 1 道') && trialHistoryText.includes('有提示'), trialHistoryText);
    assert(trialCsv.includes('报工确认完工：2026-09-09 10:00:00') && trialCsv.includes('报工确认完工：2026-09-11 16:00:00')
      && trialCsv.includes('；更新时间：2026-09-10 08:00:00；') && !/\dT\d/.test(trialCsv), trialCsv);
    assert(trialCsv.includes('实际超期') && trialCsv.includes('已结案退出') && trialCsv.includes('实际按期') && trialCsv.includes('已完工固定') && !trialCsv.includes('预计超期'));
    fieldQueryStub.useQuery = settledFieldRead({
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
      });
    const fieldProps = { taskRef: 'a'.repeat(48), scope: {}, returnContext: {}, snapshot: 'snap-1', command: commandStub({ locked: false }), editor: null, retained: null, isCurrentOfficial: false, refreshing: false, progress: { locked: false }, onDraft() {}, onEdit() {}, onCloseEditor() {}, onNavigate() {}, nextDraft: null, onContinueReady() {}, onRefresh() {} };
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
    // hrs-2 & hrs-3：现场范围汇总（区分空范围/自制未报工/纯外协）、外协有效与撤销记录、外协撤销窗、自制与外协结案横幅。
    {
      const ffCtx = vm.createContext({ window: {}, React: r4Hooks.React, Map, Set, Object, Number, Date, __wbStubs: {
        'FieldControls.jsx': { Button: 'button' },
      } });
      for (const name of ['shared/contract/kit.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'FieldContract.js', 'FieldFilters.jsx']) load(ffCtx, name);
      const FieldFilters = mod(ffCtx, 'FieldFilters.jsx').default;
      const baseSum = { state_counts: { unreported: 0, started: 0, partial: 0, complete: 1 }, state_scope_tasks: 1,
        effective_processing_hours: null, known_effective_processing_hours: null, unknown_hour_reports: 0 };
      const renderSum = (patch, key) => textOf(r4Hooks.render(() => FieldFilters({ scope: {}, onChange() {}, disabled: false, summary: { ...baseSum, ...patch } }), key));
      const extSumText = renderSum({ processing_hours_applicable: false }, 'hrs-ff-ext');
      const intUnrepText = renderSum({ processing_hours_applicable: true }, 'hrs-ff-int');
      const emptySumText = renderSum({ state_scope_tasks: 0, processing_hours_applicable: null }, 'hrs-ff-empty');
      const zeroHoursText = renderSum({ processing_hours_applicable: true, effective_processing_hours: 0, known_effective_processing_hours: 0 }, 'hrs-ff-zero');
      const tinyHoursText = renderSum({ processing_hours_applicable: true, effective_processing_hours: 0.0004, known_effective_processing_hours: 0.0004 }, 'hrs-ff-tiny');
      const normalHoursText = renderSum({ processing_hours_applicable: true, effective_processing_hours: 1.25, known_effective_processing_hours: 1.25 }, 'hrs-ff-norm');
      const partialHoursText = renderSum({ processing_hours_applicable: true, effective_processing_hours: null, known_effective_processing_hours: 1.5, unknown_hour_reports: 2 }, 'hrs-ff-partial');
      const allMissingText = renderSum({ processing_hours_applicable: true, effective_processing_hours: null, known_effective_processing_hours: null, unknown_hour_reports: 3 }, 'hrs-ff-missing');
      assert(extSumText.includes('累计实报工时不适用') && !extSumText.includes('未知'), extSumText);
      assert(intUnrepText.includes('累计实报工时暂无实报工时') && !intUnrepText.includes('未知') && !intUnrepText.includes('不适用'), intUnrepText);
      assert(emptySumText.includes('累计实报工时无匹配工序') && !emptySumText.includes('未知') && !emptySumText.includes('不适用'), emptySumText);
      assert(zeroHoursText.includes('累计实报工时0 小时'), zeroHoursText);
      assert(tinyHoursText.includes('累计实报工时不到 0.001 小时') && !tinyHoursText.includes('累计实报工时0 小时'), tinyHoursText);
      assert(normalHoursText.includes('累计实报工时1.25 小时'), normalHoursText);
      assert(partialHoursText.includes('累计实报工时已知小计 1.5 小时2 条待补') && !partialHoursText.includes('未知'), partialHoursText);
      assert(allMissingText.includes('累计实报工时待补齐3 条待补') && !allMissingText.includes('已知小计') && !allMissingText.includes('未知'), allMissingText);

      // FieldDetail：外协有效记录、已撤销记录均写“不适用”；已结案横幅区分自制与外协。
      const closedIntTask = {
        task_ref: 'a'.repeat(48), plan_ref: '1'.repeat(48), operation_ref: 'b'.repeat(48),
        batch_id: 'B-CLOSED-INT', operation_label: '10 车削', piece_id: null, quantity: 10, batch_quantity: 10,
        source: 'internal', processing_hours_applicable: true,
        execution: {
          execution_state: 'complete', closed_out_maintenance: true, write_context: { capabilities: {}, blocked_reasons: [] }, data_gaps: [],
          reports: [{
            report_ref: '6'.repeat(48), report_no: 'R-INT-1', recorded_against_plan_ref: '1'.repeat(48), recorded_plan_relation: 'current',
            completed_quantity: 10, actual_start: '2026-09-09T08:00:00', actual_end: '2026-09-09T10:00:00',
            effective_processing_hours: 1.5, processing_hours_applicable: true,
            actual_machine_label: 'M1', actual_operator_label: 'O1', remark: '',
            write_context: { capabilities: {}, blocked_reasons: [] }, correction_history: [],
          }],
          voided_reports: [],
        },
      };
      fieldQueryStub.useQuery = settledFieldRead(closedIntTask);
      const closedIntText = textOf(r4Hooks.render(() => FieldDet(fieldProps), 'hrs-closed-int'));
      assert(closedIntText.includes('已结案 · 仅可补齐空备注或更正工时与备注'), closedIntText);

      const closedExtTask = {
        task_ref: 'c'.repeat(48), plan_ref: '1'.repeat(48), operation_ref: 'd'.repeat(48),
        batch_id: 'B-CLOSED-EXT', operation_label: '20 电镀', piece_id: null, quantity: 10, batch_quantity: 10,
        source: 'external', processing_hours_applicable: false,
        execution: {
          execution_state: 'complete', closed_out_maintenance: true, write_context: { capabilities: {}, blocked_reasons: [] }, data_gaps: [],
          reports: [{
            report_ref: '7'.repeat(48), report_no: 'R-EXT-1', recorded_against_plan_ref: '1'.repeat(48), recorded_plan_relation: 'current',
            completed_quantity: 10, actual_start: '2026-09-09T10:00:00', actual_end: '2026-09-09T12:00:00',
            effective_processing_hours: null, processing_hours_applicable: false,
            actual_machine_label: null, actual_operator_label: null, remark: '外协回厂',
            write_context: { capabilities: {}, blocked_reasons: [] }, correction_history: [],
          }],
          voided_reports: [{
            void_fact: { void_fact_ref: '8'.repeat(48), recorded_at: '2026-09-09T09:30:00', local_operator: '班长甲', declared_operator: '', reason: '重录' },
            report: {
              report_ref: '9'.repeat(48), report_no: 'R-EXT-VOID', recorded_against_plan_ref: '1'.repeat(48), recorded_plan_relation: 'current',
              completed_quantity: 4, actual_start: '2026-09-09T08:00:00', actual_end: '2026-09-09T09:00:00',
              effective_processing_hours: null, processing_hours_applicable: false,
              actual_machine_label: null, actual_operator_label: null, remark: '',
              recorded_at: '2026-09-09T09:05:00', local_operator: '班长甲', declared_operator: '', source: 'manual',
              revision_ref: 'a'.repeat(48), correction_history: [],
            },
          }],
        },
      };
      fieldQueryStub.useQuery = settledFieldRead(closedExtTask);
      const closedExtTree = r4Hooks.render(() => FieldDet({ ...fieldProps, taskRef: closedExtTask.task_ref }), 'hrs-closed-ext');
      const closedExtText = textOf(closedExtTree);
      assert(closedExtText.includes('已结案 · 仅可维护备注') && !closedExtText.includes('仅可维护工时'), closedExtText);
      const extActiveRow = find(closedExtTree, 'tr', props => textOf(props.children[0]).startsWith('R-EXT-1'));
      assert.equal(textOf(extActiveRow.children[4]), '不适用', extActiveRow.children.map(textOf).join(' | '));
      assert(closedExtText.includes('原数量 4 件 · 原有效工时 不适用'), closedExtText);

      // FieldVoidEditor：外协撤销窗显示“有效工时 不适用”
      const fvCtx = vm.createContext({ window: {}, React: r4Hooks.React, Map, Set, Object, Number, Date, __wbStubs: {
        'FieldAPI.js': { previewVoid: async () => ({ data: {} }) },
        'FieldControls.jsx': { Button: 'button', ErrorBox: 'err', Feedback: 'fb', Issues: 'issues', Conflicts: 'conflicts' },
        'ResourceControls.jsx': { Field: ({ children }) => children },
        'resource-contract.js': { stale: () => false },
        'shared/session/preview-session.js': { usePublishedPreview: () => ({ value: null, error: null, loading: false, clear() {}, run: async () => {} }) },
        'WorkbenchHandlerMemory.js': { useFormMemory: () => ({ open: () => '' }), useHint: () => '' },
      } });
      for (const name of ['shared/contract/kit.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'FieldContract.js', 'FieldVoidEditor.jsx']) load(fvCtx, name);
      const FieldVoidEditor = mod(fvCtx, 'FieldVoidEditor.jsx').default;
      const extVoidText = textOf(r4Hooks.render(() => FieldVoidEditor({
        record: closedExtTask.execution.reports[0],
        command: { busy: false, phase: 'idle', unconfirmed: false, error: null, clearRejection() {} },
        retained: null, guardOwner: null, onDraft() {}, onRefresh() {}, onClose() {},
      }), 'hrs-void-ext'));
      assert(extVoidText.includes('有效工时 不适用') && !extVoidText.includes('有效工时 未填写'), extVoidText);
    }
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
        // 显式日期窗外的段不上轴：日期窗放宽到覆盖三段的 08:00–12:00，三段都在轴上，才能逐段核对冲突隔离。
        const fullWindow = { range_start: '2026-10-12T08:00:00', range_end: '2026-10-12T12:00:00' };
        Object.assign(segData.scope, fullWindow); Object.assign(segData.time_scope, fullWindow);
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
        const realTerms = mod(multiCtx, 'WorkbenchTerms.js');
        const ctrlStubs = {
          'ResourceControls.jsx': {
            Button: 'button', Modal: 'modal', ErrorBox: 'error-box', Field: 'field',
            Issues: ({ issues = [] }) => issues.length ? r4Hooks.React.createElement('div', { className: 'wb-issues', role: 'status' }, issues.map((item, idx) => r4Hooks.React.createElement('div', { key: idx }, typeof item === 'string' ? item : item.message))) : null,
          },
          'WorkbenchFormat.js': { compactDateTime: String, number: String, percent: String, hours: String },
          'WorkbenchTerms.js': {
            handler: '经办人', download_started: String, actions: { query_result: '查询结果' },
            plan_impact_color_tiers: realTerms.plan_impact_color_tiers,
            trial_source_label: realTerms.trial_source_label,
          },
          'WorkbenchReferences.jsx': { WorkbenchError: 'wb-error', errorText: e => e.message },
          'WorkbenchControls.jsx': { Pager: 'pager' },
          'WorkbenchHandlerMemory.js': { useHint: () => '' },
          'TrialExport.js': {},
          'shared/network/transport.js': {},
        };
        const ctrlCtx = vm.createContext({ window: {}, React: r4Hooks.React, __wbStubs: ctrlStubs, Map, WeakMap, Array, Object, Number, Math });
        load(ctrlCtx, 'shared/contract/kit.js');
        const TrialContract = load(ctrlCtx, 'TrialContract.js');
        const PlanImpact = load(ctrlCtx, 'WorkbenchPlanImpact.jsx');
        const TrialCtrl = load(ctrlCtx, 'TrialControls.jsx');
        assert.equal(TrialCtrl.ImpactSummaryStrip, undefined, 'P8: 旧 TrialControls.ImpactSummaryStrip 已移出归零');
        const TrialAdoptCtrl = load(ctrlCtx, 'TrialAdoptionControls.jsx');
        const RunAdoptCtrl = load(ctrlCtx, 'RunAdoptionControls.jsx');
        const tA = 'a'.repeat(48), tB = 'b'.repeat(48);
        const issueSubjects = TrialContract.taskIndexes([
          { task_ref: tA, row_ref: tA, operation_ref: 'c'.repeat(48), original: { row_ref: 'e'.repeat(48) }, batch_id: 'B-1', sequence: 10, process_label: '车削', piece_id: null },
          { task_ref: tB, row_ref: tB, operation_ref: 'd'.repeat(48), original: { row_ref: 'f'.repeat(48) }, batch_id: 'B-2', sequence: 20, process_label: '铣削', piece_id: 'P1' },
        ]);
        const issueText = r4Hooks.render(() => textOf(TrialCtrl.Issues({ rows: [
          { severity: 'blocker', batch_id: 'B-EXT-1', message: '合并外协周期分裂' },
          { severity: 'blocker', task_ref: tA, related_task_ref: tB, message: '设备时间重叠' },
          { severity: 'warning', message: '整批提示' },
        ], subjects: issueSubjects, layout: 'table', onLocate() {} })), 'r10-trial-issues');
        assert(issueText.includes('批次 B-EXT-1') && issueText.includes('整体') && issueText.includes('B-1 · 10 车削') && issueText.includes('关联：B-2 · 20 铣削（分件 P1）'), issueText);
        const trialConflictText = r4Hooks.render(() => textOf(TrialAdoptCtrl.Dialog({
          session: {
            result: null, preview: null, disabled: false,
            error: { message: '正式计划已变化', conflicts: [{ batch_id: 'B-EXT-1', message: '合并外协周期分裂明细' }] },
            notice: '', busy: false, original: { scenario_ref: '1'.repeat(48), task_count: 1, baseline: { version: 1 } },
            draft: { reason: '正式采用试调', declared_operator: '计划员' }, close() {}, change() {}, inspect() {}, submit() {} },
          name: '试调方案', tasks: [], unplannedOperations: [], closedOutOperations: [],
        })), 'r10-trial-adopt-conflicts');
        assert(trialConflictText.includes('批次 B-EXT-1') && trialConflictText.includes('合并外协周期分裂明细'), trialConflictText);
        const runConflictText = r4Hooks.render(() => textOf(RunAdoptCtrl.Dialog({
          value: { candidate_ref: '2'.repeat(48), task_count: 1, baseline: { version: 1 } },
          result: null, preview: null,
          candidateDisplay: { label: '候选 A' }, draft: { reason: '正式采用候选', declared_operator: '计划员' }, busy: false,
          error: { message: '排产时的正式计划已经变了', conflicts: [{ batch_id: 'B-EXT-2', message: '候选采用外协分裂明细' }] },
          canStart: true,
          onChange() {}, onClose() {}, onPreview() {}, onConfirm() {}, onNavigate() {},
        })), 'r10-run-adopt-conflicts');
        assert(runConflictText.includes('批次 B-EXT-2') && runConflictText.includes('候选采用外协分裂明细'), runConflictText);
        // P8: WorkbenchPlanImpact.ImpactSummaryStrip 统一承载交互筛选芯片态与静态徽章态，TrialAdoptionControls / TrialResults / RunDecisionDetails 直接复用。
        const selectedTiers = [];
        const interactiveStrip = PlanImpact.ImpactSummaryStrip({
          summary: { red: 1, orange: 2, yellow: 0, green: 3, neutral: 4 },
          activeTier: 'all',
          onSelectTier: tier => selectedTiers.push(tier),
        });
        assert.equal(interactiveStrip.props.role, 'group');
        assert.equal(interactiveStrip.props['aria-label'], '影响档位统计');
        const stripBtns = outsourcingNodes(interactiveStrip).filter(node => node.type === 'button');
        assert.equal(stripBtns.length, 6, '交互态含「全部」+ 5 个影响档位筛选芯片');
        stripBtns.find(b => b.props['data-color-tier'] === 'red').props.onClick();
        assert.deepEqual(selectedTiers, ['red']);
        // summary=null（切换筛选分面读取新计数期间）不得误显 0 批
        const pendingStrip = PlanImpact.ImpactSummaryStrip({
          summary: null,
          activeTier: 'all',
          onSelectTier() {},
          disabled: true,
        });
        assert(!textOf(pendingStrip).includes('0 批'), 'P8: summary=null 时不误显 0 批: ' + textOf(pendingStrip));
        const staticStrip = PlanImpact.ImpactSummaryStrip({
          summary: { red: 1, orange: 0, yellow: 1, green: 0, neutral: 2 },
          ariaLabel: '本次采用批次影响汇总',
        });
        assert.equal(staticStrip.props.role, 'region');
        assert.equal(staticStrip.props['aria-label'], '本次采用批次影响汇总');
        assert.equal(outsourcingNodes(staticStrip).filter(node => node.type === 'button').length, 0, '无 onSelectTier 时静态徽章态不渲染按钮');
        const trialSummaryTree = r4Hooks.render(() => textOf(TrialAdoptCtrl.Dialog({
          session: {
            saveAndAdopt: true, result: null, disabled: false, error: null, notice: '', busy: false,
            original: { draft_ref: '1'.repeat(48), revision: 1, task_count: 2, baseline: { version: 1 } },
            preview: { draft_ref: '1'.repeat(48), task_count: 2, baseline: { version: 1 },
              impact_summary: { red: 2, orange: 0, yellow: 1, green: 0, neutral: 0 },
              validation: { status: 'valid', can_adopt: true, issues: [] } },
            draft: { name: '方案', reason: '', declared_operator: '计划员' }, close() {}, change() {}, inspect() {}, submit() {},
          },
          baseIdentity: { kind: 'candidate', candidate_ref: '3'.repeat(48), display_name: '候选方案 A', completeness: 'complete' },
          name: '', tasks: [], unplannedOperations: [], closedOutOperations: [],
        })), 'r1-trial-adopt-impact-strip');
        assert(trialSummaryTree.includes('新增超期') && trialSummaryTree.includes('顺延或换设备') && trialSummaryTree.includes('批次影响对比来源') && trialSummaryTree.includes('排产候选《候选方案 A》') && trialSummaryTree.includes('这次预检核对的正式计划'), trialSummaryTree);
        // P8 / R2-A11：WorkbenchPlanImpact 五档交互芯片、静态徽章与 TrialResults 批次对比行徽章均挂载 .rd-badge.rd-tier-* 且旧类名 tt-tier-* 归零，
        // 合并工作台样式中按元素实际类名精确匹配，五档芯片与行徽章的背景/文字/边框互不串扰且红档与橙档明确不同。
        const allTiers = Object.keys(realTerms.plan_impact_color_tiers);
        assert.deepEqual(allTiers, ['red', 'orange', 'yellow', 'green', 'neutral']);
        const legacyTierClasses = allTiers.map(tier => 'tt-tier-' + tier);
        const assertNoLegacyTierClass = (classes, label) => {
          for (const legacy of legacyTierClasses) {
            assert(!classes.includes(legacy), 'R2-A11: ' + label + ' 不得再含旧类名 ' + legacy + ': ' + classes.join(' '));
          }
        };
        const allChipBtn = stripBtns.find(b => !b.props['data-color-tier']);
        assert(allChipBtn && String(allChipBtn.props.className).split(/\s+/).includes('wb-tier-chip'), 'R2-A11: 「全部」芯片不带 data-color-tier');
        assertNoLegacyTierClass(String(allChipBtn.props.className || '').split(/\s+/), '全部芯片按钮');
        const chipClassMap = {}, badgeClassMap = {};
        for (const tier of allTiers) {
          const chip = stripBtns.find(b => b.props['data-color-tier'] === tier);
          assert(chip, 'R2-A11: 交互态缺少档位芯片 ' + tier);
          const chipClasses = String(chip.props.className || '').split(/\s+/).filter(Boolean);
          assert(chipClasses.includes('rd-badge') && chipClasses.includes('rd-tier-' + tier) && chipClasses.includes('wb-tier-chip'),
            'R2-A11: 交互态芯片必须同时挂载 .rd-badge.rd-tier-' + tier + ' 与 .wb-tier-chip: ' + chip.props.className);
          assertNoLegacyTierClass(chipClasses, '交互态芯片 ' + tier);
          chipClassMap[tier] = chipClasses;
          const badge = outsourcingNodes(staticStrip).find(n => n.type === 'span' && n.props && n.props['data-color-tier'] === tier);
          assert(badge, 'R2-A11: 静态态缺少档位徽章 ' + tier);
          const badgeClasses = String(badge.props.className || '').split(/\s+/).filter(Boolean);
          assert(badgeClasses.includes('rd-badge') && badgeClasses.includes('rd-tier-' + tier) && badgeClasses.includes('wb-tier-badge'),
            'R2-A11: 静态态徽章必须同时挂载 .rd-badge.rd-tier-' + tier + ' 与 .wb-tier-badge: ' + badge.props.className);
          assertNoLegacyTierClass(badgeClasses, '静态态徽章 ' + tier);
          badgeClassMap[tier] = badgeClasses;
        }
        // 同时渲染 TrialResults 批次交付对比表格，核验行徽章由 WorkbenchPlanImpact.ImpactBadges 统一渲染 .rd-badge.rd-tier-*
        const resultsCtx = vm.createContext({ window: {}, React: r4Hooks.React, __wbStubs: {
          ...ctrlStubs,
          'TrialControls.jsx': TrialCtrl,
          'TrialContract.js': { frozenReason: () => null, hasValidExecutionAnchor: () => false },
          'WorkbenchTerms.js': realTerms,
          'WorkbenchFormat.js': { compactDateTime: String, dateTime: String, number: String, percent: String, hours: String },
          'RunOperationEffort.jsx': { Effort: 'effort', hoursPair: () => '' },
          'TrialAdoptionHistoryState.js': { readTabEntry: () => null, readWriteError: () => null, clear() {}, remember() {}, subscribe: () => () => {} },
          'TrialViewState.js': { useView: () => ({ value: { result_tab: 'delivery' }, error: null, change: () => true, reset() {} }), Notice: () => null },
          'TrialGantt.jsx': { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) },
          'TrialAdoptionHistory.jsx': () => null,
          'WorkbenchReferences.jsx': { WorkbenchReference: 'ref' },
          'shared/contract/kit.js': { failure: msg => new Error(msg) },
        }, Map, Array, Object, Number, Math });
        load(resultsCtx, 'WorkbenchPlanImpact.jsx');
        const TrialResMod = load(resultsCtx, 'TrialResults.jsx');
        const emptyDelivery = { state: 'complete', overdue_count: 0, total_tardiness_hours: 0, known_overdue_count: 0, known_tardiness_hours: 0, unknown_due_count: 0, covered_batches: 5, total_batches: 5 };
        const tierResultsTree = r4Hooks.render(() => TrialResMod.Results({
          data: {
            draft_ref: '1'.repeat(48),
            tasks: [], resources: { machines: [], operators: [] }, capacity: { resources: [] }, change_history: [], unplanned_operations: [],
            validation: { constraints_status: 'valid', issues: [] },
            impact_summary: { red: 1, orange: 1, yellow: 1, green: 1, neutral: 1 },
            impacts: allTiers.map((tier, idx) => ({
              batch_ref: String(idx + 1).repeat(48), row_ref: String(idx + 1).repeat(48), batch_id: 'B-' + tier, part_name: '零件' + idx, quantity: 10,
              due_date: '2026-10-20', due_state: 'specified', due_issue: null, color_tier: tier,
              shift_hours: 0, op_changes_state: 'complete', op_changed: 0, op_total: 1, machine_change_count: 0,
              before: { completion_state: 'complete', planned_finish: '2026-10-12T10:00:00', ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, delivery_source: 'planned', risk: 'on_time', delay_hours: 0 },
              after: { completion_state: 'complete', planned_finish: '2026-10-12T10:00:00', ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, delivery_source: 'planned', risk: 'on_time', delay_hours: 0 },
            })),
            comparison: { before_delivery_summary: emptyDelivery, delivery_summary: emptyDelivery },
          },
          adoptions: 0,
          onSelect() {},
        }), 'r2-a11-trial-results-tier-badges');
        const expandNode = node => {
          if (!node || typeof node !== 'object') return node;
          if (Array.isArray(node)) return node.map(expandNode);
          if (typeof node.type === 'function') return expandNode(node.type(node.props));
          const children = node.props && node.props.children;
          if (children === undefined) return node;
          const mapped = Array.isArray(children) ? children.map(expandNode) : expandNode(children);
          return { ...node, props: { ...node.props, children: mapped } };
        };
        const expandedResultsTree = r4Hooks.render(() => expandNode(tierResultsTree), 'r2-a11-trial-results-expand');
        const rowBadges = outsourcingNodes(expandedResultsTree).filter(n => n.type === 'span' && n.props && n.props['data-color-tier']);
        assert.equal(rowBadges.length, 5, 'R2-A11: 批次对比表格必须渲染全部 5 个档位行徽章');
        for (const tier of allTiers) {
          const rowBadge = rowBadges.find(n => n.props['data-color-tier'] === tier);
          assert(rowBadge, 'R2-A11: 批次对比表格缺少档位行徽章 ' + tier);
          const rowClasses = String(rowBadge.props.className || '').split(/\s+/).filter(Boolean);
          assert(rowClasses.includes('rd-badge') && rowClasses.includes('rd-tier-' + tier),
            'R2-A11: 行徽章必须挂载 .rd-badge.rd-tier-' + tier + ': ' + rowBadge.props.className);
          assertNoLegacyTierClass(rowClasses, '批次对比行徽章 ' + tier);
        }
        const assetsDir = process.env.APS_WORKBENCH_CONTRACT_ASSETS;
        const combinedCss = fs.readFileSync(
          assetsDir ? path.join(assetsDir, 'app/workbench.css') : path.join(root, 'static/workbench/app/workbench.css'),
          'utf8',
        );
        const parseCssRules = cssText => {
          const cleaned = cssText.replace(/\/\*[\s\S]*?\*\//g, '');
          const rules = [];
          const re = /([^{}@]+)\{([^{}]+)\}/g;
          let match;
          while ((match = re.exec(cleaned)) !== null) {
            const selectors = match[1].split(',').map(s => s.trim()).filter(Boolean);
            const decls = {};
            for (const part of match[2].split(';')) {
              const idx = part.indexOf(':');
              if (idx > 0) decls[part.slice(0, idx).trim().toLowerCase()] = part.slice(idx + 1).trim();
            }
            rules.push({ selectors, decls });
          }
          return rules;
        };
        const cssRules = parseCssRules(combinedCss);
        for (const legacy of legacyTierClasses) {
          assert(!combinedCss.includes('.' + legacy), 'R2-A11: 合并工作台样式不得再残留旧选择器 .' + legacy);
        }
        // 核验裸 .wb-tier-chip 规则不声明 background / color / border-color（只允许 :not([data-color-tier]) 给「全部」上中性底色）
        for (const rule of cssRules) {
          if (rule.selectors.some(s => s === '.wb-tier-chip')) {
            assert.equal(rule.decls.background, undefined, 'R2-A11: 裸 .wb-tier-chip 不得声明 background 覆盖五档芯片');
            assert.equal(rule.decls['background-color'], undefined, 'R2-A11: 裸 .wb-tier-chip 不得声明 background-color 覆盖五档芯片');
            assert.equal(rule.decls.color, undefined, 'R2-A11: 裸 .wb-tier-chip 不得声明 color 覆盖五档芯片');
            assert.equal(rule.decls['border-color'], undefined, 'R2-A11: 裸 .wb-tier-chip 不得声明 border-color 覆盖五档芯片');
          }
        }
        // 按元素实际类名集合与 data-color-tier 属性精确匹配浅色默认主题下命中的复合选择器（兼容 border / background 简写，不把仅 .tt-tier-badge 的规则套到 .tt-tier-chip 上）
        const matchesElementSelector = (selector, classList, tierAttr) => {
          if (selector.includes('data-theme="dark"')) return false;
          if (/[\s>+~]/.test(selector)) return false;
          let rest = selector;
          if (rest.includes(':not([data-color-tier])')) {
            if (tierAttr !== null) return false;
            rest = rest.replace(/:not\(\[data-color-tier\]\)/g, '');
          }
          const attrMatch = rest.match(/\[data-color-tier=(?:"([^"]+)"|'([^']+)'|([^\]]+))\]/);
          if (attrMatch) {
            const expected = attrMatch[1] || attrMatch[2] || attrMatch[3];
            if (tierAttr !== expected) return false;
            rest = rest.replace(attrMatch[0], '');
          }
          if (rest.includes(':') || rest.includes('[')) return false;
          const tokens = rest.match(/\.[A-Za-z0-9_-]+/g);
          if (!tokens || tokens.join('') !== rest) return false;
          return tokens.every(tok => classList.includes(tok.slice(1)));
        };
        const borderColorFromShorthand = borderVal => {
          if (!borderVal) return undefined;
          const m = borderVal.match(/(?:var\([^)]+\)|#[0-9a-fA-F]{3,8}|rgba?\([^)]+\)|transparent|currentColor)\s*$/);
          return m ? m[0].trim() : borderVal;
        };
        const resolveElementStyles = (classList, tierAttr) => {
          const style = {};
          for (const rule of cssRules) {
            if (!rule.selectors.some(s => matchesElementSelector(s, classList, tierAttr))) continue;
            if (rule.decls.background !== undefined) style.background = rule.decls.background;
            if (rule.decls['background-color'] !== undefined) style.background = rule.decls['background-color'];
            if (rule.decls.color !== undefined) style.color = rule.decls.color;
            if (rule.decls.border !== undefined) style.borderColor = borderColorFromShorthand(rule.decls.border);
            if (rule.decls['border-color'] !== undefined) style.borderColor = rule.decls['border-color'];
          }
          return style;
        };
        const allChipStyle = resolveElementStyles(String(allChipBtn.props.className || '').split(/\s+/).filter(Boolean), null);
        assert(allChipStyle.background && allChipStyle.color && allChipStyle.borderColor,
          'R2-A11: 「全部」按钮经 :not([data-color-tier]) 必须具备中性底色/文字/边框: ' + JSON.stringify(allChipStyle));
        const chipStyles = Object.fromEntries(allTiers.map(tier => [tier, resolveElementStyles(chipClassMap[tier], tier)]));
        const badgeStyles = Object.fromEntries(allTiers.map(tier => [tier, resolveElementStyles(badgeClassMap[tier], tier)]));
        for (const [label, styles] of [['交互芯片 .tt-tier-chip', chipStyles], ['静态/行徽章 .tt-tier-badge', badgeStyles]]) {
          for (const tier of allTiers) {
            assert(styles[tier].background && styles[tier].color && styles[tier].borderColor,
              'R2-A11: 合并工作台样式中 ' + label + ' 档位 ' + tier + ' 必须具备完整底色/文字/边框: ' + JSON.stringify(styles[tier]));
          }
          assert.notEqual(styles.red.background, styles.orange.background, 'R2-A11: ' + label + ' 红档与橙档底色必须明确不同');
          assert.notEqual(styles.red.borderColor, styles.orange.borderColor, 'R2-A11: ' + label + ' 红档与橙档边框必须明确不同');
          assert.notEqual(styles.red.color, styles.orange.color, 'R2-A11: ' + label + ' 红档与橙档文字色必须明确不同');
        }
      }
      // MINOR 10 前端：FieldContract.blocked 优先取定向 item.action === action 的阻断原因。
      const FieldC = mod(multiCtx, 'FieldContract.js');
      const closedReportCtx = { write_token: 'w'.repeat(32), capabilities: { correct: true, supplement: false }, blocked_reasons: [
        { code: 'other_note', message: '通用说明' },
        { code: 'nothing_to_supplement', action: 'supplement', message: '这条已结案报工没有可补齐的空项；如需修改请点「更正」' },
      ] };
      assert.equal(FieldC.blocked(closedReportCtx, 'correct'), '');
      assert.equal(FieldC.blocked(closedReportCtx, 'supplement'), '这条已结案报工没有可补齐的空项；如需修改请点「更正」');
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
        'GanttPresentationUI.jsx': { ExpandableFrame: 'expandable-frame', Axis: 'axis' },
        'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ unlockSidebar() {}, scrollRestored: true, savedScroll: () => false, locateBoard: false, consumeLocateBoard() {} }) },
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
      assert.equal(Metrics.deltaText(delta, def), '比较范围不同 · 交付依据或实绩时间不同');
      assert.equal(Metrics.deltaText({ state: 'different_coverage', value: null, direction: 'neutral', reason: null }, def), '比较范围不同');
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
      let catSnap = 'snap-1', catBusy = false, catScope = { source: 'production', plan_ref: catPlanRef }, catTree;
      const settleCat = async () => {
        for (let i = 0; i < 4; i++) {
          catTree = catHooks.render(() => CatMod.default({ scope: catScope, snapshot: catSnap, parentBusy: catBusy }), 'report-catalog');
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
      catBusy = true;
      await settleCat();
      assert.equal(catReads.length, 3, '父报表刷新在途期间沿用最近一次落定的票，不重发');
      assert.equal(find(catTree, CatControls.Page).busy, true, '父报表在途时翻页锁住');
      assert.equal(find(catTree, CatControls.Page).page.number, 2, '父报表在途时照画已读回的那页');
      // 父报表刷新产出新 snapshot（且新结果只有 1 页 10 条），子表立即以 page: 1 + 新 snapshot 请求成功。
      catSnap = 'snap-2'; catBusy = false;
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
    // R20-A4：WorkbenchFormat 统一非零量级与有向/带号差值原语，试调准备变化列、原安排变动与计划跨度术语共用唯一口径。
    {
      const fmtHooks = hooks();
      const fmtCtx = vm.createContext({ window: {}, React: fmtHooks.React, __wbStubs: {
        'RunBaselineModel.js': { sourceLabel: () => '自制', statusLabels: { matched: '已匹配' }, resourceChange: () => '未变' },
        'ResourceControls.jsx': { Button: 'button', Issues: 'issues' },
        'WorkbenchControls.jsx': { usePrintLayout: () => false, Pager: 'pager', EmptyState: 'empty' },
        'shared/session/query.js': { useQuery: () => ({}) },
        'RunBaselineAPI.js': {},
        'WorkbenchReferences.jsx': { WorkbenchReference: 'ref', WorkbenchError: 'err', errorText: String },
        'GanttRouteList.jsx': 'route-list',
        'PlanGantt.jsx': { PlanSegmentUI: 'segment-ui' },
        'RunOperationEffort.jsx': { Effort: 'effort', hoursPair: () => 'pair' },
        'TrialAdoptionHistoryState.js': { readTabEntry: () => null, readWriteError: () => null, subscribe: () => () => {} },
        'TrialViewState.js': { useView: () => ({ value: { result_tab: 'delivery' }, change: () => true, reset() {} }), Notice: 'notice' },
        'TrialGantt.jsx': { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) },
        'TrialAdoptionHistory.jsx': 'history',
        'TrialExport.js': {},
        'shared/network/transport.js': {},
        'RunCandidateControls.jsx': { ErrorBox: 'err' },
        'RunDecisionExport.jsx': { Export: 'export' },
        'RunReasons.jsx': { Reasons: 'reasons' },
        'RunDecisionAPI.js': {},
        'BatchContract.js': { label: String },
      }, Intl, Math, Number, Object, Array, Set, Map, JSON });
      for (const name of ['shared/contract/kit.js', 'WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js', 'WorkbenchPlanImpact.jsx', 'PointContract.js', 'PointGanttModel.js', 'SegmentLaneModel.js', 'PlanGanttModel.js', 'RunCandidateModel.js', 'RunDecisionMetrics.jsx', 'RunDecisionDetails.jsx', 'RunBaselineControls.jsx', 'PlanDetailsUI.jsx', 'TrialContract.js', 'TrialControls.jsx', 'TrialResults.jsx']) load(fmtCtx, name);
      const F = mod(fmtCtx, 'WorkbenchFormat.js').default;
      assert.equal(F.magnitude(0.002, { digits: 2 }), '不到 0.01');
      assert.equal(F.magnitude(0.0002, { digits: 3, trim: true }), '不到 0.001');
      assert.equal(F.magnitude(1.5, { digits: 2 }), '1.50');
      assert.equal(F.magnitude(0, { digits: 2 }), '0.00');
      assert.equal(F.magnitude(null, { digits: 2 }), '未知');
      assert.equal(F.directionalDelta(10 / 3600, { digits: 2, positive: '延后', negative: '提前', zero: '持平', unit: ' 小时' }), '延后不到 0.01 小时');
      assert.equal(F.directionalDelta(-10 / 3600, { digits: 2, positive: '延后', negative: '提前', zero: '持平', unit: ' 小时' }), '提前不到 0.01 小时');
      assert.equal(F.directionalDelta(0.5, { digits: 2, positive: '延后', negative: '提前', zero: '持平', unit: ' 小时' }), '延后 0.50 小时');
      assert.equal(F.directionalDelta(0, { digits: 2, positive: '延后', negative: '提前', zero: '持平', unit: ' 小时' }), '持平');
      assert.equal(F.signedDelta(0.002, { digits: 2 }), '+不到 0.01');
      assert.equal(F.signedDelta(-0.002, { digits: 2 }), '-不到 0.01');
      assert.equal(F.signedDelta(0, { digits: 2 }), '0');
      assert.equal(F.signedDelta(null, { digits: 2 }), '未知');
      assert.equal(F.signedDelta(0.00009, { digits: 3, trim: true, compact: true }), '+<0.001');
      assert.equal(F.signedDelta(-0.00009, { digits: 3, trim: true, compact: true }), '−<0.001');
      assert.equal(F.signedDelta(0, { digits: 3, trim: true, compact: true }), '0');
      assert.equal(F.signedDelta(1.5, { digits: 3, trim: true, compact: true }), '+1.5');
      assert.equal(F.signedDelta(-1.5, { digits: 3, trim: true, compact: true }), '-1.5');
      const RCM = mod(fmtCtx, 'RunCandidateModel.js').default;
      assert.deepEqual([0, 0.0001, -0.0001, 1.25].map(RCM.signedChange), ['不变', '增加不到 0.001', '减少不到 0.001', '增加 1.25']);
      const RDD = mod(fmtCtx, 'RunDecisionDetails.jsx');
      assert.deepEqual([null, 0, 0.0001, -0.0001, 1.5].map(v => RDD.delta(v)), ['差值待确认', '持平', '推迟不到 0.001 小时', '提前不到 0.001 小时', '推迟 1.5 小时']);
      const RDM = mod(fmtCtx, 'RunDecisionMetrics.jsx');
      assert.equal(RDM.deltaValueText({ state: 'comparable', value: -0.0003 }, { precision: 1, unit: '%', source: 'archived_resource_calendar' }), '减少不到 0.1 个百分点');
      assert.equal(RDM.deltaValueText({ state: 'different_coverage', value: 0.0001 }, { precision: 3, unit: '小时', source: 'runtime_operation_effort' }), '增加不到 0.001 小时 · 工序计量对象不同');
      // TrialResults.Preparation 的「变化（小时）」列保留微小非零量级、零值与空值口径。
      // 夹具对应 3 道待排工序（A: 准备 1h/加工 1h 保持新安排；B: 准备 0.002h/加工 1h 由其他未安排转入新安排；C: 缺料准备未知/加工 1h），严格满足 preparation_projection.py 守恒与汇总规则。
      const TR = mod(fmtCtx, 'TrialResults.jsx').default;
      const metricBox = (value, totalCount) => ({ value, known_subtotal: value, known_count: totalCount, unknown_count: 0, total_count: totalCount });
      const partialBox = (knownSubtotal, knownCount, unknownCount) => ({
        value: null, known_subtotal: knownSubtotal, known_count: knownCount, unknown_count: unknownCount, total_count: knownCount + unknownCount,
      });
      const coverageChanged = { code: 'preparation_allocation_changed', message: '两侧计入的工序不同，工时按各自范围汇总。' };
      const prepBefore = {
        pending_setup_hours: partialBox(1.002, 2, 1), scheduled_setup_hours: metricBox(1, 1), unplanned_setup_hours: metricBox(0.002, 1), deferred_setup_hours: partialBox(0, 0, 1),
        pending_processing_hours: metricBox(3, 3), scheduled_processing_hours: metricBox(1, 1), unplanned_processing_hours: metricBox(1, 1), deferred_processing_hours: metricBox(1, 1),
      };
      const prepAfter = {
        pending_setup_hours: partialBox(1.002, 2, 1), scheduled_setup_hours: metricBox(1.002, 2), unplanned_setup_hours: metricBox(0, 0), deferred_setup_hours: partialBox(0, 0, 1),
        pending_processing_hours: metricBox(3, 3), scheduled_processing_hours: metricBox(2, 2), unplanned_processing_hours: metricBox(0, 0), deferred_processing_hours: metricBox(1, 1),
      };
      const emptyRole = { count: 0, setup_standard_hours: metricBox(0, 0), processing_standard_hours: metricBox(0, 0) };
      const roles = { retained: emptyRole, execution: emptyRole, completed: emptyRole };
      const prepTree = TR.Preparation({
        onSelect() {},
        data: {
          tasks: [], unplanned_operations: [],
          comparison: {
            preparation_common: {
              before: prepBefore, after: prepAfter, closed_out_operations: [],
              role_totals: { before: roles, after: roles },
              deltas: {
                pending_setup_hours: { value: null, reason: null },
                scheduled_setup_hours: { value: 0.002, reason: coverageChanged },
                unplanned_setup_hours: { value: -0.002, reason: coverageChanged },
                deferred_setup_hours: { value: null, reason: null },
                pending_processing_hours: { value: 0, reason: null },
                scheduled_processing_hours: { value: 1, reason: coverageChanged },
                unplanned_processing_hours: { value: -1, reason: coverageChanged },
                deferred_processing_hours: { value: 0, reason: null },
              },
            },
            changeover_common: {
              before: { count: 0, known_count: 0, unknown_count: 0, changed_machine_count: 0, conflict_count: 0, issues: [], events: [] },
              after: { count: 0, known_count: 0, unknown_count: 0, changed_machine_count: 0, conflict_count: 0, issues: [], events: [] },
            },
          },
        },
      });
      const expandTree = node => !node || typeof node !== 'object' ? node : typeof node.type === 'function' ? expandTree(node.type(node.props)) : { ...node, props: node.props ? { ...node.props, children: [].concat(node.props.children).flat(Infinity).map(expandTree) } : node.props };
      const simpleReact = {
        createElement: (type, props, ...children) => ({ type, props: { ...props, children } }),
        Fragment: 'fragment',
        useState: init => [typeof init === 'function' ? init() : init, () => {}],
        useMemo: fn => fn(), useCallback: fn => fn, useEffect() {}, useLayoutEffect() {},
        useRef: init => ({ current: init }), useReducer: (_, init) => [init, () => {}],
      };
      fmtCtx.React = simpleReact;
      const prepText = textOf(expandTree(prepTree));
      assert(prepText.includes('+不到 0.01') && prepText.includes('-不到 0.01') && prepText.includes('暂无数据'), prepText);
      // RunBaselineControls 原安排变动对亚秒/秒级非零变化保留非零量级，不显示成 0 小时。
      const RBC = mod(fmtCtx, 'RunBaselineControls.jsx');
      const rbMachine = { ref: 'm'.repeat(48), label: 'M1' }, rbOperator = { ref: 'o'.repeat(48), label: 'O1' };
      const rbBaseline = {
        row_ref: 'b'.repeat(48), start: '2026-09-09T08:00:00', end: '2026-09-09T09:00:00', elapsed_hours: 1,
        source: 'internal', machine: rbMachine, operator: rbOperator, supplier: null, occupied_segments: [],
      };
      const rbCandidate = {
        row_ref: 'c'.repeat(48), start: '2026-09-09T08:00:00.360000', end: '2026-09-09T08:59:59.280000', elapsed_hours: 0.9997,
        source: 'internal', machine: rbMachine, operator: rbOperator, supplier: null, occupied_segments: [],
      };
      const rbRow = {
        operation_ref: 'a'.repeat(48), batch_label: 'B1', sequence: 10, process_label: '车削', status: 'matched',
        comparison_available: true, execution_affected: false, candidate: rbCandidate, baseline_segment: rbBaseline,
        execution_at_generation: {
          target_quantity: 10, known_completed_quantity: 0, remaining_quantity: 10, execution_state: 'unreported',
          data_quality: 'incomplete', target_basis: 'batch', first_actual_start: null, confirmed_finish: null,
          unknown_record_count: 0, records_complete: false, quantity_complete: false, completion_basis: null, report_count: 0,
        },
        reasons: [], data_gaps: [],
        delta: { start_hours: 0.0001, end_hours: -0.0002, elapsed_hours: -0.0003, machine_changed: false, operator_changed: false, supplier_changed: false },
      };
      fmtCtx.React = fmtHooks.React;
      fmtHooks.render(() => RBC.Panel({
        state: { enabled: true, busy: false, error: null, result: { warnings: [], data: { generation: { accepted_at: '2026-09-09T08:00:00' }, baseline: { captured_task_count: 1, reason: null }, execution_affected_count: 0, data_gaps: [] } } },
        rows: [rbRow], chosen: { comparison: rbRow, segment: rbBaseline, segIndex: null }, onChoose() {}, workspace: { tasks: [{ row_ref: rbCandidate.row_ref }] },
      }), 'r20-a4-baseline');
      fmtHooks.flush();
      const rbOpened = fmtHooks.render(() => RBC.Panel({
        state: { enabled: true, busy: false, error: null, result: { warnings: [], data: { generation: { accepted_at: '2026-09-09T08:00:00' }, baseline: { captured_task_count: 1, reason: null }, execution_affected_count: 0, data_gaps: [] } } },
        rows: [rbRow], chosen: { comparison: rbRow, segment: rbBaseline, segIndex: null }, onChoose() {}, workspace: { tasks: [{ row_ref: rbCandidate.row_ref }] },
      }), 'r20-a4-baseline');
      fmtCtx.React = simpleReact;
      const rbText = textOf(expandTree(rbOpened));
      assert(rbText.includes('开始 +不到 0.001 小时') && rbText.includes('结束 -不到 0.001 小时') && rbText.includes('起止时长 -不到 0.001 小时'), rbText);
      // PlanDetailsUI 跨度明细折叠标题统一为「安排跨度明细」。
      const PD = mod(fmtCtx, 'PlanDetailsUI.jsx');
      const loadTree = PD.ProjectionTables({
        data: { projections: { delivery_risks: { state: 'available', items: [], summary: {} }, occupancy: { state: 'available', issues: [], resources: [{ resource_ref: 'm'.repeat(48), kind: 'machine', label: 'M1', available_hours: 8, available_occupied_hours: 4, utilization: 0.5, has_overlap: false, available_overlap_hours: 0, arranged_hours: 4, occupied_hours: 4, overlap_hours: 0, outside_available_hours: 0, issues: [] }] }, calendar: { state: 'available', resources: [], windows_complete: true, issues: [] } } },
        prepared: { labels: new Map() }, onBatch() {}, onResource() {}, tab: 'load', onTab() {}, page: 0, onPage() {}, capacitySlice: {},
      });
      const loadText = textOf(expandTree(loadTree));
      assert(loadText.includes('安排跨度明细') && !loadText.includes('预留跨度明细'), loadText);
      fmtHooks.unmount();
    }
    r4Hooks.unmount();
  }
  // Round 3 分片 3：报工与资源选择器资料优先级（权威读取不被复制上一条回退覆盖、真实 sourceReport 刷新立即可见）及补齐锁定态零候选请求。
  {
    const r3Hooks = hooks();
    const r3Scope = r3Hooks.scope;
    const r3React = {
      ...r3Hooks.React,
      Children: { only: c => Array.isArray(c) ? c[0] : c, map: (c, fn) => [].concat(c).map(fn) },
      cloneElement: (el, extra) => ({ ...el, props: { ...el.props, ...extra } }),
    };
    const m120Ref = '1'.repeat(48), m01Ref = '2'.repeat(48), o09Ref = '3'.repeat(48), o01Ref = '4'.repeat(48);
    let machineListCalls = 0, operatorListCalls = 0;
    let machinePage1 = [{ ref: m01Ref, business_code: 'M01', label: '首页车床', status: 'active', fields: {} }];
    let machineSearchM120 = [{ ref: m120Ref, business_code: 'M120', label: '五轴车床', status: 'active', fields: {} }];
    const r3Context = vm.createContext({
      window: {},
      React: r3React,
      AbortController,
      DOMException,
      queueMicrotask,
      setTimeout,
      clearTimeout,
      __wbStubs: {
        'FieldControls.jsx': { Button: 'field-button', ErrorBox: 'field-error', Feedback: 'field-feedback', Modal: 'field-modal' },
        'WorkbenchHandlerMemory.js': { useHint: () => '', useFormMemory: () => ({ open: () => '' }) },
        'WorkbenchGuards.js': { confirmLeave: async () => true },
        'shared/ui/icons.jsx': { WorkbenchIcon: 'wb-icon', TransferIcon: 'transfer-icon' },
        'WorkbenchReferences.jsx': { WorkbenchError: 'workbench-error' },
      },
    });
    withTransport(r3Context, {
      'GET /api/workbench/v1/entities/machine': call => {
        machineListCalls++;
        const entities = call.query.query === 'M120' ? machineSearchM120 : machinePage1;
        return envelope({ entities, page: { number: 1, pages: 2, total: 55, size: 50 } }, { snapshot_ref: 'm'.repeat(32) });
      },
      'GET /api/workbench/v1/entities/operator': () => {
        operatorListCalls++;
        return envelope({
          entities: [{ ref: o01Ref, business_code: 'O01', label: '首页人员', status: 'active', fields: {} }],
          page: { number: 1, pages: 2, total: 55, size: 50 },
        }, { snapshot_ref: 'o'.repeat(32) });
      },
    });
    load(r3Context, 'shared/contract/kit.js');
    load(r3Context, 'resource-contract.js');
    load(r3Context, 'WorkbenchFormat.js');
    load(r3Context, 'shared/session/query.js');
    load(r3Context, 'resource-api.js');
    load(r3Context, 'ResourceControls.jsx');
    load(r3Context, 'FieldContract.js');
    load(r3Context, 'FieldDraftModel.js');
    load(r3Context, 'FieldEditorFields.jsx');
    const R3FieldEditor = load(r3Context, 'FieldEditor.jsx').FieldEditor;
    const dummyNode = { disabled: false, scrollIntoView() {}, querySelector: () => null, focus() {} };
    const mountTree = (node, pathKey = 'root') => {
      if (node === null || node === undefined || typeof node === 'boolean') return node;
      if (Array.isArray(node)) return node.map((child, index) => mountTree(child, pathKey + '[' + index + ']'));
      if (typeof node !== 'object') return node;
      if (typeof node.type === 'function') {
        const key = node.props && node.props.key != null ? String(node.props.key) : '';
        const id = pathKey + ':' + (node.type.name || 'fn') + (key ? '#' + key : '');
        const inst = r3Scope.enter(id);
        const rendered = r3Scope.run(inst, () => node.type(node.props));
        const expanded = mountTree(rendered, id);
        r3Scope.commit(inst);
        return expanded;
      }
      if (node.props && node.props.ref && typeof node.props.ref === 'object') node.props.ref.current = dummyNode;
      const children = node.props && node.props.children !== undefined ? mountTree(node.props.children, pathKey + '/' + String(node.type)) : undefined;
      return { ...node, props: { ...node.props, children } };
    };
    const renderMounted = (el, key = 'editor') => r3Hooks.pass(() => mountTree(el, key));
    const settleMounted = async (elFn, key = 'editor') => {
      let tree;
      for (let i = 0; i < 6; i++) {
        tree = renderMounted(elFn(), key);
        r3Hooks.flush();
        await answered();
      }
      return tree;
    };
    const textOf = node => node === null || node === undefined || typeof node === 'boolean' ? ''
      : Array.isArray(node) ? node.map(textOf).join('')
      : typeof node !== 'object' ? String(node)
      : textOf(node.props ? node.props.children : node.children);
    const r3Cmd = { busy: false, unconfirmed: false, stale: false, phase: 'idle', error: null, clearRejection() {} };
    const r3Basis = { usable: () => true };
    const prevReport = {
      report_ref: 'rep-prev', revision_ref: 'rev-1', report_no: 'R-PREV', recorded_against_task_ref: 'task-r3',
      completed_quantity: 2, actual_start: '2026-09-09T08:00:00', actual_end: '2026-09-09T09:00:00',
      effective_processing_hours: 1,
      actual_machine_ref: m120Ref, actual_machine_business_code: 'M120', actual_machine_label: '车床', actual_machine_recordable_now: true,
      actual_operator_ref: o09Ref, actual_operator_business_code: 'O09', actual_operator_label: '张三', actual_operator_recordable_now: true,
      remark: '旧报工',
      write_context: { write_token: 'tok-r3', capabilities: { create: true, supplement: true, correct: true }, blocked_reasons: [] },
    };
    const r3Task = {
      task_ref: 'task-r3', operation_ref: 'op-r3', plan_ref: 'plan-r3', source: 'internal',
      execution: {
        execution_state: 'partial', closed_out_maintenance: false,
        target_quantity: 10, known_completed_quantity: 2, remaining_quantity: 8, unknown_record_count: 0,
        reports: [prevReport],
        write_context: { write_token: 'tok-r3', capabilities: { create: true, supplement: true, correct: true }, blocked_reasons: [] },
      },
    };
    // 1) 新建报工先搜索读到实时改名 M120 · 五轴车床，再切回首页并点「复制上一条」（旧标签「车床」）：
    //    已读实时名不被回退标签覆盖；从未加载的页外人员 O09 · 张三 正常回退展示且不误标停用。
    const createEl = () => r3Hooks.React.createElement(R3FieldEditor, {
      task: r3Task, record: null, action: 'create', basis: r3Basis, command: r3Cmd,
      retained: null, onDraft() {}, onRefresh() {}, onClose() {},
    });
    let tree = await settleMounted(createEl, 'r3-create');
    find(tree, 'input', props => props['aria-label'] === '搜索实际设备').onChange({ target: { value: 'M120' } });
    tree = renderMounted(createEl(), 'r3-create');
    find(tree, 'input', props => props['aria-label'] === '搜索实际设备').onKeyDown({ key: 'Enter', preventDefault() {} });
    tree = await settleMounted(createEl, 'r3-create');
    assert(textOf(find(tree, 'div', props => props['data-field-path'] === 'relationships.actual_machine_ref')).includes('M120 · 五轴车床'));
    find(tree, 'input', props => props['aria-label'] === '搜索实际设备').onChange({ target: { value: '' } });
    tree = renderMounted(createEl(), 'r3-create');
    find(tree, 'input', props => props['aria-label'] === '搜索实际设备').onKeyDown({ key: 'Enter', preventDefault() {} });
    tree = await settleMounted(createEl, 'r3-create');
    find(tree, 'field-button', props => textOf(props.children) === '复制上一条').onClick();
    tree = await settleMounted(createEl, 'r3-create');
    const createMachineText = textOf(find(tree, 'div', props => props['data-field-path'] === 'relationships.actual_machine_ref'));
    const createOperatorText = textOf(find(tree, 'div', props => props['data-field-path'] === 'relationships.actual_operator_ref'));
    assert(createMachineText.includes('M120 · 五轴车床') && !createMachineText.includes('M120 · 车床') && !createMachineText.includes('停用 / 未确认'),
      '复制上一条不得用旧报工回退标签覆盖 Choice 已读到的实时新名称: ' + createMachineText);
    assert(createOperatorText.includes('O09 · 张三') && !createOperatorText.includes('停用 / 未确认'),
      '页外未加载资源复制后仍正常按回退标签展示且不误标停用: ' + createOperatorText);
    r3Hooks.unmount();

    // 2) 更正报工：候选列表未重读（停在旧名且已知 status=inactive）时，父级真正刷新 sourceReport 立即更新为新名并保留真实停用标记。
    machinePage1 = [{ ref: m120Ref, business_code: 'M120', label: '老车床', status: 'inactive', fields: {} }];
    machineListCalls = 0; operatorListCalls = 0;
    let currentRecord = { ...prevReport, actual_machine_label: '老车床' };
    const correctEl = () => r3Hooks.React.createElement(R3FieldEditor, {
      task: r3Task, record: currentRecord, action: 'correct', basis: r3Basis, command: r3Cmd,
      retained: null, onDraft() {}, onRefresh() {}, onClose() {},
    });
    tree = await settleMounted(correctEl, 'r3-correct');
    let correctMachineText = textOf(find(tree, 'div', props => props['data-field-path'] === 'relationships.actual_machine_ref'));
    assert(correctMachineText.includes('M120 · 老车床（停用 / 未确认）'), correctMachineText);
    const machineCallsBeforeRefresh = machineListCalls;
    currentRecord = { ...currentRecord, revision_ref: 'rev-2', actual_machine_label: '五轴车床' };
    tree = await settleMounted(correctEl, 'r3-correct');
    correctMachineText = textOf(find(tree, 'div', props => props['data-field-path'] === 'relationships.actual_machine_ref'));
    assert.equal(machineListCalls, machineCallsBeforeRefresh, '刷新 sourceReport 时无需重读候选列表');
    assert(correctMachineText.includes('M120 · 五轴车床（停用 / 未确认）') && !correctMachineText.includes('老车床'),
      '真正刷新 sourceReport 立即更新同 ref 新名称并保留已知停用状态: ' + correctMachineText);
    r3Hooks.unmount();

    // 3) 补齐报工（supplement）已填锁定的设备、人员 Choice（disabled: true）挂载后候选请求数为 0，仍正确渲染已选编码与名称。
    machineListCalls = 0; operatorListCalls = 0;
    const filledSupplementRecord = { ...prevReport, actual_machine_label: '精密车床', remark: null };
    const supplementLockedEl = () => r3Hooks.React.createElement(R3FieldEditor, {
      task: r3Task, record: filledSupplementRecord, action: 'supplement', basis: r3Basis, command: r3Cmd,
      retained: null, onDraft() {}, onRefresh() {}, onClose() {},
    });
    tree = await settleMounted(supplementLockedEl, 'r3-supp-locked');
    assert.deepEqual([machineListCalls, operatorListCalls], [0, 0], '补齐报工已填锁定的设备与人员选择器必须发起 0 次候选请求');
    const lockedMachineField = find(tree, 'div', props => props['data-field-path'] === 'relationships.actual_machine_ref');
    const lockedOperatorField = find(tree, 'div', props => props['data-field-path'] === 'relationships.actual_operator_ref');
    const lockedMachineSelect = find({ props: lockedMachineField }, 'select');
    const lockedOperatorSelect = find({ props: lockedOperatorField }, 'select');
    assert.equal(lockedMachineSelect.disabled, true);
    assert.equal(lockedMachineSelect.value, m120Ref);
    assert(textOf(lockedMachineSelect).includes('M120 · 精密车床'), textOf(lockedMachineSelect));
    assert.equal(lockedOperatorSelect.disabled, true);
    assert.equal(lockedOperatorSelect.value, o09Ref);
    assert(textOf(lockedOperatorSelect).includes('O09 · 张三'), textOf(lockedOperatorSelect));
    r3Hooks.unmount();

    // 4) 补齐报工仅设备已填锁定、人员为空可编辑时：设备 0 请求，人员照常发 1 次候选请求。
    machineListCalls = 0; operatorListCalls = 0;
    const partialSupplementRecord = {
      ...filledSupplementRecord,
      actual_operator_ref: null, actual_operator_business_code: null, actual_operator_label: null,
    };
    const supplementPartialEl = () => r3Hooks.React.createElement(R3FieldEditor, {
      task: r3Task, record: partialSupplementRecord, action: 'supplement', basis: r3Basis, command: r3Cmd,
      retained: null, onDraft() {}, onRefresh() {}, onClose() {},
    });
    tree = await settleMounted(supplementPartialEl, 'r3-supp-partial');
    assert.deepEqual([machineListCalls, operatorListCalls], [0, 1], '补齐报工仅对未锁定的空资源字段发起候选请求');
    assert(textOf(find(tree, 'div', props => props['data-field-path'] === 'relationships.actual_operator_ref')).includes('O01 · 首页人员'));
    r3Hooks.unmount();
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
