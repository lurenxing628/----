import T from './shared/network/transport.js';
import { object, nonempty, ref48, equal, failure, checker, commandReceipt } from './shared/contract/kit.js';

const BASE = '/api/workbench/v1/dashboard';
const READ_TIMEOUT_MS = 60000;
// 同一页面的列表读取共用一条读取通道：新的筛选会让后端放弃这条通道上还没读完的旧请求。
const LANE = 'dashboard-list:' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
const categories = {
  all: '全部风险',
  delivery: '交期风险',
  actual: '执行偏差',
  external: '外协回厂',
  downtime: '停机影响',
  material: '齐套缺口',
  candidate: '候选方案待确认',
};
const statuses = { new: '待分析', following: '跟进中', awaiting_verification: '待验证', closed: '已关闭' };
const states = {
  loaded: '已读取',
  no_data: '无数据',
  no_official_plan: '无正式计划',
  unavailable: '暂无数据',
  not_applicable: '未指定交期',
};
const fields = [
  'owner',
  'deadline',
  'action',
  'remark',
  'completed_at',
  'completion_evidence',
  'evidence_reference_text',
];
const labels = {
  status: '处置状态',
  owner: '责任人',
  deadline: '责任期限',
  action: '处置行动',
  remark: '原因说明',
  completed_at: '完成时间',
  completion_evidence: '具体完成结果',
  evidence_reference_text: '凭据说明',
};
const count = (v) => Number.isSafeInteger(v) && v >= 0;
// 值班台条目确定性编号：类别前缀 + 48 位小写十六进制锚点；批次/资源/计划仍走通用 ref48。
const DASHBOARD_ITEM_REF_RE = /^(delivery|material|actual|downtime|external)-[0-9a-f]{48}$/;
const isDashboardItemRef = (value) => typeof value === 'string' && DASHBOARD_ITEM_REF_RE.test(value);

const INVALID = '值班台读到的数据不完整，请刷新后重试。';
const check = checker(INVALID);

function scope(value) {
  const q = {
    category: 'all',
    status: 'all',
    query: '',
    sort: 'subject',
    direction: 'asc',
    page: 1,
    size: 20,
    source: 'production',
    ...value,
  };
  check(
    object(value) &&
      Object.keys(q).every((k) =>
        ['category', 'status', 'query', 'sort', 'direction', 'page', 'size', 'source', 'snapshot_ref'].includes(k),
      ) &&
      Object.prototype.hasOwnProperty.call(categories, q.category) &&
      ['all', 'open', ...Object.keys(statuses)].includes(q.status) &&
      typeof q.query === 'string' &&
      q.query.length <= 200 &&
      !q.query.includes('\0') &&
      ['subject', 'category', 'status', 'deadline'].includes(q.sort) &&
      ['asc', 'desc'].includes(q.direction) &&
      count(q.page) &&
      q.page >= 1 &&
      q.page <= 100000 &&
      count(q.size) &&
      q.size >= 1 &&
      q.size <= 100 &&
      q.source === 'production' &&
      (q.snapshot_ref === undefined || nonempty(q.snapshot_ref)),
    '值班台筛选条件无效，请重新选择。',
  );
  q.query = q.query.trim();
  return q;
}

async function wait(load) {
  try {
    return await load();
  } catch (error) {
    if (error.code === 'timeout') error.message = '值班台读取超时（超过 60 秒），请重试或缩小筛选范围。';
    throw error;
  }
}

function read(path, query, signal, lane) {
  return wait(() => T.read(path, query, { signal, timeout: READ_TIMEOUT_MS, lane }));
}

async function list(q, signal, checkItemRef = null, lane = LANE, checkBatchRef = null) {
  if (checkItemRef !== null) check(isDashboardItemRef(checkItemRef));
  if (checkBatchRef !== null) check(ref48(checkBatchRef));
  const args = {
    ...q,
    ...(checkItemRef !== null ? { check_item_ref: checkItemRef } : {}),
    ...(checkBatchRef !== null ? { check_batch_ref: checkBatchRef } : {}),
  };
  const value = await read(BASE, args, signal, lane);
  if (value.data.analysis_error !== null) {
    value.data.analysis_error = failure(value.data.analysis_error);
  }
  return value;
}

async function detail(selected, q, historyPage, signal) {
  check(isDashboardItemRef(selected));
  const args = historyPage === undefined ? q : { ...q, history_page: historyPage };
  return read(BASE + '/items/' + selected + (historyPage === undefined ? '' : '/history'), args, signal);
}

async function command(intent, token) {
  return commandReceipt(
    await T.command(
      BASE + '/items/' + intent.item_ref + '/' + intent.action,
      {
        request_key: intent.request_key,
        write_token: token,
        input: intent.input,
      },
      { timeout: 30000 },
    ),
    ['committed', 'unchanged'],
    '保存结果和这条处置对不上，请刷新页面核对最新状态。',
  );
}

const DashboardContract = {
  categories,
  statuses,
  states,
  fields,
  labels,
  isDashboardItemRef,
  equal,
  check,
  scope,
  read,
  list,
  detail,
  command,
};

export {
  DashboardContract,
  categories,
  statuses,
  states,
  fields,
  labels,
  isDashboardItemRef,
  equal,
  check,
  scope,
  read,
  list,
  detail,
  command,
};
export default DashboardContract;
