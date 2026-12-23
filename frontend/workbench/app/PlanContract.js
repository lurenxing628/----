import { object, nonempty, ref48, localTime, failure } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
const own = (value, key) => Object.prototype.hasOwnProperty.call(value, key);
function parameters(scope, allowed) {
  if (!object(scope) || Object.keys(scope).some((key) => !allowed.includes(key)))
    throw failure('查询条件不对，这次没有读取计划。筛选条件没有变，请点「刷新」重试。');
  const query = { ...scope };
  for (const key of ['cursor', 'snapshot_ref']) {
    if (own(query, key) && !nonempty(query[key])) throw failure('翻页位置已失效，请回到第 1 页重新查询。');
  }
  return query;
}
function catalogScope(scope = {}) {
  const query = parameters(scope, ['collection', 'size', 'cursor', 'snapshot_ref']);
  if (!own(query, 'collection')) query.collection = 'history';
  if (!own(query, 'size')) query.size = 20;
  if (query.collection !== 'history' || !Number.isSafeInteger(query.size) || query.size < 1 || query.size > 50)
    throw failure('计划列表只能按历史版本查看，每页 1 至 50 条。这次没有读取，请点「刷新」重试。');
  return query;
}
function checkRange(query) {
  const start = own(query, 'range_start'),
    end = own(query, 'range_end');
  if (
    start !== end ||
    (start && (!localTime(query.range_start) || !localTime(query.range_end) || query.range_start >= query.range_end))
  )
    throw failure('读取的开始时间和结束时间要一起填，开始必须早于结束。请按 2026-09-13 08:30 这样填。');
}
function workspaceScope(planRef, scope = {}) {
  if (!ref48(planRef)) throw failure('这条计划记录已失效，请回到计划列表重新选择。');
  const query = parameters(scope, ['range_start', 'range_end', 'snapshot_ref']);
  checkRange(query);
  return query;
}
function snapshotScope(planRef, scope) {
  const query = workspaceScope(planRef, scope);
  if (!own(query, 'snapshot_ref')) throw failure('翻页位置已失效，请回到第 1 页重新查询。');
  return query;
}
function baselineScope(planRef, scope) {
  if (!ref48(planRef)) throw failure('这条计划记录已失效，请回到计划列表重新选择。');
  const query = parameters(scope, ['range_start', 'range_end', 'snapshot_ref', 'page', 'size']);
  if (!own(query, 'snapshot_ref')) throw failure('翻页位置已失效，请回到第 1 页重新查询。');
  checkRange(query);
  if (!own(query, 'page')) query.page = 1;
  if (!own(query, 'size')) query.size = 5000;
  if (
    !Number.isSafeInteger(query.page) ||
    query.page !== 1 ||
    !Number.isSafeInteger(query.size) ||
    query.size < 1 ||
    query.size > 5000
  )
    throw failure('原安排对照分页参数无效，请刷新后重试。');
  return query;
}
function exportScope(planRef, scope) {
  if (!ref48(planRef)) throw failure('这条计划记录已失效，请回到计划列表重新选择。');
  const query = parameters(scope, ['format', 'range_start', 'range_end', 'snapshot_ref']);
  if (!['csv', 'xlsx'].includes(query.format) || !own(query, 'snapshot_ref'))
    throw failure('导出没有拿到文件格式或当前数据版本，这次没有导出。请刷新后重新点「导出」。');
  checkRange(query);
  return query;
}
const APSPlanContract = { catalogScope, checkRange, workspaceScope, snapshotScope, baselineScope, exportScope };
export { APSPlanContract, catalogScope, checkRange, workspaceScope, snapshotScope, baselineScope, exportScope };
export default APSPlanContract;
