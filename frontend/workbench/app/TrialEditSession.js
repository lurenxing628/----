import React from './shared/runtime/react.js';
import C from './TrialContract.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import {
  failure,
  localTime,
  ref48,
  sameLocalTimeText,
  reconcileDraft,
  reconcileNotice,
} from './shared/contract/kit.js';

const exactTime = (value) => WorkbenchFormat.dateTime(value, { seconds: true, fractions: true });

function initialFormValues(task) {
  const external = task.source === 'external';
  return {
    machine_ref: external ? null : task.machine_ref,
    operator_ref: external ? null : task.operator_ref,
    start: task.start,
    cascade_downstream: false,
  };
}

function freshConflictValue(key, freshValues) {
  if (key === 'resource') {
    return { machine_ref: freshValues.machine_ref, operator_ref: freshValues.operator_ref };
  }
  return freshValues[key];
}

function mergePendingConflicts(previous, added, freshValues) {
  if (!previous.length && !added.length) return previous;
  const byKey = new Map();
  for (const item of previous) {
    byKey.set(item.key, { ...item, fresh: freshConflictValue(item.key, freshValues) });
  }
  for (const item of added) {
    const existing = byKey.get(item.key);
    byKey.set(item.key, existing ? { ...existing, local: item.local, fresh: item.fresh } : item);
  }
  return Array.from(byKey.values());
}

function sameConflictFresh(item, freshValues) {
  const next = freshConflictValue(item.key, freshValues);
  if (item.key === 'resource') {
    return item.fresh.machine_ref === next.machine_ref && item.fresh.operator_ref === next.operator_ref;
  }
  return sameLocalTimeText(item.fresh, next);
}

