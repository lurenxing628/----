'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { compile } = require('../scripts/workbench/compile.cjs');
const { memoryStorage } = require('./_support/memory_storage.cjs');
const { createHookHost } = require('./_support/hook_host.cjs');
const appDir = path.join(__dirname, '../frontend/workbench/app');

// TrialViewState viewing preferences: merges stored patch once, publishes defaults on reset, and reports write/clear/corrupt errors.
{
  const counters = { reads: 0, parses: 0 };
  const reset = () => { counters.reads = 0; counters.parses = 0; };
  const viewStorage = () => {
    const s = memoryStorage();
    s.onAccess = (method, _key, phase) => { if (method === 'getItem' && phase === 'before') counters.reads++; };
    return s;
  };
  const baseParse = JSON.parse;
  const hookedJSON = { stringify: JSON.stringify, parse(text, reviver) { counters.parses++; return baseParse(text, reviver); } };
  const events = new Map();
  const win = {
    addEventListener(name, fn) { if (!events.has(name)) events.set(name, []); events.get(name).push(fn); },
    removeEventListener(name, fn) { if (events.has(name)) events.set(name, events.get(name).filter(item => item !== fn)); },
    dispatchEvent(event) { (events.get(event.type) || []).forEach(fn => fn(event)); },
  };
  const hookHost = createHookHost();
  const mkHooks = () => {
    const scope = hookHost.scope();
    return {
      render: fn => scope.render('root', fn),
      flush: scope.flush,
      unmount: scope.unmount,
    };
  };
  const viewSources = ['shared/contract/kit.js', 'TrialViewState.js'].map(name => ({
    path: name,
    code: fs.readFileSync(path.join(appDir, name), 'utf8'),
  }));
  const viewOutputs = compile({ sources: viewSources, check_combined: false }).outputs;
  const viewCtx = vm.createContext({
    window: win,
    localStorage: viewStorage(),
    JSON: hookedJSON,
    CustomEvent: class CustomEvent { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } },
    React: hookHost.hooks,
  });
  win.localStorage = viewCtx.localStorage;
  viewOutputs.forEach(out => vm.runInContext(out.code, viewCtx, { filename: path.join(appDir, out.path) }));
  const V = viewCtx.__wbRuntime.getModule('TrialViewState.js').default;
  assert.equal(V.read, undefined); assert.equal(V.write, undefined); assert.equal(V.clear, undefined);
  const ref = n => n.toString(16).padStart(48, '0');
  // 偏好的存储键与默认值不对外导出：默认值取首挂读到的值，存储键取第一次成功写入落下的那一把。
  const data = { draft_ref: ref(12), scope: {} };
  let prefKey = null;
  const storedPrefs = () => {
    const raw = viewCtx.localStorage.data.get(prefKey);
    return raw === undefined ? null : baseParse(raw).preferences;
  };
  const first = mkHooks(), peer = mkHooks();
  let firstResets = 0, peerResets = 0;
  // 双宿主初挂同一记录：各自只在 useState 初始化读 1 次，总读取次数为 2 次（不再初挂双读 4 次）。
  reset();
  let view = first.render(() => V.useView(data, () => { firstResets++; })); first.flush();
  let peerView = peer.render(() => V.useView(data, () => { peerResets++; })); peer.flush();
  assert.equal(counters.reads, 2); assert.equal(counters.parses, 0);
  const initial = view.value;
  assert.equal(JSON.stringify(initial), JSON.stringify({ mode: 'machine', baseline: true, only_changed: false, query: '', result_tab: 'delivery' }));
  // 首次写入读取 1 次（空值 0 次 parse），第二次写入读取 1 次并 parse 1 次合并既有键，同页兄弟视图通过内存广播同步不额外读盘。
  reset(); assert.equal(view.change({ query: '零件' }), true); assert.equal(counters.reads, 1); assert.equal(counters.parses, 0);
  assert.equal(viewCtx.localStorage.data.size, 1); [prefKey] = viewCtx.localStorage.data.keys();
  reset(); assert.equal(view.change({ mode: 'operator' }), true); assert.equal(counters.reads, 1); assert.equal(counters.parses, 1);
  assert.equal(storedPrefs().query, '零件'); assert.equal(storedPrefs().mode, 'operator');
  assert.equal(peer.render(() => V.useView(data, () => { peerResets++; })).value.mode, 'operator');
  // 已存记录双宿主初挂：总读取 2 次、总解析 2 次。
  const coldA = mkHooks(), coldB = mkHooks();
  reset();
  coldA.render(() => V.useView(data)); coldA.flush();
  coldB.render(() => V.useView(data)); coldB.flush();
  assert.equal(counters.reads, 2); assert.equal(counters.parses, 2);
  coldA.unmount(); coldB.unmount();
  reset(); assert.equal(view.reset(), true);
  assert.equal(counters.reads, 0); assert.equal(counters.parses, 0);
  assert.equal(firstResets, 1); assert.equal(peerResets, 1);
  assert.equal(JSON.stringify(first.render(() => V.useView(data, () => { firstResets++; })).value), JSON.stringify(initial));
  assert.equal(JSON.stringify(peer.render(() => V.useView(data, () => { peerResets++; })).value), JSON.stringify(initial));
  const quota = Object.assign(new Error('quota'), { name: 'QuotaExceededError' });
  viewCtx.localStorage.failSet = quota; view = first.render(() => V.useView(data, () => { firstResets++; })); assert.equal(view.change({ query: '未保存' }), false);
  view = first.render(() => V.useView(data, () => { firstResets++; })); assert.equal(view.value.query, '未保存'); assert.equal(view.pending, true); assert.equal(view.error.code, 'write_unavailable');
  // 另一视图触发重置时，removeItem 失败必须返回 false 且报 clear_unavailable、不触发任何视图 onReset 或清空 pending；成功后同步清空双视图 pending 与错误。
  viewCtx.localStorage.failRemove = new Error('removeItem unavailable');
  peerView = peer.render(() => V.useView(data, () => { peerResets++; }));
  assert.equal(peerView.reset(), false);
  peerView = peer.render(() => V.useView(data, () => { peerResets++; }));
  assert.equal(peerView.error.code, 'clear_unavailable');
  assert.equal(firstResets, 1); assert.equal(peerResets, 1);
  view = first.render(() => V.useView(data, () => { firstResets++; })); assert.equal(view.pending, true); assert.equal(view.value.query, '未保存');
  viewCtx.localStorage.failRemove = null;
  assert.equal(peerView.reset(), true);
  assert.equal(firstResets, 2); assert.equal(peerResets, 2);
  view = first.render(() => V.useView(data, () => { firstResets++; }));
  assert.equal(view.pending, false); assert.equal(view.value.query, ''); assert.equal(view.error, null);
  // 恢复可写后验证待保存补丁重试写回与 clear / corrupt 契约。
  viewCtx.localStorage.failSet = quota; assert.equal(view.change({ query: '未保存' }), false);
  viewCtx.localStorage.failSet = null; view.reload(); assert.equal(storedPrefs().query, '未保存');
  viewCtx.localStorage.failRemove = new Error('removeItem unavailable'); assert.equal(view.reset(), false);
  view = first.render(() => V.useView(data, () => { firstResets++; })); assert.equal(view.error.code, 'clear_unavailable');
  assert.equal(storedPrefs().query, '未保存'); viewCtx.localStorage.failRemove = null;
  viewCtx.localStorage.data.set(prefKey, '{broken');
  assert.equal(view.change({}), false);
  view = first.render(() => V.useView(data, () => { firstResets++; })); assert.equal(view.error.code, 'corrupt_preferences');
  first.unmount(); peer.unmount();
}
console.log('workbench trial preference contract passed');
