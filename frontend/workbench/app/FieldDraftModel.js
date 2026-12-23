import C from './FieldContract.js';
import { localNow, localSecond, reconcileDraft } from './shared/contract/kit.js';

const COUPLED_GROUPS = [
  { keys: ['actual_start', 'actual_end', 'effective_processing_hours'], label: '实际起止时间与有效工时' },
  { keys: ['actual_machine_ref', 'actual_operator_ref'], label: '实际设备与实际人员' },
];
const GROUPED_KEYS = new Set(COUPLED_GROUPS.flatMap((group) => group.keys));

function reconcile(draft, baseDraft, fresh, task, record, action) {
  const specs = [];
  C.fields.forEach((key) => {
    if (GROUPED_KEYS.has(key)) return;
    specs.push({
      key,
      label: C.fieldNames[key],
      kind: C.fieldKinds[key],
      writable: !C.fieldReadonly(task, record, action, key),
    });
  });
  COUPLED_GROUPS.forEach((group) => {
    const allReadonly = group.keys.every((key) => C.fieldReadonly(task, record, action, key));
    const hasLockedEdit = group.keys.some(
      (key) =>
        C.fieldReadonly(task, record, action, key) &&
        !C.sameField(key, draft[key], baseDraft[key]) &&
        !C.sameField(key, draft[key], fresh[key]),
    );
    specs.push({
      keys: group.keys,
      label: group.label,
      same: (a, b) => group.keys.every((key) => C.sameField(key, a[key], b[key])),
      writable: !allReadonly && !hasLockedEdit,
    });
  });
  const merged = reconcileDraft(draft, baseDraft, fresh, specs);
  merged.draft.reason = draft.reason;
  merged.draft.declared_operator = draft.declared_operator;
  return {
    ...merged,
    baseDraft: { ...fresh, reason: baseDraft.reason, declared_operator: baseDraft.declared_operator },
  };
}

function previous(task) {
  return (
    task.execution.reports
      .filter(
        (record) =>
          record.recorded_against_task_ref === task.task_ref &&
          localSecond(record.actual_end) &&
          (record.actual_start === null ||
            (localSecond(record.actual_start) && record.actual_start <= record.actual_end)),
      )
      .sort((a, b) => b.actual_end.localeCompare(a.actual_end) || b.report_no.localeCompare(a.report_no))[0] || null
  );
}
// handler 是开窗时读一次的本机经办人记忆：草稿与脏判断基线共用这一个初值，另一个标签页之后再写入也不会让草稿变脏。
function initialize({ record, action, previousReport, handler, now = new Date() }) {
  const draft = C.draft(record),
    suggestions = {};
  draft.declared_operator = handler;
  if (action === 'create' && !record) {
    const current = localNow(now);
    draft.actual_start = previousReport && previousReport.actual_end <= current ? previousReport.actual_end : current;
    draft.actual_end = current;
    suggestions.actual_start =
      previousReport && previousReport.actual_end <= current ? '同任务上一条实际完工' : '本机当前时间';
    suggestions.actual_end = '本机当前时间';
  }
  return { draft, initialDraft: draft, suggestions };
}
function copyPrevious(draft, previousReport) {
  const next = C.draft(previousReport);
  if (previousReport.actual_machine_recordable_now !== true) next.actual_machine_ref = '';
  if (previousReport.actual_operator_recordable_now !== true) next.actual_operator_ref = '';
  next.reason = draft.reason;
  next.declared_operator = draft.declared_operator;
  return next;
}
function continuation(previousContext, task, identity) {
  if (task.task_ref !== identity.taskRef || task.operation_ref !== identity.operationRef)
    return '原任务或工序已变化，未打开新的报工草稿。';
  if (task.execution.execution_state === 'complete') return '工序已完工；已刷新结果，请按需要补齐或更正原记录。';
  const context = task.execution.write_context,
    blocked = C.blocked(context, 'create');
  if (blocked) return blocked;
  if (!previousContext || context.write_token === previousContext.write_token)
    return '本页数据已过期，没有打开新的报工草稿。请点「刷新现场记录」后再新增。';
  return '';
}
const FieldDraftModel = { previous, initialize, copyPrevious, continuation, reconcile };
export { FieldDraftModel, previous, initialize, copyPrevious, continuation, reconcile };
export default FieldDraftModel;
