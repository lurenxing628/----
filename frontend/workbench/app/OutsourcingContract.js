import T from './shared/network/transport.js';
import {
  object,
  nonempty,
  ref48,
  localSecond,
  normalizeSecondText,
  sameSecondText,
  checker,
  commandReceipt,
} from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
const BASE = '/api/workbench/v1/outsourcing';
const states = {
  in_transit: '在途',
  partially_returned: '部分回厂',
  returned: '已回厂',
  awaiting_confirmation: '待确认',
};
// 还没有到货时能直接选的确认状态；部分回厂与已回厂由累计到货件数推出，不在表单里直接选。
const recordableStates = ['in_transit', 'awaiting_confirmation'];
// 一条登记最新记录的物流事实（core/services/workbench/outsourcing/projection.py::values），按显示顺序。
const fields = ['sent', 'planned', 'confirmedState', 'returned_quantity', 'last_arrival_at', 'returned'];
const labels = {
  sent: '实际发出',
  planned: '计划回厂',
  confirmedState: '确认状态',
  returned_quantity: '已回件数',
  last_arrival_at: '最近到货',
  returned: '全部回厂',
};
const INVALID = '外协读到的数据不完整，请刷新后重试。';
const check = checker(INVALID);

function stamp(v) {
  const s = typeof v === 'string' && v.length === 16 ? v + ':00' : v;
  check(localSecond(s), '请按 2026-09-13 08:30 这样填写日期和时间。');
  return s;
}
// 件数框的文字：整数照数字提交，其余原样提交，由后端按字段指出“请填正整数”。
function whole(v) {
  const s = v.trim();
  return /^[0-9]+$/.test(s) ? Number(s) : s;
}

