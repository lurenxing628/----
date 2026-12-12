'use strict';
// APSWorkbenchTransport is the single request channel; every case runs the shipped transport.js
// with a mocked fetch and deterministic timers. No network calls are made.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const { compile } = require('../../scripts/workbench/compile.cjs');
const app = path.join(__dirname, '../../frontend/workbench/app');
const compiledOutputs = compile({
  sources: ['WorkbenchTerms.js', 'shared/network/transport.js'].map(name => ({
    path: name,
    code: fs.readFileSync(path.join(app, name), 'utf8'),
  })),
}).outputs;
const origin = 'http://127.0.0.1:8080', endpoint = '/api/workbench/v1/system/overview';
const XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
const valid = () => ({ ok: true, schema_version: 1, data: {}, warnings: [], meta: {
  source: 'production', snapshot_ref: 's'.repeat(32), request_ref: 'a'.repeat(32), time_basis: 'factory_local', as_of: '2026-09-09T01:00:00'
} });
const failurePayload = (code, committed = false, extra = {}) => ({ ok: false, committed, error: {
  code, message: code + ' visible', fields: [{ path: 'quantity', message: '请填写数量。' }], retryable: false, request_ref: 'f'.repeat(32), ...extra } });
const cases = [];
const check = async (name, action) => { await action(); cases.push(name); };

function runtime(fetcher, { fire = null } = {}) {
  const live = new Set(), delays = [], downloads = [], revoked = [];
  class ContextURL extends URL {
    static createObjectURL(blob) { ContextURL.blobs.push(blob); return 'blob:fixture/' + ContextURL.blobs.length; }
    static revokeObjectURL(href) { revoked.push(href); }
  }
  ContextURL.blobs = [];
  const document = { body: { appendChild() {} }, createElement: () => {
    const link = { click() { downloads.push({ href: link.href, filename: link.download }); }, remove() {} };
    return link;
  } };
  const context = vm.createContext({ URL: ContextURL, AbortController, DOMException, FormData, Blob, document,
    location: { origin, href: origin + '/workbench' }, fetch: fetcher, crypto: { getRandomValues: bytes => bytes.fill(171) },
    setTimeout: (fn, delay) => { delays.push(delay); const id = setTimeout(() => { live.delete(id); fn(); }, fire === null ? delay : fire); live.add(id); return id; },
    clearTimeout: id => { live.delete(id); clearTimeout(id); } });
  context.window = context;
  for (const output of compiledOutputs) vm.runInContext(output.code, context, { filename: output.path });
  return {
    T: context.__wbRuntime.getModule('shared/network/transport.js'),
    terms: context.__wbRuntime.getModule('WorkbenchTerms.js'),
    timers: () => live.size, delays, downloads, revoked, blobs: ContextURL.blobs,
  };
}
function json(payload, status = 200, type = 'application/json') {
  return new Response(JSON.stringify(payload), { status, headers: { 'Content-Type': type } });
}
function file(bytes, type, headers = {}) {
  return new Response(Uint8Array.from(bytes), { status: 200, headers: { 'Content-Type': type, ...headers } });
}
function aborted(signal) {
  return new Promise((_, reject) => {
    const fail = () => reject(new DOMException('aborted', 'AbortError'));
    if (signal.aborted) fail(); else signal.addEventListener('abort', fail, { once: true });
  });
}
const plain = value => JSON.parse(JSON.stringify(value));
const shaped = (error, expected) => Object.entries(expected).every(([key, value]) => JSON.stringify(error[key]) === JSON.stringify(value));

async function urls() {
  const { T } = runtime(() => assert.fail('url() does not fetch'));
  await check('url keeps the workbench prefix and omits empty query values', () => {
    assert.equal(T.url(endpoint, { page: 2, query: '中 & 文', blank: '', none: null, missing: undefined, zero: 0, no: false }),
      origin + endpoint + '?page=2&query=%E4%B8%AD+%26+%E6%96%87&zero=0&no=false');
  });
  for (const target of ['https://outside.invalid' + endpoint, '/system', 'plans', 'http://user:secret@127.0.0.1:8080' + endpoint]) {
    await check('url rejects foreign or unprefixed address ' + target, () => assert.throws(() => T.url(target), error => /不属于本机/.test(error.message)));
  }
}

