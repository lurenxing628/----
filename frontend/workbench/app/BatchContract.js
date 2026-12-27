import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { ref48, isDate, parseDecimalText, sameFieldValue } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
const fields = ['quantity', 'due_date', 'priority', 'ready_status', 'ready_date', 'remark'];
const fieldNames = {
  quantity: '数量',
  due_date: '交期',
  priority: '优先级',
  ready_status: '齐套状态',
  ready_date: '齐套日期',
  remark: '备注',
};
const fieldKinds = {
  quantity: 'number',
  due_date: 'trim',
  priority: 'trim',
  ready_status: 'trim',
  ready_date: 'trim',
  remark: 'trim',
};
const sameField = (key, a, b) => sameFieldValue(fieldKinds[key] || 'exact', a, b);
const fieldWritable = (entity, key) =>
  !(key === 'ready_status' && entity && entity.relationships.material_requirement_count > 0);
// 批次的写命令：删除、复制、批量修改与批量生成工序都走批量确认（bulk_confirm），拆批、撤销拆批与工序更新各有预检确认。
const actions = [
  'create',
  'update',
  'withdraw',
  'operation_update',
  'materials_update',
  'split_confirm',
  'unsplit_confirm',
  'sync_confirm',
  'bulk_confirm',
  'import_confirm',
];
// 下拉与筛选的取值顺序和叫法都来自共同词表。
const priority = Object.entries(WorkbenchTerms.batch_priorities);
const ready = Object.entries(WorkbenchTerms.ready_statuses);
const statuses = Object.entries(WorkbenchTerms.batch_statuses);
const columns = [
  { key: 'business_code', label: '批次号', defaultWidth: 120, minWidth: 80, maxWidth: 600 },
  { key: 'plan_code', label: '计划号', defaultWidth: 80, minWidth: 80, maxWidth: 600 },
  { key: 'part_no', label: '图号', defaultWidth: 110, minWidth: 66, maxWidth: 600 },
  { key: 'quantity', label: '数量', defaultWidth: 68, minWidth: 66, maxWidth: 600 },
  { key: 'due_date', label: '交期', defaultWidth: 100, minWidth: 100, maxWidth: 600 },
  { key: 'progress', label: '工序进度', defaultWidth: 104, minWidth: 100, maxWidth: 600 },
  { key: 'priority', label: '优先级', defaultWidth: 80, minWidth: 80, maxWidth: 600 },
  { key: 'ready_status', label: '齐套状态', defaultWidth: 96, minWidth: 94, maxWidth: 600 },
  { key: 'status', label: '状态', defaultWidth: 66, minWidth: 66, maxWidth: 600 },
];
const columnSpec = Object.fromEntries(columns.map((col) => [col.key, col]));
// 详情与列表行都带写入上下文（列表行只有能力与阻断原因、不带写票，也不发布拆批、撤销拆批与工序更新）：web/routes/workbench/batches.py。
function reason(ctx, action) {
  if (ctx.capabilities['batch.' + action] === true) return '';
  const blocked = ctx.blocked_reasons.find((row) => row.action === 'batch.' + action);
  return blocked ? blocked.message : '当前资料不允许此操作。';
}
function label(key, value) {
  if (key === 'due_date') return WorkbenchTerms.due_date(value);
  const options = { priority, ready_status: ready, status: statuses }[key];
  return value === null || value === undefined || value === ''
    ? '未填写'
    : options
      ? options.find((row) => row[0] === value)[1]
      : String(value);
}
// 有效齐套（display_ready_status）由后端按当前日期和物料记录算出；算不出时是 null，要去核对物料需求，显示“待核对”（与资料总览一致）。
// 字段原值（fields.ready_status、物料需求行的 ready_status）为空才是“未填写”，仍用 label。
function readyLabel(value) {
  return value === null ? '待核对' : label('ready_status', value);
}
function opTypeLabel(op) {
  const opType = op.resources.op_type;
  if (!opType) return op.label;
  const registered = WorkbenchFormat.resourceLabel(opType.business_code, opType.label);
  return op.label !== opType.label && op.label !== registered ? op.label + '（' + registered + '）' : registered;
}
// 物料数量（需求量、已有到料、分次到料）按录入精度原样显示：批次详情、物料编辑与拆批、撤销拆批预检共用这一种写法。
function amount(value) {
  return WorkbenchFormat.number(value, { exact: true });
}
// 批次在当前正式计划里的状态，带上当前正式版的版本号；还没有正式计划时版本号为空。批次详情与撤出窗共用。
function membership(value) {
  const state = WorkbenchTerms.plan_memberships[value.state];
  return value.version === null ? state + '（还没有正式计划）' : state + '（当前正式计划第 ' + value.version + ' 版）';
}
function draft(entity) {
  return entity
    ? Object.fromEntries(fields.map((key) => [key, entity.fields[key] == null ? '' : String(entity.fields[key])]))
    : {
        business_code: '',
        plan_code: '',
        part_ref: '',
        quantity: '',
        due_date: '',
        priority: 'normal',
        ready_status: 'yes',
        ready_date: '',
        remark: '',
      };
}
function admitDraft(value, original) {
  const errors = [],
    patch = {};
  // 新增时批次号与计划号都可留空，但不能都不填：批次号留空由后端按“计划号-图号”生成。只有输入框真正为空才按没填（null）提交；
  // 只填了空格、带首尾空格都原样提交，由后端按同一套编号准入拒绝，错误标在对应输入框（core/models/workbench_batch.py）。
  const codes = {};
  if (!original) {
    for (const key of ['business_code', 'plan_code']) codes[key] = value[key] === '' ? null : value[key];
    if (codes.business_code === null && codes.plan_code === null)
      errors.push({ path: 'business_code', message: '请填写批次号，或填写计划号由系统按“计划号-图号”生成批次号。' });
    if (!ref48(value.part_ref)) errors.push({ path: 'part_ref', message: '请选择图号。' });
  }
  for (const key of fields) {
    if (original && !fieldWritable(original, key)) continue;
    let next = value[key];
    if (key === 'quantity') {
      const parsed = parseDecimalText(next);
      if (original && parsed !== null && parsed === original.fields.quantity) continue;
      if (parsed === null) {
        errors.push({ path: 'fields.quantity', message: '请填写有效的数量。' });
        continue;
      }
      next = parsed;
    } else {
      if (original && sameField(key, original.fields[key], next)) continue;
      if (key.endsWith('_date')) {
        if (next === '') next = null;
        else if (!isDate(next)) {
          errors.push({ path: 'fields.' + key, message: '请按 2026-09-13 这样填写日期。' });
          continue;
        }
      } else if (key === 'remark') {
        next = next.trim();
        if (next === '') next = null;
      }
    }
    patch[key] = next;
  }
  if (errors.length) return { body: null, errors };
  return { body: original ? { fields: patch } : { ...codes, part_ref: value.part_ref, fields: patch }, errors };
}
const APSBatchContract = {
  reason,
  readyLabel,
  opTypeLabel,
  amount,
  membership,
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
  columns,
  columnSpec,
};

export {
  APSBatchContract,
  reason,
  readyLabel,
  opTypeLabel,
  amount,
  membership,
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
  columns,
  columnSpec,
};
export default APSBatchContract;
