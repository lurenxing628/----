'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const { routeFetch, envelope, browser, loadTransport } = require('./route_fetch.cjs');
const app = path.resolve(__dirname, '../../frontend/workbench/app'), window = {};
// Only the network answer is stubbed: reads run through the real DashboardAnalysisAPI, transport and validators.
let answer = () => { throw new Error('Unexpected request'); };
const network = routeFetch({
  'GET /api/workbench/v1/dashboard/analysis': call => answer(call),
});
const context = vm.createContext({ window }); browser(context, network);
loadTransport(context);
const compiled = compile({
  sources: ['DashboardContract.js', 'DashboardAnalysisAPI.js'].map(name => ({
    path: name,
    code: fs.readFileSync(path.join(app, name), 'utf8'),
  })),
  check_combined: false,
});
for (const out of compiled.outputs) vm.runInContext(out.code, context, { filename: out.path });
const A = context.__wbRuntime.getModule('DashboardAnalysisAPI.js'), ref = n => String(n).padStart(48, '0');
const planRef = ref(1), resourceRef = ref(2), snapshot = 'snapshot_'.padEnd(32, 'a');
const start = '2026-10-17T08:00:00';
async function transport() {
  network.calls.length = 0;
  const calls = network.calls;
  answer = call => envelope({}, { snapshot_ref: call.query.snapshot_ref || snapshot, as_of: start });
  const query = { section: 'resource_days', page: 2, size: 1, snapshot_ref: snapshot, resource_ref: resourceRef };
  await A.read(planRef, new AbortController().signal, query);
  const url = calls[0].url;
  assert.equal(url.pathname, '/api/workbench/v1/dashboard/analysis'); assert.equal(url.searchParams.get('plan_ref'), planRef);
  for (const [key, value] of Object.entries(query)) assert.equal(url.searchParams.get(key), String(value));
  assert.equal(calls[0].method, 'GET');
  await A.read(planRef, undefined, { section: 'delivery', page: 1, size: 20 }); assert.equal(calls[1].url.searchParams.get('section'), 'delivery');
  await A.read(planRef, undefined, { section: 'timeline', page: 1, size: 20, locate_batch_ref: ref(5) });
  assert.equal(calls[2].url.searchParams.get('locate_batch_ref'), ref(5));
  const before = calls.length;
  for (const invalid of [{}, { section: 'unknown', page: 1, size: 20 }, { section: 'delivery', page: 0, size: 20 },
    { section: 'delivery', page: 1, size: 101 }, { section: 'delivery', page: 1, size: 20, extra: true },
    { section: 'delivery', page: 1, size: 20, snapshot_ref: 'stale' }, { section: 'resource_days', page: 1, size: 20 },
    { section: 'delivery', page: 1, size: 20, resource_ref: resourceRef },
    { section: 'delivery', page: 1, size: 20, locate_batch_ref: ref(5) },
    { section: 'timeline', page: 1, size: 20, locate_batch_ref: 'invalid' }])
    await assert.rejects(() => A.read(planRef, undefined, invalid));
  assert.equal(calls.length, before, '无效分页与资源范围在发送请求前拒绝');
}
(async () => { await transport(); console.log('Dashboard analysis pagination, section and snapshot contracts passed.'); })()
  .catch(error => { console.error(error); process.exitCode = 1; });