async function envelopes() {
  const { T } = runtime(() => assert.fail('envelope() does not fetch'));
  await check('envelope returns the validated payload itself', () => { const payload = valid(); assert.strictEqual(T.envelope(payload), payload); });
  await check('envelope accepts a null snapshot_ref', () => { const payload = valid(); payload.meta.snapshot_ref = null; assert.strictEqual(T.envelope(payload), payload); });
  for (const [name, mutate] of [['schema version', p => { p.schema_version = 2; }], ['sample source', p => { p.meta.source = 'sample'; }],
    ['missing as_of', p => { delete p.meta.as_of; }], ['sixth meta key', p => { p.meta.seek = 3; }], ['numeric snapshot', p => { p.meta.snapshot_ref = 123; }],
    ['short snapshot', p => { p.meta.snapshot_ref = 'snapshot'; }], ['non-hex request ref', p => { p.meta.request_ref = 'request opaque'.padEnd(32, 'x'); }],
    ['UTC time basis', p => { p.meta.time_basis = 'UTC'; }], ['zoned as_of', p => { p.meta.as_of += 'Z'; }], ['array data', p => { p.data = []; }],
    ['missing warnings', p => { delete p.warnings; }], ['malformed warning', p => { p.warnings = [{ code: 'x' }]; }], ['not ok', p => { p.ok = false; }]]) {
    await check('envelope rejects ' + name, () => {
      const payload = valid(); mutate(payload);
      assert.throws(() => T.envelope(payload), error => /读到的数据不完整/.test(error.message) && error.code === 'invalid_response');
    });
  }
}

async function failures() {
  const { T } = runtime(() => assert.fail('envelopeFailure() does not fetch'));
  await check('envelopeFailure maps the backend failure envelope to the unified error', () => {
    const error = T.envelopeFailure(failurePayload('stale_write', false, { conflicts: [{ code: 'c' }] }), 409);
    assert.equal(Object.prototype.toString.call(error), '[object Error]');
    assert(shaped(error, { message: 'stale_write visible', code: 'stale_write', fields: [{ path: 'quantity', message: '请填写数量。' }], conflicts: [{ code: 'c' }],
      status: 409, requestRef: 'f'.repeat(32), confirmedUncommitted: true }));
    assert.equal(Object.prototype.hasOwnProperty.call(error, 'error'), false, 'There is one error shape; no nested error.error');
    assert.equal(Object.prototype.hasOwnProperty.call(error, 'requestKey'), false, 'Backend failure envelopes do not echo request_key');
  });
  await check('envelopeFailure keeps absent optional fields as defaults and marks 5xx unconfirmed', () => {
    assert(shaped(T.envelopeFailure(failurePayload('storage_failure', false), 500), { status: 500, conflicts: [], confirmedUncommitted: false }));
    assert(shaped(T.envelopeFailure(failurePayload('maintenance_unconfirmed', false), 503), { status: 503, conflicts: [], confirmedUncommitted: false }));
    assert(shaped(T.envelopeFailure(failurePayload('invalid_input', false), 422), { status: 422, confirmedUncommitted: true }));
    assert(shaped(T.envelopeFailure(failurePayload('already_done', true), 409), { code: 'invalid_response', status: 409, confirmedUncommitted: false }));
  });
  for (const [name, payload] of [['success payload', valid()], ['missing fields', { ok: false, committed: false, error: { code: 'x', message: 'm' } }],
    ['bad committed', { ...failurePayload('x'), committed: 'maybe' }], ['missing committed', { ok: false, error: { code: 'x', message: 'm', fields: [] } }], ['non-text code', { ok: false, committed: false, error: { code: 1, message: 'm', fields: [] } }], ['null', null]]) {
    await check('envelopeFailure turns an unrecognised payload into invalid_response: ' + name, () => {
      assert(shaped(T.envelopeFailure(payload, 502), { code: 'invalid_response', status: 502, confirmedUncommitted: false }));
    });
  }
}