// 单一持续挂载的 (draft_ref, task_ref) 试调编辑会话：
// 由 TrialWorkspace 持有并在收起右侧详情抽屉时保持存活；将写权限 editable、远端最新基准 base、本地表单 form
// 与按稳定字段键索引的待核对三路冲突 pendingConflicts 正交分离。
function useTrialEditSession({ data, commands, guardOwner }) {
  const [session, setSession] = React.useState(null);
  const taskRef = session ? session.taskRef : null;
  const draftMatch = Boolean(session && data && !data.scenario_ref && data.draft_ref === session.draftRef);
  const activeTask = draftMatch && taskRef ? C.taskIndexes(data.tasks).byRef.get(taskRef) || null : null;
  const draftEditing = Boolean(activeTask && data.status === 'editing');
  const editable = Boolean(draftEditing && activeTask.edit_context.can_change);
  const editLocked = Boolean(commands.busy);
  const localDiff = Boolean(
    session &&
      draftEditing &&
      (session.form.machine_ref !== session.base.machine_ref ||
        session.form.operator_ref !== session.base.operator_ref ||
        !sameLocalTimeText(session.form.start, session.base.start) ||
        session.form.cascade_downstream !== session.base.cascade_downstream),
  );
  const hasPendingConflicts = Boolean(session && draftEditing && session.pendingConflicts.length > 0);
  const localDirty = Boolean(localDiff || hasPendingConflicts);
  const activeIntent = commands.activeIntent || null;
  const ownChange = Boolean(
    draftMatch &&
      activeIntent &&
      activeIntent.action === 'change' &&
      activeIntent.draft_ref === session.draftRef &&
      activeIntent.input &&
      activeIntent.input.task_ref === taskRef,
  );
  const ownBusy = Boolean(ownChange && commands.busy);
  const ownError = ownChange ? commands.error : null;
  const canSubmitNew = Boolean(session && editable && !commands.blocked && !editLocked && !hasPendingConflicts);
  const dirty = Boolean(session && (localDirty || ownBusy));

  WorkbenchGuards.useDirtyGuard({
    owner: guardOwner,
    dirty,
    message: hasPendingConflicts
      ? '试调工序存在与最新资料冲突的改动尚未核对。'
      : '试调工序的设备、人员、开工或顺延选择尚未保存。',
  });

  React.useEffect(() => {
    if (!session) return;
    if (!data || data.scenario_ref || data.draft_ref !== session.draftRef || !activeTask) {
      setSession(null);
      return;
    }
    const external = activeTask.source === 'external';
    const freshValues = initialFormValues(activeTask);
    const sameAsBase =
      freshValues.machine_ref === session.base.machine_ref &&
      freshValues.operator_ref === session.base.operator_ref &&
      sameLocalTimeText(freshValues.start, session.base.start);
    if (!draftEditing) {
      if (editLocked) return;
      const formMatches =
        session.form.machine_ref === freshValues.machine_ref &&
        session.form.operator_ref === freshValues.operator_ref &&
        sameLocalTimeText(session.form.start, freshValues.start) &&
        session.form.cascade_downstream === false;
      if (!formMatches || !sameAsBase || session.pendingConflicts.length || session.error) {
        setSession((prev) =>
          prev ? { ...prev, form: freshValues, base: freshValues, pendingConflicts: [], error: null } : prev,
        );
      }
      return;
    }
    if (!editable) {
      if (editLocked) return;
      if (!localDiff && !hasPendingConflicts) {
        if (!sameAsBase) {
          setSession((prev) => (prev ? { ...prev, form: freshValues, base: freshValues } : prev));
        }
        return;
      }
      if (session.pendingConflicts.some((item) => !sameConflictFresh(item, freshValues))) {
        const refreshed = mergePendingConflicts(session.pendingConflicts, [], freshValues);
        setSession((prev) => (prev ? { ...prev, pendingConflicts: refreshed } : prev));
      }
      return;
    }
    if (sameAsBase) return;
    const specs = [
      {
        id: 'resource',
        keys: ['machine_ref', 'operator_ref'],
        label: '设备与人员',
        writable: !external,
        same: (a, b) => a.machine_ref === b.machine_ref && a.operator_ref === b.operator_ref,
      },
      { key: 'start', label: '开工时间', kind: 'localTime' },
    ];
    const merged = reconcileDraft(session.form, session.base, freshValues, specs);
    const notice = reconcileNotice(merged);
    const nextConflicts = mergePendingConflicts(session.pendingConflicts, merged.conflictDetails, freshValues);
    const nextForm = { ...merged.draft, cascade_downstream: session.form.cascade_downstream };
    setSession((prev) =>
      prev
        ? {
            ...prev,
            form: nextForm,
            base: freshValues,
            pendingConflicts: nextConflicts,
            error: notice ? failure(notice) : prev.error,
          }
        : prev,
    );
  }, [data, draftEditing, editable, editLocked, activeTask, session, localDiff, hasPendingConflicts]);

  function open(task) {
    if (!data || !task) return;
    const values = initialFormValues(task);
    setSession({
      draftRef: data.draft_ref,
      taskRef: task.task_ref,
      base: values,
      form: values,
      pendingConflicts: [],
      error: null,
    });
  }

  function updateForm(next) {
    if (ownChange) commands.clearRejection();
    setSession((prev) => (prev ? { ...prev, form: next, error: null } : prev));
  }

  function acknowledgeConflicts() {
    setSession((prev) => (prev ? { ...prev, pendingConflicts: [], error: null } : prev));
  }

  function clear() {
    setSession(null);
  }

  async function cancel() {
    if (commands.busy) return;
    if (!(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return;
    if (ownChange) commands.clearRejection();
    setSession(null);
  }

  async function submit(task) {
    if (!session || session.taskRef !== task.task_ref) return false;
    if (!canSubmitNew) return false;
    setSession((prev) => (prev ? { ...prev, error: null } : prev));
    const external = task.source === 'external';
    const pauseConstraint = task.edit_context.pause_constraint;
    try {
      const value = {
        machine_ref: session.form.machine_ref,
        operator_ref: session.form.operator_ref,
        start: WorkbenchDatePickerModel.factoryTime(session.form.start),
        cascade_downstream: session.form.cascade_downstream,
      };
      C.check(localTime(value.start), '请选择有效的开工日期和时间。');
      if (pauseConstraint) {
        const minStart = WorkbenchDatePickerModel.factoryTime(pauseConstraint.pause_release_at);
        C.check(
          value.start >= minStart,
          '暂停工序的剩余安排不能早于最早可开工时间（' + exactTime(pauseConstraint.pause_release_at) + '）。',
        );
      }
      C.check(
        external
          ? value.machine_ref === null && value.operator_ref === null
          : ref48(value.machine_ref) && ref48(value.operator_ref),
        '请选择设备和人员。',
      );
      return await commands.execute({
        action: 'change',
        draft_ref: data.draft_ref,
        input: {
          task_ref: task.task_ref,
          ...value,
          expected_draft_revision: data.revision,
          expected_plan_version: data.baseline_freshness.current_official.version,
        },
      });
    } catch (error) {
      setSession((prev) => (prev ? { ...prev, error } : prev));
      return false;
    }
  }

  return {
    session,
    active: Boolean(session),
    taskRef,
    dirty,
    localDirty,
    ownChange,
    ownBusy,
    ownError,
    canSubmitNew,
    open,
    updateForm,
    acknowledgeConflicts,
    clear,
    cancel,
    submit,
  };
}

const TrialEditSession = { useTrialEditSession };
export { TrialEditSession, useTrialEditSession };
export default TrialEditSession;
