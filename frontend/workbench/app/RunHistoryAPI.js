import T from './shared/network/transport.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { object, isDate, checker } from './shared/contract/kit.js';

const states = Object.keys(WorkbenchTerms.run_statuses);
const count = (v) => Number.isSafeInteger(v) && v >= 0;
const check = checker('读到的排产记录数据不完整，请刷新重试。', { code: 'invalid_response' });
const queryKeys = ['page', 'size', 'state', 'accepted_from', 'accepted_to', 'sort', 'order'];
function scope(query = {}) {
  check(
    object(query) && Object.keys(query).every((k) => queryKeys.includes(k)),
    '查询条件无效，请从侧栏重新打开排产记录。',
  );
  const q = { page: 1, size: 20, state: 'all', sort: 'accepted_at', order: 'desc', ...query };
  check(
    count(q.page) &&
      q.page >= 1 &&
      q.page <= 1000000 &&
      count(q.size) &&
      q.size >= 1 &&
      q.size <= 50 &&
      ['all', ...states].includes(q.state) &&
      ['accepted_at', 'started_at', 'finished_at'].includes(q.sort) &&
      ['asc', 'desc'].includes(q.order),
    '筛选、排序或翻页条件无效，请重新设置后查询。',
  );
  if (q.accepted_from !== undefined || q.accepted_to !== undefined)
    check(
      isDate(q.accepted_from) && isDate(q.accepted_to) && q.accepted_from <= q.accepted_to,
      '提交日期要成对填写，起日不能晚于止日。',
    );
  Object.keys(q).forEach((k) => {
    if (q[k] === undefined) delete q[k];
  });
  return q;
}
function returnContext(query) {
  return { ...query };
}
function catalog(query, signal) {
  return T.read('/api/workbench/v1/scheduling/runs', query, { signal, timeout: 60000 });
}
const RunHistoryAPI = { catalog, check, scope, returnContext };
export { RunHistoryAPI, catalog, check, scope, returnContext };
export default RunHistoryAPI;
