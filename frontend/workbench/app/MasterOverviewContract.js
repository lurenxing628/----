import { object, ref48, failure } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
const domains = [
  ['part', '零件'],
  ['route', '工艺路线'],
  ['opType', '工种'],
  ['equipment', '设备'],
  ['personnel', '人员'],
  ['material', '物料'],
  ['supplier', '供应商'],
  ['calendar', '日历配置'],
];
const statuses = { attention: '待维护', checked: '已检查', inactive: '停用', unknown: '未检查' };
const domainIds = domains.map((row) => row[0]),
  statusKeys = Object.keys(statuses);
const defaults = {
  view: 'issues',
  domain: 'all',
  status: 'all',
  query: '',
  sort: 'issue_count',
  direction: 'desc',
  size: 20,
  column_filters: {},
};
// 列宽同时决定表格最小宽度和宽屏分配比例。待维护项的 714px 包含右边 64px 维护列。
const common = [
  ['business_code', '编号', 125],
  ['label', '名称', 114],
  ['domain', '资料类别', 98],
];
const columns = {
  entities: common.concat([
    ['status', '检查状态', 98],
    ['filled_fields', '已填项', 86],
    ['checked_fields', '检查项', 86],
    ['relation_count', '关联项', 86],
    ['issue_count', '待维护项', 98],
    ['summary', '检查结果', 145],
  ]),
  issues: common.concat([
    ['title', '待维护项', 108],
    ['evidence', '当前记录', 205],
  ]),
};
const INVALID = '读到的基础资料不完整，请刷新后重试。';
function scope(value) {
  if (!object(value) || Object.keys(value).some((key) => !Object.hasOwnProperty.call(defaults, key)))
    throw failure('基础资料的筛选条件不正确，当前筛选没有变化。请重新选择。');
  if (value.column_filters !== undefined && !object(value.column_filters))
    throw failure('列筛选条件格式不对，当前筛选没有变化。请重新填写。');
  const result = { ...defaults, ...value, column_filters: { ...value.column_filters } };
  if (
    !['issues', 'entities'].includes(result.view) ||
    (result.domain !== 'all' && !domainIds.includes(result.domain)) ||
    (result.status !== 'all' && !statusKeys.includes(result.status)) ||
    ![20, 50, 100].includes(result.size) ||
    !['business_code', 'label', 'issue_count', 'relation_count'].includes(result.sort) ||
    !['asc', 'desc'].includes(result.direction) ||
    typeof result.query !== 'string' ||
    result.query.length > 1000
  )
    throw failure('基础资料的筛选范围无效，当前筛选没有变化。请重新选择。');
  const allowed = columns[result.view]
    .map((row) => row[0])
    .concat(result.view === 'issues' ? ['status', 'action', 'rule'] : []);
  if (
    Object.keys(result.column_filters).some(
      (key) =>
        !allowed.includes(key) ||
        typeof result.column_filters[key] !== 'string' ||
        result.column_filters[key].length > 1000,
    )
  )
    throw failure('列筛选条件无效，当前筛选没有变化。请重新填写。');
  return result;
}
function target(value) {
  if (!object(value) || !['process', 'batches'].includes(value.view) || !object(value.context))
    throw failure('维护目标不完整。');
  const c = value.context;
  if (value.view === 'batches') {
    if (!ref48(c.entity_ref)) throw failure('这条批次记录已失效，请重新选择。');
    return value;
  }
  if (
    c.source !== 'production' ||
    !['material', 'op_type', 'machine', 'operator', 'supplier', 'part', 'calendar'].includes(c.kind)
  )
    throw failure('维护目标的来源或类型不正确，页面没有跳转。请刷新后重试。');
  if (value.unavailable_reason !== undefined) {
    if (typeof value.unavailable_reason !== 'string' || !value.unavailable_reason) throw failure(INVALID);
    return value;
  }
  if (c.kind === 'calendar') {
    if (
      typeof c.month !== 'string' ||
      !/^\d{4}-\d{2}$/.test(c.month) ||
      typeof c.date !== 'string' ||
      !/^\d{4}-\d{2}-\d{2}$/.test(c.date)
    )
      throw failure('工作日历的定位日期不正确，页面没有跳转。请刷新后重试。');
  } else if (!ref48(c.entity_ref)) throw failure('这条记录已失效，请重新选择。');
  if (c.category !== undefined && (c.kind !== 'op_type' || !['internal', 'external'].includes(c.category)))
    throw failure('工种类别不正确。');
  if (c.stage !== undefined && !['route', 'source', 'hours'].includes(c.stage)) throw failure('工艺阶段不正确。');
  for (const key of ['template_operation_ref', 'template_external_group_ref'])
    if (c[key] !== undefined && !ref48(c[key])) throw failure('模板定位编号不正确，页面没有跳转。请刷新后重试。');
  return value;
}
function value(input) {
  if (input === null || input === undefined) return '未知';
  if (Array.isArray(input)) return input.length ? input.map(value).join('、') : '无';
  if (object(input)) {
    const keys = Object.keys(input);
    return keys.length ? keys.map((key) => key + '：' + value(input[key])).join('；') : '无';
  }
  return String(input);
}
function cell(item, column) {
  if (column === 'domain') return domains.find((row) => row[0] === item.domain)[1];
  if (column === 'status') return statuses[item.status];
  return value(item[column]);
}
const APSMasterOverviewContract = { domains, statuses, columns, scope, target, value, cell };

export { APSMasterOverviewContract, domains, statuses, columns, scope, target, value, cell };
export default APSMasterOverviewContract;
