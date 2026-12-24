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
import { useWriteExpiry } from './shared/session/write-basis.js';

const exactTime = (value) => WorkbenchFormat.dateTime(value, { seconds: true, fractions: true });

// 当前展示的试调草稿能否按读到的写票发起新写入。保存、放弃与工序调整共用这一份判断，由 TrialWorkspace 按页面当前展示的草稿派生一次：
// lapse 为 'revoked'：写票被服务端明确撤销（basis 登记了这次拒绝，拒绝之前读到的草稿都不能再发，拒绝之后读回的草稿才是新依据）；
// lapse 为 'expired'：写票的本地有效期已到。两者同时成立时报撤销：草稿或正式计划确实已经变了，到期只说明页面停留过久，两者都靠刷新读回解决。
// 有未决命令时按原键重放不验票，lapse 为 null；已保存的试调方案没有写入上下文，已放弃的草稿不签发写票（write_token 为 null），
// 两者都没有可撤销的票，不查撤销登记，不能写的原因由写入上下文自己的 capabilities 与 blocked_reasons 说明。
// checkExpired() 在点击当下拦住刚到期、尚未重绘的发送。
function useDraftWriteState({ basis, data, commands }) {
  const context = data && !data.scenario_ref ? data.write_context : null;
  const { expired, checkExpired } = useWriteExpiry(context ? context.expires_at : null);
  const token = context ? context.write_token : null;
  const revoked = token !== null && !basis.usable(token);
  const lapse = commands.unconfirmed ? null : revoked ? 'revoked' : expired ? 'expired' : null;
  return { lapse, checkExpired };
}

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
// writeState 是页面派生的草稿写入依据（useDraftWriteState）：能否提交新调整 canSubmitNew 与提交时的拦截都认它，writeLapse 交给编辑器说明原因。
function useTrialEditSession({ data, commands, guardOwner, writeState }) {
  const [session, setSession] = React.useState(null);
  const taskRef = session ? session.taskRef : null;
  const draftMatch = Boolean(session && data && !data.scenario_ref && data.draft_ref === session.draftRef);
  const activeTask = draftMatch && taskRef ? C.taskIndexes(data.tasks).byRef.get(taskRef) || null : null;
  const draftEditing = Boolean(activeTask && data.status === 'editing');
  const editable = Boolean(draftEditing && activeTask.edit_context.can_change);
  const editLocked = Boolean(commands.busy || commands.unconfirmed);
  const localDiff = Boolean(
    session &&
      draftEditing &&
      (session.form.machine_ref !== session.base.machine_ref ||
        session.form.operator_ref !== session.base.operator_ref ||
        !sameLocalTimeText(session.form.start, session.base.start) ||
        session.form.cascade_downstream !== session.base.cascade_downstream),
  );
  const hasPendingConflicts = Boolean(session && draftEditing && session.pendingConflicts.length > 0);
  const canSubmitNew = Boolean(
    session && editable && !commands.blocked && !editLocked && !hasPendingConflicts && writeState.lapse === null,
  );
  const dirty = Boolean(session && (commands.busy || commands.unconfirmed || localDiff || hasPendingConflicts));

  WorkbenchGuards.useDirtyGuard({
    owner: guardOwner,
    dirty,
    message: commands.unconfirmed
      ? '上次工序调整结果尚未确认，离开前请先核对。'
      : hasPendingConflicts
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
    commands.clearRejection();
    setSession((prev) => (prev ? { ...prev, form: next, error: null } : prev));
  }

  function acknowledgeConflicts() {
    setSession((prev) => (prev ? { ...prev, pendingConflicts: [], error: null } : prev));
  }

  function clear() {
    setSession(null);
  }

  async function cancel() {
    if (commands.busy || !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return;
    if (commands.unconfirmed) commands.abandon();
    else commands.clearRejection();
    setSession(null);
  }

  function replay() {
    if (!commands.unconfirmed || commands.busy || commands.refreshing) return false;
    setSession((prev) => (prev ? { ...prev, error: null } : prev));
    return commands.replay();
  }

  async function submit(task) {
    if (!session || session.taskRef !== task.task_ref) return false;
    if (commands.unconfirmed || !canSubmitNew || writeState.checkExpired()) return false;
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
      return await commands.execute(
        { action: 'change', draft_ref: data.draft_ref, input: { task_ref: task.task_ref, ...value } },
        data.write_context.write_token,
      );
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
    canSubmitNew,
    writeLapse: writeState.lapse,
    open,
    updateForm,
    acknowledgeConflicts,
    clear,
    cancel,
    replay,
    submit,
  };
}

const TrialEditSession = { useDraftWriteState, useTrialEditSession };
export { TrialEditSession, useDraftWriteState, useTrialEditSession };
export default TrialEditSession;
