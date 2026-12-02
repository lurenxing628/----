'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const root = path.resolve(__dirname, '../..');
const files = ['resource-contract.js', 'shared/network/transport.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'FieldContract.js', 'RunGenerationContract.js', 'PointContract.js', 'PointGanttModel.js', 'GanttGraph.js', 'PlanContract.js', 'PlanAPI.js', 'PlanGanttModel.js'];
const compiledOutputs = compile({
  sources: files.map(name => ({ path: name, code: fs.readFileSync(path.join(root, 'frontend/workbench/app', name), 'utf8') })),
}).outputs;
// stdin 由 tests/workbench/plan_transport_support.py 的 run_probe 提供，成功形状全部来自后端真实投影：
// fixtures 逐个走真实计划读取链；boundary 是后端导出的真实信封，传输边界自检只在它们之上手写非法输入。
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const P = 'a'.repeat(48), OTHER = 'b'.repeat(48);
const START = '2026-09-09T22:30:00', END = '2026-09-10T06:30:00';
const origin = 'http://127.0.0.1:8080', endpoint = origin + '/api/workbench/v1/plans';
const cases = [], calls = [];
const clone = value => JSON.parse(JSON.stringify(value));
const real = name => clone(input.boundary[name]);
function response(payload, status = 200, type = 'application/json') {
  return new Response(JSON.stringify(payload), {status, headers: {'Content-Type': type}});
}
function runtime(fetcher, timeout = 20000) {
  let timers = 0; const listeners = new Set();
  const context = vm.createContext({URL, URLSearchParams, AbortController, DOMException, FormData, Blob, location: {origin, href: origin + '/workbench'},
    sessionStorage: {getItem() { assert.fail('GET must not read pending writes'); }, setItem() { assert.fail('GET must not write storage'); }, removeItem() { assert.fail('GET must not clear storage'); }},
    fetch: async (url, options) => {
      calls.push(url); assert.equal(options.method, 'GET'); assert.equal(options.body, undefined);
      const format = new URL(url).searchParams.get('format');
      assert.equal(options.headers.Accept, new URL(url).pathname.endsWith('/export') ? (format === 'csv' ? 'text/csv' : 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet') + ',application/json' : 'application/json');
      assert.equal(options.credentials, 'same-origin');
      assert.equal(options.redirect, 'error'); assert.equal(options.cache, 'no-store');
      assert.equal(new URL(url).origin, origin); return fetcher(url, options);
    }, setTimeout: (fn, delay) => { assert.equal(delay, 20000); timers++; return setTimeout(fn, timeout); },
    clearTimeout: timer => { timers--; clearTimeout(timer); }});
  context.window = context;
  for (const out of compiledOutputs) vm.runInContext(out.code, context, {filename: out.path});
  const getMod = rel => context.__wbRuntime.getModule(rel);
  return {api: getMod('PlanAPI.js').default || getMod('PlanAPI.js'), C: getMod('PlanContract.js'), T: getMod('shared/network/transport.js'), M: getMod('PlanGanttModel.js'),
    idle: () => assert.equal(timers, 0),
    signal(controller) {
      return {get aborted() { return controller.signal.aborted; },
        addEventListener(type, listener, options) { listeners.add(listener); controller.signal.addEventListener(type, listener, options); },
        removeEventListener(type, listener) { listeners.delete(listener); controller.signal.removeEventListener(type, listener); }};
    }, detached: () => assert.equal(listeners.size, 0)};
}
async function check(name, action) { await action(); cases.push(name); }
const rejected = error => error && !('committed' in error) && typeof error.message === 'string' && error.message.length > 0;
function aborting(signal) {
  return new Promise((resolve, reject) => {
    const abort = () => { const error = new Error('aborted'); error.name = 'AbortError'; reject(error); };
    if (signal.aborted) abort(); else signal.addEventListener('abort', abort, {once: true});
  });
}
async function requests() {
  const more = real('catalog_more'), last = real('catalog_last'), ws = real('workspace'), REF = ws.data.plan.plan_ref;
  const normal = runtime(async url => { assert.equal(url, endpoint + '?collection=history&size=20'); return response(more); });
  await check('catalog exact default path and GET', async () => { assert.deepEqual(await normal.api.catalog(), more); normal.idle(); });
  await check('read-only public surface', () => assert.deepEqual(Object.keys(normal.api).sort(), ['baseline', 'capacity', 'catalog', 'completeTasks', 'export', 'ganttGraph', 'workspace']));
  const opaque = ' cursor:/+?&= % unicode \u6d4b\u8bd5 ';
  await check('opaque cursor and snapshot query escaping', async () => {
    const scope = {collection: 'history', size: 1, cursor: opaque, snapshot_ref: last.meta.snapshot_ref};
    const client = runtime(async url => { assert.equal(url, endpoint + '?' + new URLSearchParams(scope)); return response(last); });
    assert.deepEqual(await client.api.catalog(scope), last); client.idle();
  });
  await check('workspace exact path and unbounded scope', async () => {
    const client = runtime(async url => { assert.equal(url, endpoint + '/' + REF + '/workspace'); return response(ws); });
    assert.deepEqual(await client.api.workspace(REF), ws); client.idle();
  });
  await check('completeTasks fetches remaining task pages with snapshot_ref and merges', async () => {
    // 首包（/workspace）只有 tasks_complete/task_count、没有 page；续页按 /tasks 返回的 page.has_more 读到最后一页。
    const partial = clone(ws);
    const seedTask = clone(partial.data.tasks[0]);
    const taskAt = n => ({ ...seedTask, task_ref: n.toString(16).padStart(48, '0') });
    const firstTasks = Array.from({ length: 5000 }, (_, i) => taskAt(i + 1));
    const page2Tasks = Array.from({ length: 5000 }, (_, i) => taskAt(i + 5001));
    const page3Task = taskAt(10001);
    partial.data.tasks_complete = false;
    partial.data.task_count = 10001;
    partial.data.tasks = firstTasks;
    assert.equal('page' in partial.data, false);
    const expectedPages = [
      { page: '2', tasks: page2Tasks, has_more: true },
      { page: '3', tasks: [page3Task], has_more: false },
    ];
    const client = runtime(async url => {
      const next = expectedPages.shift();
      assert.ok(next, 'Unexpected extra /tasks page request');
      assert.equal(url, endpoint + '/' + REF + '/tasks?' + new URLSearchParams({
        range_start: START, range_end: END, snapshot_ref: partial.meta.snapshot_ref, page: next.page, size: '5000',
      }));
      return response({ ...clone(ws), data: { tasks: next.tasks, task_count: 10001, tasks_complete: false,
        page: { number: Number(next.page), size: 5000, total: 10001, pages: 3, has_more: next.has_more } } });
    });
    const completed = await client.api.completeTasks(partial, { range_start: START, range_end: END });
    assert.equal(expectedPages.length, 0);
    assert.equal(completed.data.tasks_complete, true);
    assert.equal(completed.data.tasks.length, 10001);
    assert.deepEqual(completed.data.tasks[0], firstTasks[0]);
    assert.deepEqual(completed.data.tasks[5000], page2Tasks[0]);
    assert.deepEqual(completed.data.tasks[10000], page3Task);
    assert.equal(partial.data.tasks.length, firstTasks.length);
    client.idle();
  });
  await check('baseline exact path, default pagination, and first-page immutability', async () => {
    const base = real('baseline'), snapshot = {snapshot_ref: ws.meta.snapshot_ref}, combined = clone(base);
    delete combined.data.page;
    const client = runtime(async url => {
      assert.equal(url, endpoint + '/' + REF + '/baseline?' + new URLSearchParams({...snapshot, page: '1', size: '5000'}));
      return response(base);
    });
    const read = await client.api.baseline(REF, snapshot);
    assert.deepEqual(clone(read), combined);
    client.idle();

    const seedItem = clone(base.data.items[0]);
    const itemAt = n => ({ ...seedItem, operation_ref: n.toString(16).padStart(48, '0') });
    const page1Items = Array.from({ length: 5000 }, (_, i) => itemAt(i + 1));
    const page2Item = itemAt(5001);
    const page1Payload = { ...clone(base), data: { ...clone(base.data), item_count: 5001, items_complete: false, items: page1Items, page: { number: 1, size: 5000, total: 5001, pages: 2, has_more: true } } };
    const page2Payload = { ...clone(base), data: { ...clone(base.data), item_count: 5001, items_complete: false, items: [page2Item], page: { number: 2, size: 5000, total: 5001, pages: 2, has_more: false } } };
    let seenFirstEnvelope = null, seenFirstSnapshot = null, pageNo = 0;
    const pagedClient = runtime(async url => {
      pageNo += 1;
      assert.equal(url, endpoint + '/' + REF + '/baseline?' + new URLSearchParams({...snapshot, page: String(pageNo), size: '5000'}));
      return response(pageNo === 1 ? page1Payload : page2Payload);
    });
    const rawRead = pagedClient.T.read;
    pagedClient.T.read = async (...args) => {
      const env = await rawRead(...args);
      if (!seenFirstEnvelope) { seenFirstEnvelope = env; seenFirstSnapshot = JSON.stringify(env); }
      return env;
    };
    const mergedBaseline = await pagedClient.api.baseline(REF, snapshot);
    assert.equal(pageNo, 2);
    assert.equal(mergedBaseline.data.items.length, 5001);
    assert.equal('page' in mergedBaseline.data, false);
    assert.deepEqual(mergedBaseline.data.items[5000], page2Item);
    assert.equal(JSON.stringify(seenFirstEnvelope), seenFirstSnapshot, 'First-page baseline envelope returned by transport must not be mutated');
    pagedClient.idle();
  });
  const noRequest = runtime(() => assert.fail('Invalid scope must be rejected before transport'));
  const beforeInvalid = calls.length;
  for (const scope of [null, [], 'history',
    {collection: 'all'}, {collection: 'scenario'}, {collection: undefined}, {size: null}, {size: '20'}, {size: 0}, {size: 51}, {size: 1.5},
    {page: 1}, {before_version: 2}, {after_scenario_id: 'x'}, {range_start: START}, {query: ''}, {source: 'demo'}, {filters: {}}, {cursor: ''}, {cursor: null},
    {cursor: 123}, {snapshot_ref: ''}, {snapshot_ref: undefined}]) {
    await check('catalog invalid scope ' + cases.length, () => assert.rejects(noRequest.api.catalog(scope), rejected));
  }
  const token = ws.meta.snapshot_ref;
  for (const value of [null, undefined, 3, P.toUpperCase(), 'a'.repeat(47), 'a'.repeat(49), '../plans', P + '?x=1', P + '/workspace']) {
    await check('invalid plan ref ' + cases.length, () => assert.rejects(noRequest.api.workspace(value), rejected));
    await check('invalid baseline plan ref ' + cases.length, () => assert.rejects(noRequest.api.baseline(value, {snapshot_ref: token}), rejected));
  }
  for (const scope of [null, [], {}, {page: 1}, {snapshot_ref: ''}, {snapshot_ref: null}, {snapshot_ref: token, page: 0}, {snapshot_ref: token, page: 2},
    {snapshot_ref: token, page: '1'}, {snapshot_ref: token, page: 1.5}, {snapshot_ref: token, size: 0}, {snapshot_ref: token, size: 5001},
    {snapshot_ref: token, size: '5000'}, {snapshot_ref: token, range_start: START}, {snapshot_ref: token, range_end: END},
    {snapshot_ref: token, range_start: END, range_end: START}, {snapshot_ref: token, cursor: 'x'}]) {
    await check('baseline invalid scope ' + cases.length, () => assert.rejects(noRequest.api.baseline(P, scope), rejected));
  }
  for (const scope of [null, [], {range_start: START}, {range_end: END}, {range_start: null, range_end: null},
    {range_start: END, range_end: START}, {range_start: START, range_end: START}, {plan_ref: OTHER}, {cursor: 'x'}, {baseline_ref: P}, {resource_ref: P},
    {scenario_id: 'private'}, {snapshot_ref: ''}, {range_start: '2026-02-30T00:00:00', range_end: END},
    ...['2026-09-09', START + 'Z', START + '+08:00', '2026-09-09T24:00:00', '2026-09-09T22:60:00', '2026-09-09T22:30:60',
      '0000-01-01T00:00:00', '1900-02-29T00:00:00'].map(value => ({range_start: value, range_end: END}))]) {
    await check('workspace invalid scope ' + cases.length, () => assert.rejects(noRequest.api.workspace(P, scope), rejected));
  }
  await check('invalid inputs issue zero network calls', () => assert.equal(calls.length, beforeInvalid));
  await check('caller mutation cannot change in-flight scope', async () => {
    let finish, capturedUrl; const client = runtime(url => new Promise(resolve => { capturedUrl = url; finish = resolve; }));
    const scope = {size: 20}, pending = client.api.catalog(scope); scope.size = 1;
    assert.equal(Number(new URL(capturedUrl).searchParams.get('size')), 20);
    finish(response(more));
    assert.deepEqual(await pending, more); client.idle();
  });
}
async function contracts() {
  const {C, M} = runtime(() => assert.fail('Contract checks do not fetch'));
  const REF = input.boundary.workspace.data.plan.plan_ref;
  for (const [kind, name] of [['catalog', 'catalog_more'], ['workspace', 'workspace']]) {
    // The envelope is validated once, in APSWorkbenchTransport; read it through the real API path.
    for (const mutate of [p => { p.meta.source = 'demo'; }, p => { p.meta.snapshot_ref = ''; }, p => { p.meta.request_ref = ''; },
      p => { p.meta.as_of = '2026-02-30T00:00:00'; }, p => { p.meta.time_basis = 'UTC'; }, p => { p.schema_version = 2; },
      p => { p.warnings = null; }, p => { p.ok = false; }, p => { p.data = []; }, p => { p.meta.seek = 3; }, p => { p.extra = 'private'; }]) {
      await check(kind + ' malformed envelope ' + cases.length, async () => {
        const p = real(name); mutate(p); const client = runtime(async () => response(p));
        await assert.rejects(kind === 'catalog' ? client.api.catalog() : client.api.workspace(REF), rejected); client.idle();
      });
    }
  }
  await check('local leap day avoids Date timezone normalization', () => {
    const range_start = '2000-02-29T23:00:00';
    assert.equal(C.workspaceScope(P, {range_start, range_end: END}).range_start, range_start);
  });
  await check('baseline items stay bound to the workspace tasks', () => {
    const data = real('workspace').data, items = real('baseline').data.items, facts = M.prepareTasks(data);
    const {comparisons} = M.prepareBaseline(data, facts, items), bound = items.filter(item => item.after_in_scope);
    assert.ok(bound.length > 0, 'The real baseline compares tasks that are still in scope');
    for (const item of bound) assert.strictEqual(comparisons.get(item.operation_ref).after, facts.taskIndex.get(item.after.task_ref).task);
  });
}
async function failures() {
  for (const [status, code] of [[404, 'entity_not_found'], [409, 'snapshot_stale'], [413, 'query_too_large'], [500, 'storage_failure']]) {
    await check('server failure preserved ' + code, async () => {
      const ref = 'f'.repeat(32);
      const payload = {ok: false, committed: false, error: {code, message: code + ' visible', fields: [], retryable: status >= 500, request_ref: ref}};
      const client = runtime(async () => response(payload, status)); const before = calls.length;
      await assert.rejects(client.api.workspace(P), error => rejected(error) && error.code === code && error.status === status && error.requestRef === ref);
      assert.equal(calls.length, before + 1); client.idle();
    });
  }
  for (const fetcher of [async () => { throw new TypeError('offline'); }, async () => response({}, 200, 'text/html'),
    async () => new Response('{bad json', {status: 200, headers: {'Content-Type': 'application/json'}}), async () => response({ok: false}, 500),
    async () => response({ok: true, schema_version: 1, data: {}}), async () => response(real('catalog_more'), 503)]) {
    await check('transport malformed or offline ' + cases.length, async () => { const client = runtime(fetcher); const before = calls.length;
      await assert.rejects(client.api.catalog(), rejected); assert.equal(calls.length, before + 1); client.idle(); });
  }
  const cancelWs = real('workspace');
  const cancelPartialWs = clone(cancelWs);
  const cancelSeedTask = clone(cancelPartialWs.data.tasks[0]);
  cancelPartialWs.data.tasks = Array.from({ length: 5000 }, (_, i) => ({ ...cancelSeedTask, task_ref: (i + 1).toString(16).padStart(48, '0') }));
  cancelPartialWs.data.tasks_complete = false;
  cancelPartialWs.data.task_count = 5001;
  for (const method of ['catalog', 'workspace', 'completeTasks', 'ganttGraph', 'capacity', 'baseline']) {
    await check('cancel in flight and already cancelled ' + method, async () => {
      const client = runtime(async (_, options) => aborting(options.signal)), controller = new AbortController(), signal = client.signal(controller);
      const read = () => method === 'catalog' ? client.api.catalog({}, signal)
        : method === 'workspace' ? client.api.workspace(P, {}, signal)
        : method === 'completeTasks' ? client.api.completeTasks(cancelPartialWs, {}, signal)
        : client.api[method](P, {snapshot_ref: 's'.repeat(32)}, signal);
      const cancelled = error => error.name === 'AbortError';
      const pending = read(); controller.abort(); await assert.rejects(pending, cancelled); client.idle(); client.detached();
      await assert.rejects(read(), cancelled); client.idle(); client.detached();
    });
  }
  for (const fetcher of [async (_, options) => aborting(options.signal), async (_, options) => ({ok: true, status: 200, headers: new Headers({'Content-Type': 'application/json'}), json: () => aborting(options.signal), text: () => aborting(options.signal)})]) {
    await check('bounded timeout including body read ' + cases.length, async () => { const client = runtime(fetcher, 5);
      await assert.rejects(client.api.catalog(), error => rejected(error) && /超时/.test(error.message)); client.idle(); });
  }
}
// 后端真实投影逐个走真实读取链：首个请求带上 Python 读取时用的全部参数；pages 是后续分页的真实应答，必须被读完。
async function backendFixtures() {
  const leaves = {catalog: '', workspace: '/workspace', baseline: '/baseline', gantt_graph: '/gantt-graph', capacity: '/capacity', export: '/export'};
  const follow = {workspace: '/tasks', baseline: '/baseline'};
  for (const fixture of input.fixtures) {
    await check('backend DTO ' + fixture.name, async () => {
      const base = '/api/workbench/v1/plans' + (fixture.kind === 'catalog' ? '' : '/' + fixture.plan_ref);
      const replies = [{path: base + leaves[fixture.kind], scope: fixture.scope, payload: fixture.payload},
        ...(fixture.pages || []).map(payload => ({path: base + follow[fixture.kind], scope: {}, payload}))];
      const client = runtime(async url => {
        const target = new URL(url), reply = replies.shift();
        assert.ok(reply, 'Unexpected extra read ' + target.pathname);
        assert.equal(target.pathname, reply.path);
        for (const [key, value] of Object.entries(reply.scope)) assert.equal(target.searchParams.get(key), String(value));
        return fixture.kind === 'export' ? new Response(Buffer.from(fixture.body, 'base64'), {status: 200, headers: fixture.headers})
          : response(clone(reply.payload));
      });
      const reads = {
        catalog: () => client.api.catalog(fixture.scope),
        workspace: () => client.api.workspace(fixture.plan_ref, fixture.scope),
        export: () => client.api.export(fixture.plan_ref, fixture.scope),
        baseline: () => client.api.baseline(fixture.plan_ref, fixture.scope),
        gantt_graph: () => client.api.ganttGraph(fixture.plan_ref, fixture.scope),
        capacity: () => client.api.capacity(fixture.plan_ref, fixture.scope)
      };
      if (fixture.kind === 'export') {
        const file = await reads.export();
        assert.deepEqual([...new Uint8Array(await file.blob.arrayBuffer())], [...Buffer.from(fixture.body, 'base64')]);
        assert.equal(file.filename, fixture.filename);
      } else assert.deepEqual(clone(await reads[fixture.kind]()), fixture.expected || fixture.payload);
      assert.equal(replies.length, 0, 'Every real follow-up page was read');
      client.idle();
    });
  }
}
async function exports() {
  const scope = {format: 'csv', snapshot_ref: 'snapshot + ? /', range_start: START, range_end: END};
  const noRequest = runtime(() => assert.fail('Invalid export must not fetch'));
  for (const invalid of [undefined, null, {}, {format: 'csv'}, {format: 'CSV', snapshot_ref: 'x'},
    {...scope, extra: true}, {...scope, snapshot_ref: ''}, {...scope, range_end: START}]) {
    await check('invalid export scope ' + cases.length, () => assert.rejects(noRequest.api.export(P, invalid), rejected));
  }
  for (const type of ['text/html', 'application/json', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet']) {
    await check('export wrong bytes or JSON success ' + type, async () => {
      const client = runtime(async () => response(real('workspace'), 200, type));
      await assert.rejects(client.api.export(P, scope), rejected); client.idle();
    });
  }
  await check('export stale does not retry or refresh snapshot', async () => {
    const payload = {ok: false, committed: false, error: {code: 'snapshot_stale', message: 'Stale', fields: [], retryable: false, request_ref: 'f'.repeat(32)}};
    const client = runtime(async () => response(payload, 409)), before = calls.length;
    await assert.rejects(client.api.export(P, scope), error => rejected(error) && error.code === 'snapshot_stale');
    assert.equal(calls.length, before + 1); client.idle();
  });
}
async function run() {
  if (input.boundary) { await requests(); await contracts(); await failures(); await exports(); }
  const boundary = cases.length;
  await backendFixtures();
  console.log(JSON.stringify({fixtures: cases.length - boundary, boundary, cases, network: 'mock-only', production: false, methods: ['GET']}));
}
run().catch(error => { console.error(error); process.exitCode = 1; });
