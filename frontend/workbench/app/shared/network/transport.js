// 工作台唯一的传输通道：地址守卫、取消与超时、信封校验、统一错误对象、下载与存盘、request_key。
// 统一错误对象：{ message, code, fields, conflicts, status, requestRef }。
import { object, text, hex32, localSecond, failure, isFailure } from '../contract/kit.js';

const PREFIX = '/api/workbench/v1/';
// 工作台下载只有这四种文件；领域写 types: [T.types.csv] 这种形式。
const types = Object.freeze({
  csv: 'text/csv',
  xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  zip: 'application/zip',
  sqlite: 'application/vnd.sqlite3',
});
const ZIP = [0x50, 0x4b, 0x03, 0x04];
// 后端导出的 CSV 一律带 UTF-8 BOM；XLSX 与 ZIP 都是 ZIP 容器；备份文件是 SQLite 库。
const MAGIC = {
  [types.csv]: [0xef, 0xbb, 0xbf],
  [types.xlsx]: ZIP,
  [types.zip]: ZIP,
  [types.sqlite]: Array.from('SQLite format 3\0', (character) => character.charCodeAt(0)),
};
// 后端附件文件名的唯一后缀：导出都按格式拼 .csv / .xlsx，诊断包是 .zip，备份文件恒为 aps_backup_*.db。
const EXTENSION = { [types.csv]: '.csv', [types.xlsx]: '.xlsx', [types.zip]: '.zip', [types.sqlite]: '.db' };
const ENVELOPE_KEYS = 'data,meta,ok';
function isAscii(value) {
  for (let i = 0; i < value.length; i += 1) {
    if (value.charCodeAt(i) > 0x7f) return false;
  }
  return true;
}
const isSourceStamp = (value) => text(value) && value.length > 0 && value.length <= 256 && isAscii(value);
const essence = (value) => (value || '').split(';')[0].trim().toLowerCase();

const disconnected = () => '无法连接本机软件，请确认软件仍在运行后刷新页面核对。';
const writeUncertain = () => '操作尚未收到结果，请刷新页面核对是否已生效后再决定是否重新提交。';
const writeMaintenance = () => '这次维护结果尚未确认，请勿重复提交，先查看维护状态与维护记录核对上次结果。';
const modes = Object.freeze({
  read: Object.freeze({
    timeout: () => '读取超时，请稍后重试。',
    network: disconnected,
    format: () => '返回的数据格式不正确，请刷新重试。',
    parse: () => '返回的数据无法解析，请刷新重试。',
    failed: () => '读取失败，请重试。',
  }),
  write: Object.freeze({
    timeout: writeUncertain,
    network: writeUncertain,
    format: writeUncertain,
    parse: writeUncertain,
    failed: writeUncertain,
  }),
  maintenance: Object.freeze({
    timeout: writeMaintenance,
    network: writeMaintenance,
    format: writeMaintenance,
    parse: writeMaintenance,
    failed: writeMaintenance,
  }),
});

function url(path, query = {}) {
  // 只接受以 /api/workbench/v1/ 开头的绝对路径；规范化后（如带 ..）仍须留在前缀内。
  const target = new URL(path, location.origin);
  if (!path.startsWith(PREFIX) || !target.pathname.startsWith(PREFIX)) throw failure('数据地址不属于本机工作台。');
  if (query)
    Object.keys(query).forEach((key) => {
      if (query[key] !== undefined && query[key] !== null && query[key] !== '')
        target.searchParams.set(key, String(query[key]));
    });
  return target.href;
}

// 成功信封唯一的校验点：唯一生产者是 web/api_responses.py 的 query_payload，顶层仅 data/meta/ok，meta 仅 as_of 及可选 source_stamp。
function envelope(payload) {
  const meta = object(payload) && payload.meta;
  const metaKeys = object(meta) ? Object.keys(meta).sort().join() : '';
  const validMeta =
    (metaKeys === 'as_of' || (metaKeys === 'as_of,source_stamp' && isSourceStamp(meta.source_stamp))) &&
    localSecond(meta.as_of);
  if (
    !object(payload) ||
    Object.keys(payload).sort().join() !== ENVELOPE_KEYS ||
    payload.ok !== true ||
    !object(payload.data) ||
    !validMeta
  )
    throw failure('读到的数据不完整，请刷新后重试。', { code: 'invalid_response' });
  return payload;
}

