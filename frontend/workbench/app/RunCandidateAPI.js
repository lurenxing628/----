import { checker, localTime, object, ref48, token32 } from './shared/contract/kit.js';
import T from './shared/network/transport.js';

const BASE = '/api/workbench/v1/scheduling';
const count = (v) => Number.isSafeInteger(v) && v >= 0;
const check = checker('候选数据不完整或不一致，请刷新后重试。');
function exactKeys(v, allowed) {
  return object(v) && Object.keys(v).every((k) => allowed.includes(k));
}
function catalogScope(query) {
  check(exactKeys(query, ['page', 'size', 'status', 'sort', 'order', 'snapshot_ref']));
  const q = { page: 1, size: 20, status: 'all', sort: 'sequence', order: 'asc', ...query };
  check(
    Number.isInteger(q.page) &&
      q.page >= 1 &&
      q.page <= 256 &&
      Number.isInteger(q.size) &&
      q.size >= 1 &&
      q.size <= 50 &&
      ['all', 'completed', 'partial'].includes(q.status) &&
      ['sequence', 'label', 'task_count'].includes(q.sort) &&
      ['asc', 'desc'].includes(q.order) &&
      (q.snapshot_ref === undefined || token32(q.snapshot_ref)),
  );
  if (q.snapshot_ref === undefined) delete q.snapshot_ref;
  return q;
}
// 时间只认后端 isoformat 的规范形状，同一规范下直接比字符串就是比时刻。
function checkRange(query) {
  check(
    localTime(query.range_start) && localTime(query.range_end) && query.range_start < query.range_end,
    '读取范围需要成对时间，开始须早于结束。',
  );
}
function workspaceScope(candidateRef, query) {
  check(ref48(candidateRef), '请选择有效的候选方案。');
  check(exactKeys(query, ['range_start', 'range_end', 'batch_ref', 'sort', 'order', 'snapshot_ref']));
  const q = { sort: 'sequence', order: 'asc', ...query };
  check(
    ['sequence', 'start', 'end'].includes(q.sort) &&
      ['asc', 'desc'].includes(q.order) &&
      (q.batch_ref === undefined || ref48(q.batch_ref)) &&
      (q.snapshot_ref === undefined || token32(q.snapshot_ref)),
  );
  if (q.range_start !== undefined || q.range_end !== undefined) checkRange(q);
  return q;
}
function extraDeliveryCount(data) {
  const items = data.delivery_risks.items;
  if (!items.length) return 0;
  const covered = new Set();
  for (const row of data.tasks) covered.add(row.batch_ref);
  for (const row of data.unplanned_operations) covered.add(row.batch_ref);
  let extra = 0;
  for (const item of items) {
    if (!covered.has(item.batch_ref)) extra += 1;
  }
  return extra;
}
function expectedRowCount(data, fmt) {
  const base = data.task_count + data.unplanned_operation_count;
  return Math.max(1, fmt === 'csv' ? base + extraDeliveryCount(data) : base);
}
// 文件名非空与后缀由传输层按 Content-Type 断言；这里只核对本领域业务头与当前读取范围。
function download(value, result) {
  const d = result.data;
  check(
    value.candidate_ref === d.candidate.candidate_ref &&
      value.snapshot_ref === result.meta.snapshot_ref &&
      value.task_count === d.task_count &&
      value.row_count === expectedRowCount(d, value.format),
    '下载结果与当前完整范围不一致，没有保存文件。',
  );
  return value;
}
const read = (path, query, signal) => T.read(BASE + path, query, { signal, timeout: 60000 });
async function candidateRead(candidateRef, leaf, signal) {
  check(ref48(candidateRef));
  return read('/candidates/' + candidateRef + '/' + leaf, {}, signal);
}
const identity = (candidateRef, signal) => candidateRead(candidateRef, 'identity', signal);
const analysis = (candidateRef, signal) => candidateRead(candidateRef, 'analysis', signal);
const adoptions = (candidateRef, signal) => candidateRead(candidateRef, 'adoptions', signal);
async function baseline(data, signal) {
  const q = { sort: 'sequence', order: 'asc' },
    t = data.time_scope;
  if (t.range_start !== null || t.range_end !== null) {
    q.range_start = t.range_start;
    q.range_end = t.range_end;
  }
  if (data.batch_ref !== null) q.batch_ref = data.batch_ref;
  return read('/candidates/' + data.candidate.candidate_ref + '/baseline', q, signal);
}
async function catalog(runRef, query, signal) {
  check(ref48(runRef));
  return read('/runs/' + runRef + '/candidates', catalogScope(query), signal);
}
async function workspace(candidateRef, query, signal) {
  const q = workspaceScope(candidateRef, query);
  return read('/candidates/' + candidateRef + '/workspace', q, signal);
}
// 传输层已校验附件、文件名与后缀、格式、魔数与非空；这里只取文件与本领域的四个响应头，与当前读取范围的核对在 download() 里做。
async function exportFile(candidateRef, query, snapshotRef, fmt, signal) {
  check(token32(snapshotRef) && ['csv', 'xlsx'].includes(fmt));
  const q = workspaceScope(candidateRef, { ...query, snapshot_ref: snapshotRef });
  const file = await T.download(
    BASE + '/candidates/' + candidateRef + '/export',
    { ...q, format: fmt },
    { signal, timeout: 60000, types: [T.types[fmt]] },
  );
  const headerCount = (key) => {
    const raw = file.header(key);
    check(raw !== null && /^\d+$/.test(raw) && count(Number(raw)));
    return Number(raw);
  };
  return {
    blob: file.blob,
    filename: file.filename,
    format: fmt,
    candidate_ref: file.header('X-Workbench-Candidate-Ref'),
    snapshot_ref: file.header('X-Workbench-Snapshot-Ref'),
    task_count: headerCount('X-Workbench-Task-Count'),
    row_count: headerCount('X-Workbench-Row-Count'),
  };
}
const RunCandidateAPI = {
  identity,
  analysis,
  adoptions,
  baseline,
  catalog,
  workspace,
  export: exportFile,
  check,
  checkRange,
  catalogScope,
  workspaceScope,
  extraDeliveryCount,
  download,
};
export {
  RunCandidateAPI,
  identity,
  analysis,
  adoptions,
  baseline,
  catalog,
  workspace,
  exportFile as export,
  check,
  checkRange,
  catalogScope,
  workspaceScope,
  extraDeliveryCount,
  download,
};
export default RunCandidateAPI;
