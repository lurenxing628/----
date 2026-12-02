'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { compile } = require('../scripts/workbench/compile.cjs');
const { memoryStorage } = require('./_support/memory_storage.cjs');
const { createHookHost } = require('./_support/hook_host.cjs');
const appDir = path.join(__dirname, '../frontend/workbench/app');
const source = compile({
  sources: [{ path: 'WorkbenchDensity.js', code: fs.readFileSync(path.join(appDir, 'WorkbenchDensity.js'), 'utf8') }],
  check_combined: false,
}).outputs[0].code;
function host(saved = null, denied = false) {
  const events = {}, attributes = {}, storage = memoryStorage(saved === null ? [] : [['aps_density', saved]]);
  storage.onAccess = (_method, key) => assert.equal(key, 'aps_density');
  if (denied) storage.failGet = storage.failSet = new Error('unavailable');
  const context = {
    window: {
      addEventListener(name, callback) { events[name] = callback; },
      removeEventListener(name, callback) { if (events[name] === callback) delete events[name]; }
    },
    document: { documentElement: { setAttribute(name, value) { attributes[name] = value; } } },
    localStorage: storage
  };
  vm.runInNewContext(source, context, { filename: path.join(appDir, 'WorkbenchDensity.js') });
  return { api: context.__wbRuntime.getModule('WorkbenchDensity.js'), storage, attributes, events };
}
const empty = host();
assert.deepEqual(empty.events, {}, 'Module evaluation must not attach global listeners');
assert.deepEqual(empty.attributes, {}, 'Module evaluation must not eagerly read storage');
assert.equal(empty.api.get().density, 'comfortable');
assert.equal(empty.attributes['data-density'], 'comfortable');
const saved = host('compact');
assert.equal(saved.api.get().density, 'compact');
assert.equal(saved.attributes['data-density'], 'compact');
const observed = [], unsubscribe = saved.api.subscribe(value => observed.push(value));
assert.equal(typeof saved.events.storage, 'function');
assert.equal(typeof saved.events.pageshow, 'function');
saved.api.set('comfortable');
assert.equal(saved.storage.data.get('aps_density'), 'comfortable');
assert.equal(observed[0].density, 'comfortable');
unsubscribe();
assert.deepEqual(saved.events, {}, 'Unsubscribing the last listener must remove global listeners');
saved.api.set('compact'); assert.equal(observed.length, 1);
assert.throws(() => saved.api.set('dense'), /只能/);
assert.equal(saved.api.get().density, 'compact');
const invalid = host('dense');
assert.equal(invalid.api.get().density, 'comfortable'); assert.match(invalid.api.get().error, /无效/);
const denied = host(null, true);
assert.match(denied.api.get().error, /无法读取/);
denied.api.set('compact');
assert.equal(denied.attributes['data-density'], 'compact'); assert.match(denied.api.get().error, /未保存/);
const stopDenied = denied.api.subscribe(() => {});
denied.events.pageshow();
assert.equal(denied.api.get().density, 'compact'); assert.match(denied.api.get().error, /无法读取/);
stopDenied();
assert.deepEqual(denied.events, {});
const stopSaved = saved.api.subscribe(() => {});
saved.storage.data.set('aps_density', 'comfortable'); saved.events.storage({ key: 'unrelated' });
assert.equal(saved.api.get().density, 'compact');
saved.events.storage({ key: 'aps_density' }); assert.equal(saved.api.get().density, 'comfortable');
stopSaved();
assert.deepEqual(saved.events, {});
const snapshot = saved.api.get(); snapshot.density = 'compact';
assert.equal(saved.api.get().density, 'comfortable');
const quiet = host('compact'), notices = [], stopQuiet = quiet.api.subscribe(value => notices.push(value));
quiet.events.pageshow(); assert.equal(notices.length, 0, 'pageshow with an unchanged preference must not notify');
quiet.storage.data.set('aps_density', 'comfortable'); quiet.events.pageshow(); assert.equal(notices.length, 1); assert.equal(notices[0].density, 'comfortable');
stopQuiet();
assert.deepEqual(quiet.events, {});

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
  const ref = n => n.toString(16).padStart(48, '0');
  const data = { draft_ref: ref(12), scope: {} }, viewTarget = V.identity(data), initial = V.defaults(data);
  reset(); const preference = V.write(viewTarget, initial, { query: '零件' }); assert.equal(counters.reads, 1); assert.equal(counters.parses, 0);
  reset(); V.write(viewTarget, initial, { mode: 'operator' }); assert.equal(counters.reads, 1); assert.equal(counters.parses, 1);
  assert.equal(V.read(viewTarget).query, preference.query); assert.equal(V.read(viewTarget).mode, 'operator');
  const first = mkHooks(), peer = mkHooks(); let view = first.render(() => V.useView(data)); first.flush();
  peer.render(() => V.useView(data)); peer.flush(); reset(); view.reset();
  assert.equal(counters.reads, 0); assert.equal(counters.parses, 0);
  assert.equal(JSON.stringify(first.render(() => V.useView(data)).value), JSON.stringify(initial));
  assert.equal(JSON.stringify(peer.render(() => V.useView(data)).value), JSON.stringify(initial));
  const quota = Object.assign(new Error('quota'), { name: 'QuotaExceededError' });
  viewCtx.localStorage.failSet = quota; view = first.render(() => V.useView(data)); assert.equal(view.change({ query: '未保存' }), false);
  view = first.render(() => V.useView(data)); assert.equal(view.value.query, '未保存'); assert.equal(view.pending, true); assert.equal(view.error.code, 'write_unavailable');
  viewCtx.localStorage.failSet = null; view.reload(); assert.equal(V.read(viewTarget).query, '未保存');
  viewCtx.localStorage.failRemove = new Error('removeItem unavailable'); assert.throws(() => V.clear(viewTarget), error => error.code === 'clear_unavailable');
  assert.equal(V.read(viewTarget).query, '未保存'); viewCtx.localStorage.failRemove = null;
  viewCtx.localStorage.data.set(V.key(viewTarget), '{broken'); assert.throws(() => V.write(viewTarget, initial, {}), error => error.code === 'corrupt_preferences');
  first.unmount(); peer.unmount();
}
console.log('workbench density preference contract passed');