const ERROR_KEYS = ['code', 'message', 'fields', 'retryable', 'request_ref', 'conflicts', 'row_number'];
function failed(payload) {
  const e = object(payload) && payload.ok === false && payload.error;
  return (
    object(e) &&
    Object.keys(payload).every((key) => ['ok', 'committed', 'error', 'status'].includes(key)) &&
    payload.committed === false &&
    Object.keys(e).every((key) => ERROR_KEYS.includes(key)) &&
    text(e.code) &&
    e.code.length > 0 &&
    text(e.message) &&
    typeof e.retryable === 'boolean' &&
    hex32(e.request_ref) &&
    Array.isArray(e.fields) &&
    e.fields.every((row) => object(row) && Object.keys(row).length === 2 && text(row.path) && text(row.message)) &&
    (e.conflicts === undefined || Array.isArray(e.conflicts)) &&
    (e.row_number === undefined || Number.isSafeInteger(e.row_number))
  );
}

const CONFIRMED_UNCOMMITTED_STATUSES = new Set([400, 404, 409, 413, 422]);
// 失败信封唯一的解析点：生产者是 web/api_responses.py 的 failure_payload、pages.py 的 normalize_read_failure
// （把非信封的错误响应改写成失败信封）与 run_decision.py 的内嵌资源失败。
// 仅 400/404/409/413/422 的合法失败信封（committed === false）证明服务端未提交（confirmedUncommitted: true）；
// 500/503/超时/响应体读断/非法响应默认结果未知，仅无 request_key 的文件维护命令在收到 503 且带
// X-Workbench-Maintenance-Admission: rejected 确证头时由 command() 提升为 confirmedUncommitted: true。
function parseFailure(payload, status, confirmedUncommitted = CONFIRMED_UNCOMMITTED_STATUSES.has(status)) {
  if (
    !failed(payload) ||
    !Number.isInteger(status) ||
    status < 400 ||
    status > 599 ||
    (payload.status !== undefined && payload.status !== status)
  )
    return null;
  const e = payload.error;
  return failure(e.message, {
    code: e.code,
    fields: e.fields,
    conflicts: e.conflicts || [],
    status,
    requestRef: e.request_ref,
    confirmedUncommitted,
  });
}

function envelopeFailure(payload, status) {
  return parseFailure(payload, status) || failure(modes.read.failed(), { code: 'invalid_response', status });
}

// 请求体的唯一编码：preview、command 与带请求体的 download 共用；accept 只有下载会换成文件类型。
function encode(body, accept = 'application/json') {
  if (body instanceof FormData) return { body, headers: { Accept: accept } };
  try {
    return { body: JSON.stringify(body), headers: { Accept: accept, 'Content-Type': 'application/json' } };
  } catch (_) {
    throw failure('提交内容无法处理，请检查后重试。');
  }
}

async function send(target, init, { signal, timeout = 20000 }, mode, consume) {
  const controller = new AbortController(),
    abort = () => controller.abort();
  let timedOut = false;
  if (signal) {
    if (signal.aborted) abort();
    else signal.addEventListener('abort', abort, { once: true });
  }
  const timer = setTimeout(() => {
    timedOut = true;
    abort();
  }, timeout);
  try {
    const response = await fetch(target, {
      ...init,
      signal: controller.signal,
      credentials: 'same-origin',
      redirect: 'error',
      cache: 'no-store',
    });
    return await consume(response);
  } catch (error) {
    if (timedOut) throw failure(mode.timeout(), { code: 'timeout' });
    if (error.name === 'AbortError' || isFailure(error)) throw error;
    throw failure(mode.network());
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener('abort', abort);
  }
}

async function parse(response, mode) {
  if (essence(response.headers.get('content-type')) !== 'application/json')
    throw failure(mode.format(), { code: 'invalid_response', status: response.status });
  try {
    return await response.json();
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw failure(mode.parse(), { code: 'invalid_response', status: response.status });
  }
}

// 读取（GET 与预检 POST）的唯一应答出口：校验成功读取信封后原样返回。
async function answer(response, raw) {
  const payload = await parse(response, modes.read);
  const rejected = parseFailure(payload, response.status);
  if (rejected) throw rejected;
  if (!response.ok || (raw && (!object(payload) || payload.ok === false)))
    throw failure(modes.read.failed(), { code: 'invalid_response', status: response.status });
  return raw ? payload : envelope(payload);
}

// 还没返回的读取请求数（GET 读取与预检 POST）：页面数据是否读完的一部分依据，见 shared/session/query.js 的 hasPendingReads。
let inflightReads = 0;
function pendingRequests() {
  return inflightReads;
}
async function counted(work) {
  inflightReads += 1;
  try {
    return await work();
  } finally {
    inflightReads -= 1;
  }
}

