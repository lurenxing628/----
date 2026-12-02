'use strict';
// Pure-node contract for WorkbenchGuards: locking comes only from entries that declare it, and a prompt
// whose protected entries disappear closes itself instead of leaving an empty dialog behind.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { compile } = require('../scripts/workbench/compile.cjs');
const root = path.resolve(__dirname, '..');
const listeners = {};
const context = vm.createContext({
  window: {
    addEventListener: (name, listener) => { (listeners[name] = listeners[name] || []).push(listener); },
    removeEventListener: (name, listener) => { listeners[name] = (listeners[name] || []).filter(value => value !== listener); },
    setTimeout,
  },
  React: { useId: () => ':r0:', useRef: () => ({ current: null }), useLayoutEffect: () => {} },
});
const guardsPath = path.join(root, 'frontend/workbench/app/WorkbenchGuards.js');
const guardsCode = compile({
  sources: [{ path: 'WorkbenchGuards.js', code: fs.readFileSync(guardsPath, 'utf8') }],
  check_combined: false,
}).outputs[0].code;
vm.runInContext(guardsCode, context, { filename: guardsPath });
const G = context.__wbRuntime.getModule('WorkbenchGuards.js');
const settled = promise => Promise.race([promise.then(value => ({ settled: true, value })),
  new Promise(resolve => setTimeout(() => resolve({ settled: false }), 20))]);

(async () => {
  const offA = G.register({ owner: 'A', dirty: true, message: 'A 未保存' });
  // A host receives the prompt and the caller gets the answer.
  const prompts = [];
  const unsubscribe = G.subscribe(prompt => prompts.push(prompt));
  const leaveA = G.confirmLeave();
  // Arrays cross the vm realm boundary, so compare by content rather than by prototype identity.
  const messages = () => JSON.stringify(G.getPrompt().messages);
  assert.equal(messages(), JSON.stringify(['A 未保存']));
  G.resolvePrompt(G.getPrompt().id, true);
  assert.equal(await leaveA, true);
  assert.equal(G.getPrompt(), null);
  offA();
  // The editor unmounts while its prompt is open: nothing is left to protect, so the prompt closes and leaving proceeds.
  const offB = G.register({ owner: 'B', dirty: true, message: 'B 未保存' });
  const leaveB = G.confirmLeave({ owner: 'B' });
  assert.equal(messages(), JSON.stringify(['B 未保存']));
  offB();
  assert.deepEqual(await settled(leaveB), { settled: true, value: true });
  assert.equal(G.getPrompt(), null);
  assert.equal(prompts[prompts.length - 1], null, 'host must be told the prompt is gone');
  // A clean entry never prompts: unsaved draft state is expressed through dirty only.
  const offD = G.register({ owner: 'D', dirty: false, message: 'D' });
  assert.equal(await G.confirmLeave(), true);
  assert.equal(G.hasDirty(), false);
  offD();
  // The beforeunload listener is installed once and removed when nothing is dirty.
  const offE = G.register({ owner: 'E', dirty: true, message: 'E' });
  const offF = G.register({ owner: 'F', dirty: true, message: 'F' });
  assert.equal((listeners.beforeunload || []).length, 1);
  offE(); offF();
  assert.equal((listeners.beforeunload || []).length, 0);
  unsubscribe();
  assert.equal(G.hasDirty(), false);
  process.stdout.write('WorkbenchGuards contracts passed.\n');
})().catch(error => { console.error(error); process.exit(1); });
