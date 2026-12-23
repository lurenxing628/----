import Hours from './shared/hours.js';
import { object, ref48, isDate, localTime, failure } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
// 本文件另外保证：报工精确工时已解析成 shared/hours.js 的精确量。
const own = (o, k) => Object.prototype.hasOwnProperty.call(o, k);
const scalarKeys = [
  'range_start',
  'range_end',
  'plan_finish_date_from',
  'plan_finish_date_to',
  'resource_type',
  'resource_ref',
  'task_ref',
];
const allowedKeys = ['plan_ref', 'source', ...scalarKeys, 'batch_ids'];
// 页面查看范围只在这里准入一次（入口与应用范围），准入后原样作为页面范围使用：不带 plan_ref 是跟随当前最新正式计划，带着就是所看的那一版；
// 来源任务 task_ref 属于某一版计划，只能和 plan_ref 一起出现。读取与导出的请求范围是这份页面范围叠上真实 plan_ref
// （绑定计划就是它自己的，跟随态取当次读到的最新正式计划），不再重新准入。
function scope(value) {
  if (!object(value) || Reflect.ownKeys(value).some((key) => !allowedKeys.includes(key)))
    throw failure('现场实际甘特的查询范围里有不认识的项，没有忽略来源条件。');
  if ((own(value, 'plan_ref') && !ref48(value.plan_ref)) || (own(value, 'source') && value.source !== 'production'))
    throw failure('请选择有效的生产计划。');
  if (own(value, 'task_ref') && !own(value, 'plan_ref')) throw failure('来源范围缺少计划，请选择计划。');
  for (const [start, end, dateOnly] of [
    ['range_start', 'range_end', false],
    ['plan_finish_date_from', 'plan_finish_date_to', true],
  ]) {
    const hasStart = own(value, start),
      hasEnd = own(value, end);
    if (
      hasStart !== hasEnd ||
      (hasStart &&
        (!(dateOnly ? isDate : localTime)(value[start]) ||
          !(dateOnly ? isDate : localTime)(value[end]) ||
          (dateOnly ? value[start] > value[end] : value[start] >= value[end])))
    )
      throw failure('起止范围不完整或时间无效。');
  }
  if (
    own(value, 'resource_type') !== own(value, 'resource_ref') ||
    (own(value, 'resource_ref') &&
      (!['machine', 'operator'].includes(value.resource_type) || !ref48(value.resource_ref)))
  )
    throw failure('资源范围不完整。');
  if (
    own(value, 'batch_ids') &&
    (!Array.isArray(value.batch_ids) ||
      value.batch_ids.some((v) => typeof v !== 'string' || !v.trim()) ||
      new Set(value.batch_ids).size !== value.batch_ids.length)
  )
    throw failure('批次范围无效。');
  if (own(value, 'task_ref') && !ref48(value.task_ref)) throw failure('来源任务编号无效。');
  return value;
}
// 报工精确工时只在这里准入一次：规范十进制串解析成 shared/hours.js 的精确量，未知仍为 null；之后的分组合计只用这个精确量。
function admittedReport(report) {
  const text = report.effective_processing_hours_exact;
  if (text === null) return report;
  const exact = Hours.parseHours(text);
  if (!exact) throw failure('读到的报工工时格式不对，请刷新重试。');
  return { ...report, effective_processing_hours_exact: exact };
}
function workspace(result) {
  const d = result.data;
  const items = d.items.map((item) => ({
    ...item,
    execution: { ...item.execution, reports: item.execution.reports.map(admittedReport) },
  }));
  return { ...result, data: { ...d, items } };
}
const ActualGanttContract = { scope, workspace };
export { ActualGanttContract, scope, workspace };
export default ActualGanttContract;
