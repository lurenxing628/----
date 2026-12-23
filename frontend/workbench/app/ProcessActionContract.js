import M from './ResourceTableFilterModel.js';
import { failure, hasSurroundingPySpace, isBlankPySpace, object, ref48, token32 } from './shared/contract/kit.js';

const fields = {
  business_code: '图号',
  label: '零件名称',
  route_raw: '原始路线',
  route_parsed: '路线解析标记',
  remark: '备注',
  operation_count: '工序数量',
  external_group_count: '外协组数量',
};
function scope(value) {
  const result = { query: value.query, sort: value.sort, column_filters: M.rules(value.column_filters) };
  if (value.stage) result.stage = value.stage;
  return result;
}
// 列面候选按除本列外的范围读：不带排序；去掉本列筛选用自己复制出的筛选对象，不动页面范围。
function facetScope(value, column) {
  const column_filters = { ...value.column_filters };
  delete column_filters[column];
  return { query: value.query, column_filters, ...(value.stage ? { stage: value.stage } : {}) };
}
function selection(refs, allowEmpty = false) {
  if (!Array.isArray(refs) || (!allowEmpty && !refs.length) || !refs.every(ref48) || new Set(refs).size !== refs.length)
    throw failure('请重新选择零件；不能用图号代替原零件记录。');
  return refs;
}
function listContext(request) {
  if (
    !request ||
    !token32(request.snapshot_ref) ||
    !Number.isSafeInteger(request.page_size) ||
    request.page_size < 1 ||
    request.page_size > 200
  )
    throw failure('请先刷新零件列表，再操作。');
  return { scope: request.scope, snapshot_ref: request.snapshot_ref, page_size: request.page_size };
}
function deleteBody(request) {
  return { ...listContext(request), refs: selection(request.refs) };
}
function matchOpTypesBody(request) {
  return { ...listContext(request), refs: selection(request.refs, true) };
}
function reassignSupplierBody(request, fromSupplierRef, toSupplierRef) {
  if (!ref48(fromSupplierRef)) throw failure('请选择原供应商。');
  if (!ref48(toSupplierRef)) throw failure('请选择新供应商。');
  if (fromSupplierRef === toSupplierRef) throw failure('新供应商不能与原供应商相同。');
  return {
    ...listContext(request),
    refs: selection(request.refs),
    from_supplier_ref: fromSupplierRef,
    to_supplier_ref: toSupplierRef,
  };
}
function createInput(draft) {
  const errors = [],
    value = { business_code: draft.business_code, label: draft.label.trim() };
  if (isBlankPySpace(draft.business_code)) errors.push({ path: 'business_code', message: '请填写图号。' });
  else if (hasSurroundingPySpace(draft.business_code))
    errors.push({ path: 'business_code', message: '图号不能有首尾空格，请重新输入。' });
  if (!value.label) errors.push({ path: 'label', message: '请填写零件名称。' });
  ['route_raw', 'remark'].forEach((key) => {
    if (draft[key] !== '') value[key] = draft[key];
  });
  if (errors.length) throw failure('请核对新增零件的内容。', { fields: errors });
  return value;
}
function createReason(context) {
  if (!object(context) || !token32(context.write_token)) return '现在不能新增零件，请刷新列表后重试。';
  return '';
}
function blocked(result) {
  if (!result) return '请先完成预检。';
  return !result.data.can_confirm ? '预检含有不能提交的行，本次全部不提交。' : '';
}
const APSProcessActions = {
  fields,
  scope,
  facetScope,
  selection,
  listContext,
  deleteBody,
  matchOpTypesBody,
  reassignSupplierBody,
  createInput,
  createReason,
  blocked,
};

export {
  APSProcessActions,
  fields,
  scope,
  facetScope,
  selection,
  listContext,
  deleteBody,
  matchOpTypesBody,
  reassignSupplierBody,
  createInput,
  createReason,
  blocked,
};
export default APSProcessActions;
