import { object, nonempty, ref48, localTime, localSecond, failure } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，元信息在 .meta（as_of 及按需 source_stamp）。
const own = (value, key) => Object.prototype.hasOwnProperty.call(value, key);
function parameters(scope, allowed) {
  if (!object(scope) || Object.keys(scope).some((key) => !allowed.includes(key)))
    throw failure('查询条件无效，请点「刷新」重试。');
  const query = { ...scope };
  if (own(query, 'cursor') && !nonempty(query.cursor)) throw failure('翻页位置已失效，请回到第 1 页重新查询。');
  if (own(query, 'as_of') && !localSecond(query.as_of)) throw failure('当前计划数据已过期，请点「刷新」后重试。');
  if (own(query, 'source_stamp') && !nonempty(query.source_stamp))
    throw failure('当前计划数据已过期，请点「刷新」后重试。');
  return query;
}
function catalogScope(scope = {}) {
  const query = parameters(scope, ['collection', 'size', 'cursor']);
  if (!own(query, 'collection')) query.collection = 'history';
  if (!own(query, 'size')) query.size = 20;
  if (query.collection !== 'history' || !Number.isSafeInteger(query.size) || query.size < 1 || query.size > 50)
    throw failure('计划列表每页最多 50 条，请点「刷新」重试。');
  return query;
}
function checkRange(query) {
  const start = own(query, 'range_start'),
    end = own(query, 'range_end');
  if (
    start !== end ||
    (start && (!localTime(query.range_start) || !localTime(query.range_end) || query.range_start >= query.range_end))
  )
    throw failure('开始时间和结束时间需要同时填写，且开始早于结束（例如 2026-09-13 08:30）。');
}
function workspaceScope(planRef, scope = {}) {
  if (!ref48(planRef)) throw failure('这条计划记录已失效，请回到计划列表重新选择。');
  const query = parameters(scope, ['range_start', 'range_end']);
  checkRange(query);
  return query;
}
function baselineScope(planRef, scope = {}) {
  if (!ref48(planRef)) throw failure('这条计划记录已失效，请回到计划列表重新选择。');
  const query = parameters(scope, ['range_start', 'range_end', 'page', 'size']);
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
  const query = parameters(scope, ['format', 'range_start', 'range_end', 'as_of', 'source_stamp']);
  if (!['csv', 'xlsx'].includes(query.format) || !own(query, 'as_of') || !own(query, 'source_stamp'))
    throw failure('请先选择导出格式，或点「刷新」后重新导出。');
  checkRange(query);
  return query;
}
const APSPlanContract = { catalogScope, checkRange, workspaceScope, baselineScope, exportScope };
export { APSPlanContract, catalogScope, checkRange, workspaceScope, baselineScope, exportScope };
export default APSPlanContract;
