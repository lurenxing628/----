import { object, ref48, localTime, checker, isSearchText } from './shared/contract/kit.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

// 定型对象：transport 校验过的信封——数据在 .data，元信息在 .meta（as_of 及按需 source_stamp）。
// 本文件另外保证：导航目标与试调范围准入合法，并给出试调工序执行锚是否仍有效的唯一判据。
const fields = (v, keys) => object(v) && keys.every((k) => Object.prototype.hasOwnProperty.call(v, k));
const INVALID = '试调数据不完整或不一致，请刷新后重试。';
const check = checker(INVALID);
function base(v) {
  check(
    object(v) && Object.keys(v).length === 1 && ['plan_ref', 'candidate_ref', 'scenario_ref'].some((k) => ref48(v[k])),
  );
  return v;
}
function scope(v) {
  check(
    object(v) &&
      Object.keys(v).every((k) =>
        ['range_start', 'range_end', 'batch_refs', 'resource_type', 'resource_ref', 'query'].includes(k),
      ),
    '试调显示范围含未知条件。',
  );
  if (v.range_start !== undefined || v.range_end !== undefined)
    check(
      localTime(v.range_start) && localTime(v.range_end) && v.range_start < v.range_end,
      '显示起止时间须成对填写，开始早于结束。',
    );
  if (v.batch_refs !== undefined) check(Array.isArray(v.batch_refs) && v.batch_refs.every(ref48));
  if (v.resource_type !== undefined) check(['machine', 'operator', 'batch'].includes(v.resource_type));
  if (v.resource_ref !== undefined) check(ref48(v.resource_ref) && v.resource_type !== undefined);
  if (v.query !== undefined) check(isSearchText(v.query));
  return v;
}
// A navigation target is an identity, never an instruction to pick the latest record.
// 键集、草稿 / 方案 / 原来源三选一、范围只配原来源、return_to 已由 WorkbenchNavigation.admit 按受控导航声明准入；这里核对取值。
function target(v) {
  const keys = ['draft_ref', 'scenario_ref', 'base'].filter((k) => v[k] !== undefined);
  if (v.kind !== undefined) check(v.kind === (v.draft_ref ? 'draft' : v.scenario_ref ? 'scenario' : 'base'));
  keys.forEach((k) => (k === 'base' ? base(v[k]) : check(ref48(v[k]))));
  if (v.scope !== undefined) scope(v.scope);
  if (Object.prototype.hasOwnProperty.call(v, 'create_dismissed')) check(typeof v.create_dismissed === 'boolean');
  if (Object.prototype.hasOwnProperty.call(v, 'details_open')) check(typeof v.details_open === 'boolean');
  if (Object.prototype.hasOwnProperty.call(v, 'task_origin')) {
    origin(v.task_origin);
    check(keys.length === 1, '原任务定位只能指向原正式计划或指定草稿。');
    if (v.base) check(v.base.plan_ref === v.task_origin.plan_ref, '原任务与试调原计划不一致。');
  }
  return v;
}
function origin(value) {
  check(
    fields(value, ['plan_ref', 'operation_ref', 'task_ref']) &&
      Object.keys(value).length === 3 &&
      ['plan_ref', 'operation_ref', 'task_ref'].every((key) => ref48(value[key])),
    '原任务定位必须包含完整的原计划、工序和任务编号。',
  );
  return value;
}
// 同一草稿每道工序只有一份安排（WorkbenchTrialRows 的 UNIQUE(draft_ref, operation_ref)）：按工序取出后再核它确实来自这条原任务。
function originTask(data, value) {
  check(!data.scenario_ref && data.base.plan_ref === value.plan_ref, '当前草稿与原任务来源不一致，无法调整。');
  const task = taskIndexes(data.tasks).byOpRef.get(value.operation_ref);
  check(task !== undefined && task.source_task_ref === value.task_ref, '当前草稿中未找到原任务。');
  return task;
}
// 所在批次撤出或工序身份变更后，后端在 operation_effort.frozen_reason 写明冻结原因；
// 此时当前侧仅保留建稿时记录，不计当前汇总，也不把建稿时的执行锚说成当前实绩。
function frozenReason(task) {
  return task.operation_effort.frozen_reason;
}
// 建稿时的执行锚只在成员未退出且报工仍与它一致时成立；已退出（frozen_reason）或锚失效（scenario_execution_anchor_outdated）的，
// execution_anchor 照旧下发，时间只是原试调安排，不能说成实际。试调详情、甘特和结果表都按这一条判断。
function hasValidExecutionAnchor(task) {
  return (
    Boolean(task.execution_anchor) &&
    !frozenReason(task) &&
    !task.issues.some((item) => item.code === 'scenario_execution_anchor_outdated')
  );
}
// 问题、调整记录与采用预检里点名一道工序时的可读标签。
const taskLabel = (t) => `${t.batch_id} · ${t.sequence} ${t.process_label}`;
// 一道安排自己记下的设备或人员（编码 · 名称）：当前侧读 task 的 machine_*/operator_*，原侧读 task.original 的同名字段。
// 详情、结果表与甘特条都读整道安排两侧各自的名称与永久编码，同一永久资源在保留安排和新槽上可以分别显示建稿名与保存名；泳道、搜索和按资源统计的表仍按资源目录。
const resourceLabel = (ref, code, label) =>
  ref === null
    ? '不占设备人员'
    : WorkbenchFormat.resourceLabel(code, label === null ? WorkbenchTerms.name_missing : label);