async function reads() {
  let seen;
  const client = runtime(async (target, options) => { seen = { target, options }; return json(valid()); });
  await check('read sends one bounded same-origin GET and returns the validated envelope', async () => {
    assert.deepEqual(await client.T.read(endpoint, { page: 1, empty: '' }, { timeout: 60000 }), valid());
    assert.equal(seen.target, origin + endpoint + '?page=1'); assert.equal(seen.options.method, 'GET');
    assert.equal(seen.options.credentials, 'same-origin'); assert.equal(seen.options.redirect, 'error'); assert.equal(seen.options.cache, 'no-store');
    assert.deepEqual(plain(seen.options.headers), { Accept: 'application/json' }); assert.equal(client.delays.at(-1), 60000); assert.equal(client.timers(), 0);
  });
  await check('read uses the 20 second default and a read lane header', async () => {
    await client.T.read(endpoint, {}, { lane: 'dashboard-list' });
    assert.equal(client.delays.at(-1), 20000); assert.equal(seen.options.headers['X-Workbench-Read-Lane'], 'dashboard-list'); assert.equal(client.timers(), 0);
  });
  await check('read with raw:true returns unvalidated JSON for external maintenance journal', async () => {
    const raw = { ok: true, schema_version: 1, data: { kind: 'restore_host' }, meta: { source: 'production', result_source: 'external_maintenance_journal' } };
    const local = runtime(async () => json(raw));
    assert.deepEqual(await local.T.read(endpoint, {}, { raw: true }), raw);
  });
  const rejects = async (name, fetcher, matcher, options = {}) => check(name, async () => {
    const local = runtime(fetcher, options);
    await assert.rejects(local.T.read(endpoint, {}, options.read || {}), matcher); assert.equal(local.timers(), 0);
  });
  await rejects('read offline', async () => { throw new TypeError('offline'); }, error => /无法连接本机/.test(error.message) && error.code === null);
  await rejects('read non-JSON', async () => json(null, 200, 'text/html'), error => /非预期/.test(error.message) && error.code === 'invalid_response' && error.status === 200);
  await rejects('read unparsable JSON', async () => new Response('{bad', { status: 200, headers: { 'Content-Type': 'application/json' } }), error => /无法解析/.test(error.message) && error.code === 'invalid_response');
  await rejects('read failure envelope', async () => json(failurePayload('entity_not_found'), 404),
    error => shaped(error, { message: 'entity_not_found visible', code: 'entity_not_found', status: 404, requestRef: 'f'.repeat(32) }));
  await rejects('read non-ok without failure envelope', async () => json(valid(), 503), error => /未能完成读取/.test(error.message) && error.status === 503 && error.code === 'invalid_response');
  await rejects('read invalid success envelope', async () => { const payload = valid(); payload.meta.snapshot_ref = 'short'; return json(payload); }, error => /读到的数据不完整/.test(error.message));
  await rejects('read superseded by a newer read', async () => json(failurePayload('request_superseded'), 499), error => error.name === 'AbortError' && error.requestRef === undefined);
  await rejects('read timeout while waiting for headers', async (_, options) => aborted(options.signal), error => /读取超时/.test(error.message) && error.code === 'timeout', { fire: 5 });
  await rejects('read timeout while reading the body', async (_, options) => ({ ok: true, status: 200, headers: new Headers({ 'Content-Type': 'application/json' }), json: () => aborted(options.signal) }),
    error => /读取超时/.test(error.message) && error.code === 'timeout', { fire: 5 });
  await check('read external cancellation stays an AbortError and detaches', async () => {
    const local = runtime(async (_, options) => aborted(options.signal)), external = new AbortController();
    const pending = local.T.read(endpoint, {}, { signal: external.signal }); external.abort();
    await assert.rejects(pending, error => error.name === 'AbortError'); assert.equal(local.timers(), 0);
    await assert.rejects(local.T.read(endpoint, {}, { signal: external.signal }), error => error.name === 'AbortError'); assert.equal(local.timers(), 0);
  });
}

