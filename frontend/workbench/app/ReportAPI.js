import T from './shared/network/transport.js';
import { ref48, failure } from './shared/contract/kit.js';
import {
  DEFAULT_REPORT_TOPIC as defaultTopic,
  REPORT_TOPIC_DEFS as topicDefs,
  REPORT_TOPIC_SORTS as sorts,
} from './shared/generated/workbench-terms.generated.js';

const ROOT = '/api/workbench/v1/';
const topics = Object.freeze(topicDefs.map((item) => item.key));
const topicLabels = Object.freeze(Object.fromEntries(topicDefs.map((item) => [item.key, item.label])));
const scopeKeys = [
  'source',
  'plan_ref',
  'plan_finish_date_from',
  'plan_finish_date_to',
  'batch_ref',
  'resource_type',
  'resource_ref',
  'actual_machine_ref',
  'actual_operator_ref',
  'query',
  'focus',
];

// 报表只读当前正式计划，后端 plan_ref 留空就跟随最新正式版本，所以页面筛选里没有计划版本：
// 页面状态、页面快照、清除筛选和跨页钻取都只带 filterScope；导航与筛选准入 scope() 收到 plan_ref 直接拒绝（后端导航启动同样拒绝）。
// 读回的范围 requestScope(data.scope) 含所读计划，只给这一页会话里的导出、工序详情和其他报表绑定所读版本。
const filterKeys = scopeKeys.filter((key) => key !== 'plan_ref');

function pick(value, keys) {
  const result = { source: 'production' };
  keys.forEach((key) => {
    if (value[key] !== undefined && value[key] !== null && value[key] !== '') result[key] = value[key];
  });
  return result;
}

const requestScope = (value) => pick(value, scopeKeys);
const filterScope = (value) => pick(value, filterKeys);

function scope(value = {}) {
  if (
    !value ||
    typeof value !== 'object' ||
    Array.isArray(value) ||
    Object.keys(value).some((key) => key !== 'kind' && !filterKeys.includes(key)) ||
    ('kind' in value && value.kind !== undefined && value.kind !== 'execution_analysis')
  )
    throw failure('传入范围里有本页不支持的条件，请重新选择筛选范围。');
  return filterScope(value);
}

function table(value = {}, topic = defaultTopic) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw failure('报表查看状态无效，请重新打开报表。');
  const result = {
    topic,
    page: value.page === undefined ? 1 : value.page,
    size: value.size === undefined ? 20 : value.size,
    sort: value.sort === undefined ? sorts[topic][0] : value.sort,
    direction: value.direction === undefined ? 'asc' : value.direction,
  };
  if (
    (value.topic !== undefined && value.topic !== topic) ||
    !Number.isSafeInteger(result.page) ||
    result.page < 1 ||
    ![10, 20, 50].includes(result.size) ||
    !sorts[topic].includes(result.sort) ||
    !['asc', 'desc'].includes(result.direction)
  )
    throw failure('报表专题、排序或分页无效，请重新选择。');
  return result;
}

function read(input, signal) {
  return T.read(ROOT + 'analytics', input, { signal, timeout: 20000 });
}

async function detail(ref, input, signal) {
  if (!ref48(ref)) throw failure('所选工序无效，请重新选择。');
  return T.read(ROOT + 'analytics/operations/' + ref, input, { signal, timeout: 20000 });
}

// kind 来自报表下拉框的四个固定选项。
function catalog(kind, input, signal) {
  return T.read(ROOT + 'reports/' + kind, input, { signal, timeout: 20000 });
}

// 导出地址可能来自后端的 exports.url，这里核对它属于报表导出。
async function download(path, input, signal) {
  if (!/^\/api\/workbench\/v1\/(analytics|reports\/(overdue|utilization|downtime|official-review))\/export$/.test(path))
    throw failure('导出地址无效，请刷新后重试。');
  const file = await T.download(path, input, { signal, timeout: 20000, types: [T.types[input.format]] });
  if (input.as_of && file.header('X-Workbench-As-Of') !== input.as_of)
    throw failure('导出的数据时间不一致，文件没有保存，请刷新后重试。', { code: 'snapshot_stale' });
  if (signal && signal.aborted) {
    const aborted = new Error('导出已取消');
    aborted.name = 'AbortError';
    throw aborted;
  }
  T.saveBlob(file.filename, file.blob);
  return { filename: file.filename };
}

const ReportAPI = {
  read,
  detail,
  catalog,
  download,
  scope,
  requestScope,
  filterScope,
  table,
  defaultTopic,
  topicDefs,
  topics,
  topicLabels,
  sorts,
};

export {
  ReportAPI,
  read,
  detail,
  catalog,
  download,
  scope,
  requestScope,
  filterScope,
  table,
  defaultTopic,
  topicDefs,
  topics,
  topicLabels,
  sorts,
};
export default ReportAPI;