async function read(path, query, { signal, timeout, raw = false } = {}) {
  return counted(() =>
    send(
      url(path, query),
      { method: 'GET', headers: { Accept: 'application/json' } },
      { signal, timeout },
      modes.read,
      (response) => answer(response, raw),
    ),
  );
}

async function preview(path, body, { signal, timeout } = {}) {
  return counted(() =>
    send(url(path), { method: 'POST', ...encode(body) }, { signal, timeout }, modes.read, (response) =>
      answer(response, false),
    ),
  );
}

async function command(path, body, { timeout } = {}) {
  const mode = object(body) && text(body.request_key) && body.request_key.length > 0 ? modes.write : modes.maintenance;
  return send(url(path), { method: 'POST', ...encode(body) }, { timeout }, mode, async (response) => {
    const payload = await parse(response, mode);
    const maintenanceAdmissionRejected =
      mode === modes.maintenance &&
      response.status === 503 &&
      response.headers.get('x-workbench-maintenance-admission') === 'rejected';
    const rejected = parseFailure(
      payload,
      response.status,
      CONFIRMED_UNCOMMITTED_STATUSES.has(response.status) || maintenanceAdmissionRejected,
    );
    if (rejected) {
      if (!rejected.confirmedUncommitted) {
        const replaceMessage =
          rejected.status === 500 ||
          ['service_unavailable', 'request_failed', 'storage_failure'].includes(rejected.code);
        if (replaceMessage) {
          throw failure(mode.failed(), {
            code: rejected.code,
            fields: rejected.fields,
            conflicts: rejected.conflicts,
            status: rejected.status,
            requestRef: rejected.requestRef,
            confirmedUncommitted: false,
          });
        }
      }
      throw rejected;
    }
    if (!response.ok || !object(payload) || payload.ok !== true)
      throw failure(mode.failed(), { code: 'invalid_response', status: response.status });
    return payload;
  });
}

async function uploadStream(path, file, { headers = {}, signal, timeout = 120000 } = {}) {
  return send(
    url(path),
    {
      method: 'POST',
      body: file,
      headers: { Accept: 'application/json', 'Content-Type': 'application/octet-stream', ...headers },
    },
    { signal, timeout },
    modes.maintenance,
    async (response) => {
      const payload = await parse(response, modes.maintenance);
      const rejected = parseFailure(payload, response.status);
      if (rejected) throw rejected;
      if (!response.ok || !object(payload) || payload.ok !== true)
        throw failure(modes.maintenance.failed(), { code: 'invalid_response', status: response.status });
      return payload;
    },
  );
}

async function restartRestoreHost({ signal, timeout = 15000 } = {}) {
  return send(
    url('/api/workbench/v1/system/restore-host/restart'),
    {
      method: 'POST',
      headers: { Accept: 'application/json', 'Content-Type': 'application/json', 'X-APS-Restart': '1' },
      body: '{}',
    },
    { signal, timeout },
    modes.maintenance,
    async (response) => {
      const payload = await parse(response, modes.maintenance);
      const rejected = parseFailure(payload, response.status);
      if (rejected) throw rejected;
      if (!response.ok) {
        const err = object(payload) && payload.ok === false && object(payload.error) ? payload.error : null;
        throw failure(err && text(err.message) ? err.message : modes.maintenance.failed(), {
          code: err && text(err.code) ? err.code : 'invalid_response',
          status: response.status,
        });
      }
      const data = object(payload) && object(payload.data) ? payload.data : null;
      if (
        response.status !== 202 ||
        payload.ok !== true ||
        !data ||
        data.restarting !== true ||
        !text(data.previous_instance_id) ||
        !data.previous_instance_id
      )
        throw failure(modes.maintenance.failed(), { code: 'invalid_response', status: response.status });
      return { restarting: true, previous_instance_id: data.previous_instance_id };
    },
  );
}

async function probeHealth({ signal, timeout = 3000 } = {}) {
  const target = new URL('/system/health', window.location.origin).href;
  return send(
    target,
    { method: 'GET', headers: { Accept: 'application/json' } },
    { signal, timeout },
    modes.read,
    async (response) => {
      if (response.status !== 200 && response.status !== 503)
        throw failure(modes.read.failed(), { code: 'invalid_response', status: response.status });
      const body = await parse(response, modes.read);
      return { status: response.status, body };
    },
  );
}

