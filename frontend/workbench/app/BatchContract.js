import WorkbenchTerms from './WorkbenchTerms.js';
import { ref48, isDate, parseDecimalText, isBlankPySpace, hasSurroundingPySpace, sameFieldValue } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
const fields = ['quantity', 'due_date', 'priority', 'ready_status', 'ready_date', 'remark'];
const fieldNames = { quantity: '数量', due_date: '交期', priority: '优先级', ready_status: '齐套显示', ready_date: '齐套日期', remark: '备注' };
const fieldKinds = { quantity: 'number', due_date: 'trim', priority: 'trim', ready_status: 'trim', ready_date: 'trim', remark: 'trim' };
const sameField = (key, a, b) => sameFieldValue(fieldKinds[key] || 'exact', a, b);
const fieldWritable = (entity, key) => !(key === 'ready_status' && entity && entity.relationships.material_requirement_count > 0);
const actions = ['create', 'update', 'delete', 'operation_update', 'materials_update', 'split_confirm', 'sync_confirm', 'bulk_confirm', 'import_confirm'];
// 下拉与筛选的取值顺序和叫法都来自共同词表。
const priority = Object.entries(WorkbenchTerms.batch_priorities);
const ready = Object.entries(WorkbenchTerms.ready_statuses);
const statuses = Object.entries(WorkbenchTerms.batch_statuses);
const columns = [['business_code', '批次号', 155], ['part_no', '图号', 190], ['quantity', '数量', 80], ['due_date', '交期', 140],
  ['progress', '工序进度', 170], ['priority', '优先级', 115], ['ready_status', '齐套显示', 120], ['status', '状态', 115]];
// 详情与列表行都带写入上下文（列表行只有能力与阻断原因、不带写票）：web/routes/workbench/batches.py。
function reason(ctx, action) {
  if (ctx.capabilities['batch.' + action] === true) return '';
  const blocked = ctx.blocked_reasons.find(row => row.action === 'batch.' + action);
  return blocked ? blocked.message : '当前资料不允许此操作。';
}
function label(key, value) {
  if (key === 'due_date') return WorkbenchTerms.due_date(value);
  const options = { priority, ready_status: ready, status: statuses }[key];
  return value === null || value === undefined || value === '' ? '未填写' : options ? options.find(row => row[0] === value)[1] : String(value);
}
// 有效齐套（display_ready_status）由后端按当前日期和物料记录算出；算不出时是 null，要去核对物料需求，显示“待核对”（与资料总览一致）。
// 字段原值（fields.ready_status、物料需求行的 ready_status）为空才是“未填写”，仍用 label。
function readyLabel(value) { return value === null ? '待核对' : label('ready_status', value); }
function draft(entity) {
  return entity ? Object.fromEntries(fields.map(key => [key, entity.fields[key] == null ? '' : String(entity.fields[key])]))
    : { business_code: '', part_ref: '', quantity: '', due_date: '', priority: 'normal', ready_status: 'yes', ready_date: '', remark: '' };
}
function admitDraft(value, original) {
  const errors = [], patch = {};
  if (!original) {
    if (isBlankPySpace(value.business_code)) errors.push({ path: 'business_code', message: '请填写批次号。' });
    else if (hasSurroundingPySpace(value.business_code)) errors.push({ path: 'business_code', message: '批次号不能有首尾空格，请重新输入。' });
    if (!ref48(value.part_ref)) errors.push({ path: 'part_ref', message: '请选择图号。' });
  }
  for (const key of fields) {
    if (original && !fieldWritable(original, key)) continue;
    let next = value[key];
    if (key === 'quantity') {
      const parsed = parseDecimalText(next);
      if (original && parsed !== null && parsed === original.fields.quantity) continue;
      if (parsed === null) { errors.push({ path: 'fields.quantity', message: '请填写有效的数量。' }); continue; }
      next = parsed;
    } else {
      if (original && sameField(key, original.fields[key], next)) continue;
      if (key.endsWith('_date')) {
        if (next === '') next = null;
        else if (!isDate(next)) { errors.push({ path: 'fields.' + key, message: '请按 2026-09-13 这样填写日期。' }); continue; }
      } else if (key === 'remark') {
        next = next.trim();
        if (next === '') next = null;
      }
    }
    patch[key] = next;
  }
  if (errors.length) return { body: null, errors };
  return { body: original ? { fields: patch } : { business_code: value.business_code, part_ref: value.part_ref, fields: patch }, errors };
}
const APSBatchContract = { reason, readyLabel, label, draft, admitDraft, fields, fieldNames, fieldKinds, sameField, fieldWritable, actions, priority, ready, statuses, columns };

export {
  APSBatchContract,
  reason,
  readyLabel,
  label,
  draft,
  admitDraft,
  fields,
  fieldNames,
  fieldKinds,
  sameField,
  fieldWritable,
  actions,
  priority,
  ready,
  statuses,
  columns
};
export default APSBatchContract;