const sideResource = (side, kind) => resourceLabel(side[kind + '_ref'], side[kind + '_code'], side[kind + '_label']);
// 试调工种切换与设备重叠里的设备显示：无设备引用走空态，其余统一输出“编码 · 名称”。
const changeoverMachine = (record) =>
  record.machine_ref === null
    ? '不占设备人员'
    : WorkbenchFormat.resourceLabel(record.machine_code, record.machine_label);
// 试调页各组件共用的任务与工序对象索引：一次读取的数组只读，刷新读回新数组，按数组身份缓存。
// byRef 按当前任务编号（task_ref）、byOpRef 按工序编号（operation_ref，传入未安排与已结案无槽工序时一并纳入）、
// byRowRef 按当前试调安排号（task.row_ref）、byOriginalRowRef 按原安排号（task.original.row_ref）找对象；换型端点按侧取用（sideArrangements）。
const taskIndexCache = new WeakMap();
function taskIndexes(tasks, unplannedOperations = null, closedOutOperations = null) {
  let entry = taskIndexCache.get(tasks);
  if (!entry) {
    const byRef = new Map(),
      byOpRef = new Map(),
      byRowRef = new Map(),
      byOriginalRowRef = new Map();
    for (const t of tasks) {
      byRef.set(t.task_ref, t);
      byOpRef.set(t.operation_ref, t);
      byRowRef.set(t.row_ref, t);
      byOriginalRowRef.set(t.original.row_ref, t);
    }
    entry = { base: { byRef, byOpRef, byRowRef, byOriginalRowRef }, full: null };
    taskIndexCache.set(tasks, entry);
  }
  const hasUnplanned = Boolean(unplannedOperations && unplannedOperations.length);
  const hasClosedOut = Boolean(closedOutOperations && closedOutOperations.length);
  if (!hasUnplanned && !hasClosedOut) return entry.base;
  if (entry.full && entry.full.unplanned === unplannedOperations && entry.full.closedOut === closedOutOperations) {
    return entry.full.index;
  }
  const byOpRef = new Map(entry.base.byOpRef);
  if (hasUnplanned) for (const op of unplannedOperations) byOpRef.set(op.operation_ref, op);
  if (hasClosedOut) for (const op of closedOutOperations) byOpRef.set(op.operation_ref, op);
  const index = {
    byRef: entry.base.byRef,
    byOpRef,
    byRowRef: entry.base.byRowRef,
    byOriginalRowRef: entry.base.byOriginalRowRef,
  };
  entry.full = { unplanned: unplannedOperations, closedOut: closedOutOperations, index };
  return index;
}
// 换型事件和设备重叠的一侧（side 为 before / after）认自己一侧的安排号：原安排认原安排号，当前试调认当前安排号。
function sideArrangements(tasks, side) {
  const index = taskIndexes(tasks);
  return side === 'before' ? index.byOriginalRowRef : index.byRowRef;
}
// 换型事件或设备重叠的一端（prefix 为 previous / next）按它所属的安排定位：arrangementsByRowRef 是这一侧的安排索引（sideArrangements）。
// 只有 row_ref 为 null 的一端是已报工但本侧无安排的工序：展示后端下传的可读工序标签，task 为 null、不可定位。
function resolveTrialChangeoverEndpoint(record, prefix, arrangementsByRowRef) {
  const rowRef = record[prefix + '_row_ref'];
  const operationLabel = record[prefix + '_operation_label'] || null;
  if (rowRef === null) return { operationLabel, task: null };
  return { operationLabel, task: arrangementsByRowRef.get(rowRef) };
}
// 已报工但本侧无安排的一端（task 为 null）的唯一写法：可读工序标签加说明，不露内部编号、不给定位。
const backgroundEndpointLabel = (operationLabel) =>
  operationLabel ? `${operationLabel}（已报工，本侧无安排）` : '其他工序（已报工，本侧无安排）';
const TrialContract = {
  check,
  target,
  originTask,
  frozenReason,
  hasValidExecutionAnchor,
  taskLabel,
  resourceLabel,
  sideResource,
  changeoverMachine,
  taskIndexes,
  sideArrangements,
  resolveTrialChangeoverEndpoint,
  backgroundEndpointLabel,
};
export {
  TrialContract,
  check,
  target,
  originTask,
  frozenReason,
  hasValidExecutionAnchor,
  taskLabel,
  resourceLabel,
  sideResource,
  changeoverMachine,
  taskIndexes,
  sideArrangements,
  resolveTrialChangeoverEndpoint,
  backgroundEndpointLabel,
};
export default TrialContract;
