import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { ref48, isDate, parseDecimalText, sameFieldValue, sameNumText, sameTrimText } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，元信息在 .meta（as_of 及按需 source_stamp）。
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
function approxLabel(frac) {
  return frac.length <= 15 ? frac : '精确约值';
}
function approxAmount(val, frac) {
  if (frac !== null && frac !== undefined) {
    return val === 0 ? '<0.000001' : `≈ ${amount(val)}`;
  }
  return amount(val);
}
function approxTitle(frac) {
  return frac !== null && frac !== undefined
    ? `拆批精确份额：${approxLabel(frac)}（未手工改写时系统按精确份额计算齐套与撤拆）`
    : undefined;
}
function sameExactCell(valA, fracA, valB, fracB) {
  const exactA = fracA !== null && fracA !== undefined;
  const exactB = fracB !== null && fracB !== undefined;
  if (exactA !== exactB) return false;
  if (exactA) return fracA === fracB;
  return sameNumText(valA, valB);
}
function sameArrival(a, b) {
  return (
    sameTrimText(a.arrival_date, b.arrival_date) &&
    sameExactCell(a.quantity, a.quantity_fraction, b.quantity, b.quantity_fraction)
  );
}
function sameArrivals(listA, listB) {
  if (listA.length !== listB.length) return false;
  const byKeyB = new Map(listB.map((x) => [x.arrival_key, x]));
  return listA.every((item) => {
    const peer = byKeyB.get(item.arrival_key);
    return peer !== undefined && sameArrival(item, peer);
  });
}
function mergeTextScalar(localVal, prevVal, freshVal, conflicts, label) {
  const localChanged = !sameTrimText(localVal, prevVal);
  const freshChanged = !sameTrimText(freshVal, prevVal);
  if (localChanged && !freshChanged) return localVal;
  if (localChanged && freshChanged && !sameTrimText(localVal, freshVal)) conflicts.push(label);
  return freshVal;
}
function mergeExactScalar(localVal, localFrac, prevVal, prevFrac, freshVal, freshFrac, conflicts, label) {
  const localChanged = !sameExactCell(localVal, localFrac, prevVal, prevFrac);
  const freshChanged = !sameExactCell(freshVal, freshFrac, prevVal, prevFrac);
  if (localChanged && !freshChanged) return { value: localVal, fraction: localFrac };
  if (localChanged && freshChanged && !sameExactCell(localVal, localFrac, freshVal, freshFrac)) conflicts.push(label);
  return { value: freshVal, fraction: freshFrac };
}
function mergeArrivalsByKey(localArrivals, prevArrivals, freshArrivals, name, conflicts) {
  const prevByKey = new Map(prevArrivals.map((x) => [x.arrival_key, x]));
  const localByKey = new Map(localArrivals.filter((x) => x.arrival_key !== null).map((x) => [x.arrival_key, x]));
  const freshByKey = new Map(freshArrivals.map((x) => [x.arrival_key, x]));
  const merged = [];
  for (const fresh of freshArrivals) {
    const key = fresh.arrival_key;
    const prev = prevByKey.get(key);
    const local = localByKey.get(key);
    if (!prev) {
      merged.push(fresh);
      continue;
    }
    if (!local) {
      if (!sameArrival(fresh, prev)) {
        merged.push(fresh);
        conflicts.push(`${name} 分批到料（${fresh.arrival_date}）在最新资料中已有改动，已取消移除`);
      }
      continue;
    }
    const arrival_date = mergeTextScalar(
      local.arrival_date,
      prev.arrival_date,
      fresh.arrival_date,
      conflicts,
      `${name} 分批到料日期（${prev.arrival_date}）`,
    );
    const qty = mergeExactScalar(
      local.quantity,
      local.quantity_fraction,
      prev.quantity,
      prev.quantity_fraction,
      fresh.quantity,
      fresh.quantity_fraction,
      conflicts,
      `${name} 分批到料数量（${prev.arrival_date}）`,
    );
    merged.push({ ...fresh, arrival_date, quantity: qty.value, quantity_fraction: qty.fraction });
  }
  for (const [key, local] of localByKey.entries()) {
    const prev = prevByKey.get(key);
    if (!freshByKey.has(key) && prev && !sameArrival(local, prev)) {
      conflicts.push(`${name} 分批到料（${prev.arrival_date}）已被删除`);
    }
  }
  for (const localNew of localArrivals) {
    if (localNew.arrival_key === null) merged.push(localNew);
  }
  return merged;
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
  approxLabel,
  approxAmount,
  approxTitle,
  sameExactCell,
  sameArrival,
  sameArrivals,
  mergeTextScalar,
  mergeExactScalar,
  mergeArrivalsByKey,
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
  approxLabel,
  approxAmount,
  approxTitle,
  sameExactCell,
  sameArrival,
  sameArrivals,
  mergeTextScalar,
  mergeExactScalar,
  mergeArrivalsByKey,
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