// 基于工厂本地秒级时间按自然日推算预计回厂（纯 UTC 日历算术，不受浏览器夏令时影响，支持整天与小数天 ext_days）。
function addCalendarDays(value, days) {
  const normalized = normalizeSecondText(value);
  if (!localSecond(normalized) || typeof days !== 'number' || !Number.isFinite(days) || days <= 0) return '';
  const [year, month, day, hour, minute, second] = normalized.split(/[-T:]/).map(Number);
  const shifted = new Date(Date.UTC(year, month - 1, day, hour, minute, second) + Math.round(days * 86400) * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return (
    String(shifted.getUTCFullYear()).padStart(4, '0') +
    '-' +
    pad(shifted.getUTCMonth() + 1) +
    '-' +
    pad(shifted.getUTCDate()) +
    'T' +
    pad(shifted.getUTCHours()) +
    ':' +
    pad(shifted.getUTCMinutes()) +
    ':' +
    pad(shifted.getUTCSeconds())
  );
}

function memberConflict(first, row) {
  if (!first) return '';
  if (first.batch_ref !== row.batch_ref) return '不同批次';
  if (first.supplier_ref !== row.supplier_ref) return '不同外协供应商';
  if (first.piece !== row.piece) return '不同分件';
  return '';
}

// 有效工艺周期快捷推算（同源消费后端冻结 BatchExternalContexts）：
// - 单工序模式（selected.length === 1）：只要该工序有正的有效工艺周期（独立工序或单选合并段内一道工序）均提供；
// - 合并发出模式（kind === 'merged' && selected.length >= 2）：仅当全部已选工序同属同一批次、同一分件、同一外协供应商的
//   同一个有效冻结 merge_mode=='merged' 工艺段（同一非空 external_group_ref 且有效周期 > 0）时提供；跨段或临时拼车不猜和。
function processExtDays(kind, selected) {
  if (!selected.length) return null;
  const first = selected[0];
  if (first.ext_days === null) return null;
  if (kind === 'single') return selected.length === 1 ? first.ext_days : null;
  if (kind !== 'merged' || selected.length < 2 || !first.external_group_ref) return null;
  const groupRef = first.external_group_ref;
  return selected.every(
    (row) => !memberConflict(first, row) && row.external_group_ref === groupRef && row.ext_days === first.ext_days,
  )
    ? first.ext_days
    : null;
}

// 填了到货件数或到货时间就是登记一次到货：件数、到货时间和是否同步生成完工报工三项一起提交。
function arriving(draft) {
  return draft.arrival_quantity.trim() !== '' || draft.arrival_at !== '';
}
// 还没有到货（新增登记，或已登记 0 件）且这次不登记到货、不更正件数时，才直接选确认状态。
function choosesState(draft, item) {
  return !arriving(draft) && !draft.correctCount && (!item || item.returned_quantity === 0);
}
// 已有登记改了发出、计划回厂、到货前状态或回厂件数，要写更正原因（与后端同一判断）；正向登记与到货不写原因。
function corrected(draft, item) {
  if (!item) return false;
  return (
    !sameSecondText(draft.sent, item.sent) ||
    !sameSecondText(draft.planned, item.planned) ||
    (choosesState(draft, item) && draft.confirmedState !== item.confirmedState) ||
    (draft.correctCount &&
      (whole(draft.returned_quantity) !== item.returned_quantity ||
        !sameSecondText(draft.last_arrival_at, item.last_arrival_at)))
  );
}

function target(t) {
  check(
    object(t) &&
      ['single', 'merged'].includes(t.kind) &&
      ref48(t.batch_ref) &&
      ref48(t.supplier_ref) &&
      Array.isArray(t.operation_refs) &&
      t.operation_refs.length >= 1 &&
      t.operation_refs.length <= 200 &&
      t.operation_refs.every(ref48) &&
      new Set(t.operation_refs).size === t.operation_refs.length &&
      (t.kind === 'single') === (t.operation_refs.length === 1),
    '单工序要选 1 道，合并发出至少选 2 道，而且不能重复。',
  );
  return {
    kind: t.kind,
    batch_ref: t.batch_ref,
    supplier_ref: t.supplier_ref,
    operation_refs: t.operation_refs.slice().sort(),
  };
}

function input(draft, selected, item) {
  // 表单只把日期时间与件数转成提交形状、核经办人必填；时间先后、件数与状态推导、原因是否必填由后端校验，422 带字段路径。
  const p = { declared_operator: draft.declared_operator.trim() };
  check(p.declared_operator, '请填写经办人。');
  const reason = draft.reason.trim(),
    sent = stamp(draft.sent),
    planned = stamp(draft.planned);
  if (reason) p.reason = reason;
  if (item) {
    p.outsourcing_ref = item.outsourcing_ref;
    if (sent !== item.sent) p.sent = sent;
    if (planned !== item.planned) p.planned = planned;
  } else {
    check(
      selected.length > 0 && selected.every((r) => r.can_register && !memberConflict(selected[0], r)),
      '请选择同一批次、同一分件、同一外协供应商的真实可登记工序。',
    );
    p.target = target({
      kind: draft.kind,
      batch_ref: selected[0].batch_ref,
      supplier_ref: selected[0].supplier_ref,
      operation_refs: selected.map((r) => r.operation_ref),
    });
    p.sent = sent;
    p.planned = planned;
  }
  if (draft.correctCount) {
    const count = whole(draft.returned_quantity);
    p.returned_quantity = count;
    p.last_arrival_at = count === 0 ? null : stamp(draft.last_arrival_at);
  } else if (arriving(draft)) {
    p.arrival_quantity = whole(draft.arrival_quantity);
    p.arrival_at = stamp(draft.arrival_at);
    p.sync_production_report = draft.sync;
  } else if (choosesState(draft, item) && (!item || draft.confirmedState !== item.confirmedState)) {
    p.confirmedState = draft.confirmedState;
  }
  return p;
}

function query(kind, value) {
  const allowed = ['page', 'size', 'snapshot_ref'].concat(kind === 'receipts' ? ['status', 'query', 'batch_ref'] : []);
  if (kind === 'targets') allowed.push('query', 'batch_ref');
  const q = { page: 1, size: 10, ...value };
  check(
    object(value) &&
      Object.keys(q).every((k) => allowed.includes(k)) &&
      Number.isSafeInteger(q.page) &&
      q.page >= 1 &&
      q.page <= 1000000 &&
      Number.isSafeInteger(q.size) &&
      q.size >= 1 &&
      q.size <= 100 &&
      (q.status === undefined || ['all', 'awaiting', 'overdue', 'returned'].includes(q.status)) &&
      (q.snapshot_ref === undefined || nonempty(q.snapshot_ref)) &&
      (q.batch_ref === undefined || ref48(q.batch_ref)) &&
      (q.query === undefined || (typeof q.query === 'string' && q.query.length <= 200 && !q.query.includes('\0'))) &&
      (q.page === 1 || nonempty(q.snapshot_ref)),
    '外协的筛选或翻页条件无效，当前范围没有变化。请重新选择。',
  );
  return q;
}

function normalizeCheckedRefs(refs) {
  if (refs === null || refs === undefined || refs.length === 0) return null;
  check(
    Array.isArray(refs) && refs.length <= 200 && refs.every(ref48) && new Set(refs).size === refs.length,
    '外协的筛选或翻页条件无效，当前范围没有变化。请重新选择。',
  );
  return refs;
}

async function read(kind, args, selected, signal, checkOperationRefs = null) {
  const q = query(kind, args);
  check(['targets', 'receipts', 'history'].includes(kind));
  if (kind === 'history') check(ref48(selected));
  const checkedRefs = kind === 'targets' ? normalizeCheckedRefs(checkOperationRefs) : null;
  const wireQuery = checkedRefs ? { ...q, check_operation_refs: checkedRefs.join(',') } : q;
  const path = kind === 'history' ? '/receipts/' + selected + '/history' : '/' + kind;
  return T.read(BASE + path, wireQuery, { signal, timeout: 30000 });
}

async function preview(inputData, signal) {
  return T.preview(BASE + '/receipts/preview', { input: inputData }, { signal, timeout: 30000 });
}

async function command(_kind, _action, _ref, body) {
  return commandReceipt(
    await T.command(
      BASE + '/receipts',
      {
        input: body.input,
        request_key: body.request_key,
        write_token: body.write_token,
      },
      { timeout: 30000 },
    ),
    ['committed'],
    '保存结果和这条外协登记对不上，请刷新页面核对最新状态。',
  );
}

const OutsourcingContract = {
  states,
  recordableStates,
  fields,
  labels,
  check,
  stamp,
  whole,
  addCalendarDays,
  memberConflict,
  processExtDays,
  arriving,
  choosesState,
  corrected,
  target,
  input,
  read,
  preview,
  command,
};

export {
  OutsourcingContract,
  states,
  recordableStates,
  fields,
  labels,
  check,
  stamp,
  whole,
  addCalendarDays,
  memberConflict,
  processExtDays,
  arriving,
  choosesState,
  corrected,
  target,
  input,
  read,
  preview,
  command,
};
export default OutsourcingContract;