async function previews() {
  const calls = [], client = runtime(async (target, options) => { calls.push({ target, options }); return calls.length === 3 ? json(failurePayload('invalid_input'), 422) : json(valid()); });
  await check('preview posts JSON and validates the success envelope', async () => {
    assert.deepEqual(await client.T.preview(endpoint, { input: { a: 1 } }, { timeout: 30000 }), valid());
    assert.equal(calls[0].options.method, 'POST'); assert.equal(calls[0].options.body, JSON.stringify({ input: { a: 1 } }));
    assert.deepEqual(plain(calls[0].options.headers), { Accept: 'application/json', 'Content-Type': 'application/json' }); assert.equal(client.delays.at(-1), 30000);
  });
  await check('preview passes FormData through without a JSON content type', async () => {
    const form = new FormData(); form.append('file', new Blob(['x']), 'a.csv');
    await client.T.preview(endpoint, form); assert.strictEqual(calls[1].options.body, form); assert.deepEqual(plain(calls[1].options.headers), { Accept: 'application/json' });
  });
  await check('preview failure is a read-side error', async () => {
    await assert.rejects(client.T.preview(endpoint, {}), error => shaped(error, { code: 'invalid_input', status: 422 }));
  });
}

async function commands() {
  const key = 'run-' + 'c'.repeat(48), body = { request_key: key, write_token: 'w'.repeat(32) };
  const receipt = { ok: true, result: 'committed', receipt_ref: 'r'.repeat(32), replayed: false, warnings: [], data: {} };
  const run = async (respond, options = {}) => { const client = runtime(async (_, init) => respond(init), options); return { client, outcome: client.T.command(endpoint, body, { timeout: 30000 }) }; };
  await check('command posts JSON and returns the raw receipt', async () => {
    let init; const { client, outcome } = await run(value => { init = value; return json(receipt, 202); });
    assert.deepEqual(await outcome, receipt); assert.equal(init.method, 'POST'); assert.equal(init.body, JSON.stringify(body)); assert.equal(client.delays.at(-1), 30000); assert.equal(client.timers(), 0);
  });
  await check('command accepts a 200 receipt as well as 202', async () => {
    const { outcome } = await run(() => json(receipt, 200)); assert.deepEqual(await outcome, receipt);
  });
  const idempotentUnconfirmed = '这次提交结果尚未确认，请勿刷新页面，直接点「重试核对上次结果」或原确认按钮按原编号核对；若本机服务未响应，请确认软件仍在运行后再试。';
  const maintenanceUnconfirmed = '这次维护结果尚未确认，请勿重复提交，先查看维护状态与维护记录核对上次结果。';
  await check('command with request_key network error guides in-place replay without refreshing', async () => {
    const { client, outcome } = await run(async () => { throw new TypeError('offline'); });
    await assert.rejects(outcome, error => error.message === idempotentUnconfirmed && error.confirmedUncommitted === false);
    assert.equal(client.timers(), 0);
  });
  for (const [name, respond, options] of [['non-JSON', async () => json(receipt, 200, 'text/html')],
    ['unparsable JSON', async () => new Response('{', { status: 200, headers: { 'Content-Type': 'application/json' } })], ['non-ok success body', async () => json(receipt, 500)],
    ['timeout', init => aborted(init.signal), { fire: 5 }]]) {
    await check('command abnormal response throws clear kit failure: ' + name, async () => {
      const { client, outcome } = await run(respond, options);
      await assert.rejects(outcome, error => error.message === idempotentUnconfirmed && error.confirmedUncommitted === false);
      assert.equal(client.timers(), 0);
    });
  }
  await check('command without request_key uses maintenance verification guidance instead of replay copy', async () => {
    const client = runtime(async () => { throw new TypeError('offline'); });
    await assert.rejects(client.T.command(endpoint, { backup_ref: 'b'.repeat(48) }, { timeout: 30000 }),
      error => error.message === maintenanceUnconfirmed && error.confirmedUncommitted === false);
    assert.equal(client.timers(), 0);
  });
  await check('command server failure envelope maps to unified kit failure', async () => {
    const { outcome } = await run(() => json(failurePayload('stale_write', false), 409));
    await assert.rejects(outcome, error => shaped(error, { code: 'stale_write', status: 409, confirmedUncommitted: true }));
    for (const [status, code] of [[500, 'storage_failure'], [500, 'request_failed'], [503, 'service_unavailable']]) {
      const { outcome: write5xx } = await run(() => json(failurePayload(code, false, { message: '服务端异常，请刷新页面重试。', conflicts: [{ id: 'c1' }] }), status));
      await assert.rejects(write5xx, error => shaped(error, {
        message: idempotentUnconfirmed, code, status, confirmedUncommitted: false,
        requestRef: 'f'.repeat(32), fields: [{ path: 'quantity', message: '请填写数量。' }], conflicts: [{ id: 'c1' }],
      }));
    }
    for (const code of ['run_worker_not_connected', 'maintenance_in_progress']) {
      const domainMsg = '写命令领域精确原因：' + code;
      const { outcome: writeDomain503 } = await run(() => json(failurePayload(code, false, { message: domainMsg }), 503));
      await assert.rejects(writeDomain503, error => shaped(error, {
        message: domainMsg, code, status: 503, confirmedUncommitted: false, requestRef: 'f'.repeat(32),
      }));
    }
    for (const [status, code] of [[500, 'storage_failure'], [503, 'service_unavailable'], [503, 'request_failed']]) {
      const client = runtime(async () => json(failurePayload(code, false, { message: '请刷新页面重试。' }), status));
      await assert.rejects(client.T.command(endpoint, { backup_ref: 'b'.repeat(48) }), error => shaped(error, {
        message: maintenanceUnconfirmed, code, status, confirmedUncommitted: false, requestRef: 'f'.repeat(32),
      }));
    }
    for (const code of ['maintenance_unconfirmed', 'maintenance_unavailable', 'maintenance_active', 'system_restore_stopped', 'busy']) {
      const domainMsg = '领域精确提示：' + code;
      const client = runtime(async () => json(failurePayload(code, false, { message: domainMsg }), 503));
      await assert.rejects(client.T.command(endpoint, { backup_ref: 'b'.repeat(48) }), error => shaped(error, {
        message: domainMsg, code, status: 503, confirmedUncommitted: false, requestRef: 'f'.repeat(32),
      }));
    }
    // 正交表：仅 modes.maintenance 收到 503 + 合法失败信封 + X-Workbench-Maintenance-Admission: rejected 时判定 confirmedUncommitted=true 并保留服务端原因；
    // modes.write 带该头仍保持 confirmedUncommitted=false；500 或缺头仍为 confirmedUncommitted=false。
    for (const [code, domainMsg] of [['service_unavailable', '系统正在维护中，这次操作没有执行。'], ['busy', '维护锁忙，请稍后重试。'], ['system_restore_stopped', '宿主已停止普通维护。']]) {
      const client = runtime(async () => new Response(JSON.stringify(failurePayload(code, false, { message: domainMsg })), {
        status: 503, headers: { 'Content-Type': 'application/json', 'X-Workbench-Maintenance-Admission': 'rejected' },
      }));
      await assert.rejects(client.T.command(endpoint, { backup_ref: 'b'.repeat(48) }), error => shaped(error, {
        message: domainMsg, code, status: 503, confirmedUncommitted: true, requestRef: 'f'.repeat(32),
      }));
    }
    {
      const { outcome: write503WithHeader } = await run(() => new Response(
        JSON.stringify(failurePayload('service_unavailable', false, { message: '系统正在维护中。' })),
        { status: 503, headers: { 'Content-Type': 'application/json', 'X-Workbench-Maintenance-Admission': 'rejected' } }
      ));
      await assert.rejects(write503WithHeader, error => shaped(error, {
        message: idempotentUnconfirmed, code: 'service_unavailable', status: 503, confirmedUncommitted: false, requestRef: 'f'.repeat(32),
      }));
      const client500 = runtime(async () => new Response(
        JSON.stringify(failurePayload('storage_failure', false, { message: '500 错误。' })),
        { status: 500, headers: { 'Content-Type': 'application/json', 'X-Workbench-Maintenance-Admission': 'rejected' } }
      ));
      await assert.rejects(client500.T.command(endpoint, { backup_ref: 'b'.repeat(48) }), error => shaped(error, {
        message: maintenanceUnconfirmed, code: 'storage_failure', status: 500, confirmedUncommitted: false, requestRef: 'f'.repeat(32),
      }));
    }
  });
}

