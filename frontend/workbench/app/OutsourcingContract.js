import T from './shared/network/transport.js';
import { object, nonempty, ref48, localSecond, checker, commandReceipt } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
const BASE = '/api/workbench/v1/outsourcing';
const states = { in_transit: '在途', returned: '已回厂', awaiting_confirmation: '待确认' };
const fields = ['sent', 'planned', 'returned', 'confirmedState'];
const labels = { sent: '实际发出', planned: '计划回厂', returned: '实际回厂', confirmedState: '确认状态' };
const INVALID = '外协读到的数据不完整，请刷新后重试。';
const check = checker(INVALID);

function stamp(v) { const s = typeof v === 'string' && v.length === 16 ? v + ':00' : v; check(localSecond(s), '请按 2026-09-13 08:30 这样填写日期和时间。'); return s; }

function target(t) {
  check(object(t) && ['single', 'merged'].includes(t.kind) && ref48(t.batch_ref) && ref48(t.supplier_ref) && Array.isArray(t.operation_refs)
    && t.operation_refs.length >= 1 && t.operation_refs.length <= 200 && t.operation_refs.every(ref48) && new Set(t.operation_refs).size === t.operation_refs.length
    && (t.kind === 'single') === (t.operation_refs.length === 1), '单工序要选 1 道，合并发出至少选 2 道，而且不能重复。');
  return { kind: t.kind, batch_ref: t.batch_ref, supplier_ref: t.supplier_ref, operation_refs: t.operation_refs.slice().sort() };
}

function query(kind, value) {
  const allowed = ['page', 'size', 'snapshot_ref'].concat(kind === 'receipts' ? ['status'] : []);
  if (kind === 'targets') allowed.push('query');
  const q = { page: 1, size: 10, ...value };
  check(object(value) && Object.keys(q).every(k => allowed.includes(k)) && Number.isSafeInteger(q.page) && q.page >= 1 && q.page <= 1000000
    && Number.isSafeInteger(q.size) && q.size >= 1 && q.size <= 100
    && (q.status === undefined || ['all', 'awaiting', 'overdue', 'returned'].includes(q.status)) && (q.snapshot_ref === undefined || nonempty(q.snapshot_ref))
    && (q.query === undefined || typeof q.query === 'string' && q.query.length <= 200 && !q.query.includes('\0'))
    && (q.page === 1 || nonempty(q.snapshot_ref)), '外协的筛选或翻页条件无效，当前范围没有变化。请重新选择。'); return q;
}

function normalizeCheckedRefs(refs) {
  if (refs === null || refs === undefined || refs.length === 0) return null;
  check(Array.isArray(refs) && refs.length <= 200 && refs.every(ref48) && new Set(refs).size === refs.length, '外协的筛选或翻页条件无效，当前范围没有变化。请重新选择。');
  return refs;
}

async function read(kind, args, selected, signal, checkOperationRefs = null) {
  const q = query(kind, args); check(['targets', 'receipts', 'history'].includes(kind));
  if (kind === 'history') check(ref48(selected));
  const checkedRefs = kind === 'targets' ? normalizeCheckedRefs(checkOperationRefs) : null;
  const wireQuery = checkedRefs ? { ...q, check_operation_refs: checkedRefs.join(',') } : q;
  const path = kind === 'history' ? '/receipts/' + selected + '/history' : '/' + kind;
  return T.read(BASE + path, wireQuery, { signal, timeout: 30000 });
}

async function preview(input, signal) { return T.preview(BASE + '/receipts/preview', { input }, { signal, timeout: 30000 }); }

async function command(intent, token) {
  return commandReceipt(await T.command(BASE + '/receipts', {
    input: intent.input,
    request_key: intent.request_key,
    write_token: token
  }, { timeout: 30000 }), ['committed'], '保存结果和这条外协登记对不上，请刷新页面核对最新状态。');
}

const OutsourcingContract = { states, fields, labels, check, stamp, target, read, preview, command };

export { OutsourcingContract, states, fields, labels, check, stamp, target, read, preview, command };
export default OutsourcingContract;
