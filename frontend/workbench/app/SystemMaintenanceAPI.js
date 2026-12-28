import T from './shared/network/transport.js';
import SystemRestoreStatus from './SystemRestoreStatus.js';
import { object, text, nonempty, failure, checker, commandReceipt } from './shared/contract/kit.js';

const BASE = '/api/workbench/v1/system';
const actions = { create: '新增备份', delete: '删除所选备份', restore: '恢复所选备份', config: '保存维护配置' };
const fields = [
  ['auto_backup_enabled', '自动备份', 'backup'],
  ['auto_backup_interval_minutes', '备份检查间隔', 'backup'],
  ['auto_backup_cleanup_enabled', '清理过期备份', 'backup'],
  ['auto_backup_keep_days', '备份保留时间', 'backup'],
  ['auto_backup_cleanup_interval_minutes', '备份清理检查间隔', 'backup'],
  ['auto_log_cleanup_enabled', '清理操作日志', 'logs'],
  ['auto_log_cleanup_keep_days', '操作日志保留时间', 'logs'],
  ['auto_log_cleanup_interval_minutes', '日志清理检查间隔', 'logs'],
].map(([key, label, group]) => ({
  key,
  label,
  group,
  switch: key.endsWith('_enabled'),
  unit: key.endsWith('_days') ? '天' : '分钟',
  ...(key.endsWith('_enabled') ? {} : { min: 1, max: key.endsWith('_days') ? 365 : 1440 }),
}));
const count = (value) => Number.isSafeInteger(value) && value >= 0;
const INVALID = '读到的维护数据不完整，页面没有改动。请刷新后重试。';
const check = checker(INVALID);

function receipt(value) {
  commandReceipt(value, ['committed', 'unchanged'], INVALID);
  return { kind: 'config', command: value };
}
function answerOf(value) {
  const data = SystemRestoreStatus.envelope(value);
  if (data.kind === 'not_recorded') {
    check(text(data.message));
    return data;
  }
  check(
    data.kind === 'file_operation' &&
      object(data.operation) &&
      typeof data.operation.terminal === 'boolean' &&
      nonempty(data.operation.state_label),
  );
  return data;
}
function blocked(data, action) {
  const caps = data.capabilities;
  return caps[action] === true
    ? ''
    : action === 'restore'
      ? caps.restore_reason || caps.blocked_reason
      : caps.blocked_reason;
}
function normalize(draft) {
  const values = {},
    errors = {};
  fields.forEach((field) => {
    const raw = draft[field.key];
    if (field.switch) values[field.key] = raw;
    else {
      const num = Number(raw);
      if (!/^-?\d+$/.test(String(raw)) || !Number.isSafeInteger(num) || num < field.min || num > field.max)
        errors[field.key] = '请输入 ' + field.min + '～' + field.max + ' 之间的整数（单位：' + field.unit + '）。';
      values[field.key] = num;
    }
  });
  return { values, errors, valid: !Object.keys(errors).length };
}
const hasChanged = (value) =>
  value.kind === 'config'
    ? value.command.result === 'committed'
    : value.kind === 'file_operation' && value.operation.state !== 'failed';

function recordSelection(selection, kind) {
  if (selection === undefined || selection === null) return null;
  check(
    object(selection) &&
      Object.keys(selection).every((key) => ['key', 'record_kind'].includes(key)) &&
      nonempty(selection.key) &&
      (kind === 'logs' ||
        ['backup_file', 'restore_event', 'backup_create_event', 'backup_delete_event', 'cleanup_event'].includes(
          selection.record_kind,
        )),
    '原先选中的记录已失效，请重新选择。',
  );
  check(kind !== 'logs' || selection.record_kind === undefined, '原先选中的日志记录编号不对，请重新选择。');
  return { key: selection.key, ...(kind === 'logs' ? {} : { record_kind: selection.record_kind }) };
}
function recordContext(value = {}, kind) {
  check(
    object(value) && Object.keys(value).every((key) => ['filters', 'page', 'selection'].includes(key)),
    '上次的筛选和翻页状态无法恢复。请刷新后重新筛选。',
  );
  const filters = {
    query: '',
    record_kind: '',
    type: '',
    status: '',
    level: '',
    file: '',
    start: '',
    end: '',
    ...value.filters,
  };
  check(
    (value.filters === undefined || object(value.filters)) &&
      Object.keys(filters).every(
        (key) =>
          ['query', 'record_kind', 'type', 'status', 'level', 'file', 'start', 'end'].includes(key) &&
          text(filters[key]) &&
          filters[key].length <= 200,
      ),
    '上次的筛选条件无法恢复。请刷新后重新筛选。',
  );
  check(
    kind === 'logs'
      ? filters.record_kind === ''
      : ['', 'backup_file', 'maintenance_event'].includes(filters.record_kind),
    '上次的记录视角筛选无法恢复。请刷新后重新筛选。',
  );
  const page = value.page === undefined ? 1 : value.page;
  check(count(page) && page >= 1 && page <= 100000, '上次的页码无法恢复。请刷新后重新翻页。');
  return { filters, page, selection: recordSelection(value.selection, kind) };
}
function pageContext(value) {
  const tab = value.tab === undefined ? 'overview' : value.tab;
  const size = value.page_size === undefined ? 10 : value.page_size;
  const records = value.records === undefined ? {} : value.records;
  check(
    ['overview', 'backups', 'logs', 'config'].includes(tab) &&
      [10, 25, 50].includes(size) &&
      object(records) &&
      Object.keys(records).every((key) => ['backups', 'logs'].includes(key)),
    '上次的页面状态不完整，无法恢复。请从侧栏重新打开系统管理。',
  );
  return {
    tab,
    page_size: size,
    records: { backups: recordContext(records.backups, 'backups'), logs: recordContext(records.logs, 'logs') },
  };
}
const TIMEOUT = 30000,
  RESTORE_TIMEOUT = 120000;