async function downloads() {
  const bom = [0xef, 0xbb, 0xbf, 0x61], zip = [0x50, 0x4b, 0x03, 0x04, 0x00], sqlite = Array.from('SQLite format 3\0', c => c.charCodeAt(0));
  let seen;
  const get = (respond, types = ['text/csv']) => { const client = runtime(async (target, init) => { seen = { target, init }; return respond(); }); return client.T.download(endpoint, { format: 'csv', blank: null }, { types, timeout: 60000 }); };
  await check('download returns blob, type, parsed filename and header reader', async () => {
    const value = await get(() => file(bom, 'text/csv; charset=utf-8', { 'Content-Disposition': "attachment; filename*=UTF-8''%E6%8E%92%E4%BA%A7.csv", 'X-Workbench-Row-Count': '3' }));
    assert.equal(value.contentType, 'text/csv'); assert.equal(value.filename, '排产.csv'); assert.equal(value.header('X-Workbench-Row-Count'), '3');
    assert.deepEqual([...new Uint8Array(await value.blob.arrayBuffer())], bom);
    assert.equal(seen.target, origin + endpoint + '?format=csv'); assert.equal(seen.init.headers.Accept, 'text/csv,application/json'); assert.deepEqual(Object.keys(seen.init.headers), ['Accept']);
  });
  await check('download with a body posts it as JSON and keeps the file checks', async () => {
    const client = runtime(async (target, init) => { seen = { target, init }; return file(bom, 'text/csv', { 'Content-Disposition': 'attachment; filename=a.csv' }); });
    const value = await client.T.download(endpoint, {}, { types: ['text/csv'], timeout: 60000, body: { batch_ids: ['B1', 'B2'], format: 'csv' } });
    assert.equal(value.filename, 'a.csv'); assert.equal(seen.init.method, 'POST'); assert.equal(seen.target, origin + endpoint);
    assert.deepEqual(plain(seen.init.headers), { Accept: 'text/csv,application/json', 'Content-Type': 'application/json' });
    assert.deepEqual(JSON.parse(seen.init.body), { batch_ids: ['B1', 'B2'], format: 'csv' });
  });
  for (const [name, bytes, type, disposition] of [['quoted filename', zip, XLSX, 'attachment; filename="plan \\"v2\\".xlsx"'], ['bare filename', zip, 'application/zip', 'attachment; filename=backup.zip'],
    ['sqlite backup', sqlite, 'application/vnd.sqlite3', 'attachment; filename=aps.db']]) {
    await check('download accepts ' + name, async () => assert.ok((await get(() => file(bytes, type, { 'Content-Disposition': disposition }), [type])).filename));
  }
  await check('download rejects a missing filename', async () => {
    await assert.rejects(get(() => file(bom, 'text/csv', { 'Content-Disposition': 'attachment' })), error => /缺少文件名/.test(error.message));
  });
  for (const [name, bytes, type, filename] of [['CSV saved as .xlsx', bom, 'text/csv', 'a.xlsx'], ['XLSX saved as .zip', zip, XLSX, 'plan.zip'], ['SQLite backup without .db', sqlite, 'application/vnd.sqlite3', 'aps.sqlite']]) {
    await check('download rejects a suffix that does not match the type: ' + name, async () => assert.rejects(
      get(() => file(bytes, type, { 'Content-Disposition': 'attachment; filename=' + filename }), [type]), error => /后缀与文件类型不一致/.test(error.message)));
  }
  await check('download keeps escaped quotes inside a quoted filename', async () => {
    assert.equal((await get(() => file(zip, XLSX, { 'Content-Disposition': 'attachment; filename="plan \\"v2\\".xlsx"' }), [XLSX])).filename, 'plan "v2".xlsx');
  });
  await check('download maps a JSON failure envelope to the unified error', async () => {
    await assert.rejects(get(() => json(failurePayload('snapshot_stale'), 409)), error => shaped(error, { code: 'snapshot_stale', status: 409 }));
  });
  for (const [name, respond, pattern] of [['JSON success instead of a file', () => json(valid()), /格式不正确/], ['type outside the allowed list', () => file(zip, XLSX, { 'Content-Disposition': 'attachment; filename=a.xlsx' }), /格式不正确/],
    ['empty file', () => file([], 'text/csv', { 'Content-Disposition': 'attachment; filename=a.csv' }), /空的/], ['CSV without BOM', () => file([0x61, 0x62], 'text/csv', { 'Content-Disposition': 'attachment; filename=a.csv' }), /不符/],
    ['inline disposition', () => file(bom, 'text/csv', { 'Content-Disposition': 'inline; filename=a.csv' }), /不是附件/], ['path in filename', () => file(bom, 'text/csv', { 'Content-Disposition': 'attachment; filename="../a.csv"' }), /文件名无效/],
    ['missing disposition', () => file(bom, 'text/csv'), /不是附件/], ['non-ok file response', () => new Response(Uint8Array.from(bom), { status: 500, headers: { 'Content-Type': 'text/csv' } }), /未能完成读取/]]) {
    await check('download rejects ' + name, async () => assert.rejects(get(respond), error => pattern.test(error.message)));
  }
}