// 下载必须是带文件名的附件，文件名后缀要与实际文件类型一致；文件名只认后端附件头这一个来源。
function filename(disposition, type, status) {
  const value = disposition || '';
  if (!/^attachment(?:;|$)/i.test(value))
    throw failure('下载内容不是附件，导出失败。', { code: 'invalid_response', status });
  const extended = /(?:^|;)\s*filename\*\s*=\s*UTF-8''([^;]+)/i.exec(value);
  const plain = /(?:^|;)\s*filename\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^;]+))/i.exec(value);
  let name;
  try {
    name = extended
      ? decodeURIComponent(extended[1].trim())
      : plain
        ? plain[1] !== undefined
          ? plain[1].replace(/\\(.)/g, '$1')
          : plain[2].trim()
        : '';
  } catch (_) {
    throw failure('下载文件名编码无效，导出失败。', { code: 'invalid_response', status });
  }
  if (!name) throw failure('下载内容缺少文件名，导出失败。', { code: 'invalid_response', status });
  if (/[\x00-\x1f\x7f/\\]/.test(name))
    throw failure('下载文件名无效，导出失败。', { code: 'invalid_response', status });
  if (!name.toLowerCase().endsWith(EXTENSION[type]))
    throw failure('下载文件格式与文件名不一致，导出失败。', { code: 'invalid_response', status });
  return name;
}

// types 是调用方允许的 MIME 列表；X-Workbench-* 等业务头由领域经 header(name) 核对。
// 给了 body 就像 preview 一样以 POST 发出请求体（范围里的批次列表可能长过请求行），query 留空。
async function download(path, query, { signal, timeout, types: allowedTypes, body }) {
  const accept = allowedTypes.concat('application/json').join(',');
  const init =
    body === undefined ? { method: 'GET', headers: { Accept: accept } } : { method: 'POST', ...encode(body, accept) };
  return send(url(path, query), init, { signal, timeout }, modes.read, async (response) => {
    const type = essence(response.headers.get('content-type'));
    if (type === 'application/json') {
      const payload = await parse(response, modes.read);
      const rejected = parseFailure(payload, response.status);
      if (rejected) throw rejected;
      throw failure('下载内容格式不正确，导出失败。', { code: 'invalid_response', status: response.status });
    }
    if (!response.ok) throw failure(modes.read.failed(), { code: 'invalid_response', status: response.status });
    if (!allowedTypes.includes(type))
      throw failure('下载内容格式不正确，导出失败。', { code: 'invalid_response', status: response.status });
    const name = filename(response.headers.get('content-disposition'), type, response.status),
      blob = await response.blob();
    if (!blob.size) throw failure('下载文件为空，导出失败。', { code: 'invalid_response', status: response.status });
    const head = new Uint8Array(await blob.slice(0, MAGIC[type].length).arrayBuffer());
    if (!MAGIC[type].every((byte, index) => head[index] === byte))
      throw failure('下载内容与文件类型不符，导出失败。', { code: 'invalid_response', status: response.status });
    return { blob, contentType: type, filename: name, header: (key) => response.headers.get(key) };
  });
}

function saveBlob(name, blob) {
  const link = document.createElement('a'),
    href = URL.createObjectURL(blob);
  link.href = href;
  link.download = name;
  try {
    document.body.appendChild(link);
    link.click();
  } finally {
    link.remove();
    setTimeout(() => URL.revokeObjectURL(href), 1000);
  }
}

function downloadJSON(name, value) {
  saveBlob(name, new Blob([JSON.stringify(value, null, 2)], { type: 'application/json;charset=utf-8' }));
}

// 后端 request_key 规则是 [A-Za-z0-9_-]{16,128}；工作台统一写成“前缀-48 位小写十六进制”。
function requestKey(prefix) {
  const bytes = new Uint8Array(24);
  window.crypto.getRandomValues(bytes);
  return prefix + '-' + Array.from(bytes, (value) => value.toString(16).padStart(2, '0')).join('');
}

const APSWorkbenchTransport = {
  types,
  url,
  read,
  preview,
  command,
  uploadStream,
  restartRestoreHost,
  probeHealth,
  download,
  saveBlob,
  downloadJSON,
  requestKey,
  envelope,
  envelopeFailure,
  pendingRequests,
};

export {
  types,
  url,
  read,
  preview,
  command,
  uploadStream,
  restartRestoreHost,
  probeHealth,
  download,
  saveBlob,
  downloadJSON,
  requestKey,
  envelope,
  envelopeFailure,
  pendingRequests,
  APSWorkbenchTransport,
};
export default APSWorkbenchTransport;