async function host() {
  try {
    return SystemRestoreStatus.host(await T.read(BASE + '/restore-host', {}, { timeout: TIMEOUT, raw: true }));
  } catch (problem) {
    if (problem.status === 404)
      throw failure('维护状态功能未启用，请检查软件启动配置。', { code: problem.code, status: problem.status });
    throw problem;
  }
}
function read(kind, input, signal) {
  return T.read(BASE + '/' + kind, input, { signal, timeout: TIMEOUT });
}
async function command(action, input, requestKey) {
  const body = action === 'config' ? { request_key: requestKey, input } : { input };
  const payload = await T.command(BASE + (action === 'config' ? '/config/save' : '/backups/' + action), body, {
    timeout: action === 'restore' ? RESTORE_TIMEOUT : TIMEOUT,
  });
  if (action === 'config') return receipt(payload);
  return T.envelope(payload).data;
}
async function lookupJob(jobRef, signal) {
  return answerOf(
    await T.read(BASE + SystemRestoreStatus.jobPath(jobRef), {}, { signal, timeout: TIMEOUT, raw: true }),
  );
}
async function download(format, input, signal) {
  const file = await T.download(BASE + '/logs/export/' + format, input, {
    signal,
    timeout: TIMEOUT,
    types: [T.types[format]],
  });
  if (format === 'csv')
    check((await file.blob.slice(0, 8192).text()).startsWith('来源,时间,'), '下载内容与日志文件格式不符。');
  if (signal && signal.aborted) return null;
  T.saveBlob(file.filename, file.blob);
  return { filename: file.filename, bytes: file.blob.size };
}
async function downloadBackup(row, input = {}, signal = undefined) {
  const file = await T.download(BASE + '/backups/' + encodeURIComponent(row.backup_ref) + '/download', input, {
    signal,
    timeout: TIMEOUT,
    types: [T.types.sqlite],
  });
  check(
    file.blob.size === row.size_bytes && Number(file.header('Content-Length')) === file.blob.size,
    '备份下载状态、类型或大小与原清单不一致。',
  );
  if (signal && signal.aborted) return null;
  T.saveBlob(file.filename, file.blob);
  return { filename: file.filename, bytes: file.blob.size };
}
async function importBackup(file, signal) {
  const payload = await T.uploadStream(BASE + '/backups/import', file, {
    headers: { 'X-APS-Import': '1' },
    signal,
  });
  const data = T.envelope(payload).data;
  check(nonempty(data.filename) && count(data.size_bytes));
  return { filename: data.filename, size_bytes: data.size_bytes };
}
function restartRestoreHost(signal) {
  return T.restartRestoreHost({ signal });
}
function probeHealth(signal) {
  return T.probeHealth({ signal });
}
const SystemMaintenanceAPI = {
  host,
  read,
  command,
  lookupJob,
  download,
  downloadBackup,
  importBackup,
  restartRestoreHost,
  probeHealth,
  hasChanged,
  fields,
  actions,
  blocked,
  normalize,
  pageContext,
};
export {
  SystemMaintenanceAPI,
  host,
  read,
  command,
  lookupJob,
  download,
  downloadBackup,
  importBackup,
  restartRestoreHost,
  probeHealth,
  hasChanged,
  fields,
  actions,
  blocked,
  normalize,
  pageContext,
};
export default SystemMaintenanceAPI;