async function saving() {
  await check('types maps the four download formats to frozen MIME types', () => {
    const T = runtime(() => null).T;
    assert.deepEqual(plain(T.types), { csv: 'text/csv', xlsx: XLSX, zip: 'application/zip', sqlite: 'application/vnd.sqlite3' });
    assert.equal(Object.isFrozen(T.types), true);
  });
  await check('saveBlob hands one named object URL to the browser and revokes it later', async () => {
    const client = runtime(() => null, { fire: 1 }), blob = new Blob(['x']);
    client.T.saveBlob('计划.csv', blob);
    assert.deepEqual(plain(client.downloads), [{ href: 'blob:fixture/1', filename: '计划.csv' }]); assert.strictEqual(client.blobs[0], blob);
    await new Promise(resolve => setTimeout(resolve, 10)); assert.deepEqual(plain(client.revoked), ['blob:fixture/1']); assert.equal(client.delays.at(-1), 1000);
  });
  await check('downloadJSON saves pretty JSON through saveBlob', async () => {
    const client = runtime(() => null, { fire: 1 });
    client.T.downloadJSON('诊断.json', { a: [1] });
    assert.equal(client.downloads[0].filename, '诊断.json'); assert.equal(await client.blobs[0].text(), JSON.stringify({ a: [1] }, null, 2));
    assert.equal(client.blobs[0].type, 'application/json;charset=utf-8');
  });
  await check('requestKey is prefix plus 48 lowercase hex', () => assert.equal(runtime(() => null).T.requestKey('resource'), 'resource-' + 'ab'.repeat(24)));
}

async function run() {
  await urls(); await envelopes(); await failures(); await reads(); await previews(); await commands(); await downloads(); await saving();
  console.log(JSON.stringify({ checks: cases.length, cases, network: 'mock-only', production: false }));
}
run().catch(error => { console.error(error); process.exitCode = 1; });
