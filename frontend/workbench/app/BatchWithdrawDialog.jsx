import APSBatchAPI from './BatchAPI.js';
import B from './BatchContract.js';
import { Button, ErrorBox, Field, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import React from './shared/runtime/react.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { subjectGuardDirty } from './shared/session/subject-lifecycle.js';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';
import WorkbenchTerms from './WorkbenchTerms.js';

// 从当前正式计划撤出一个批次：在当前正式版上登记撤出，不改历史版本。提交携带双基线（expected_batch_revision, expected_plan_version）；
// 收到 409 冲突时弹窗不关、完整保留经办人与撤出原因，支持窗内「刷新最新状态」更新当前正式计划版本与撤出资格后直接提交。
// 经办人按“开窗初值 + 确收后写”：开窗读一次本机记忆预填，草稿与脏判断基线共用这一个初值，预填本身不算未保存内容；
// 修改了经办人或填写了撤出原因即算草稿（subjectGuardDirty），两项都填了才能提交；仅在服务端确收后写回本机记忆。
// settlement：宿主对本窗这次回执的写后读结算（「刷新保存结果」只重读）：重读进行中锁住全部关闭入口，读到后宿主就关窗。
function BatchWithdrawDialog({
  detailResult,
  onDetailRefreshed,
  onReadFailure,
  subjectRetired,
  command,
  onClose,
  settlement,
}) {
  const [base, setBase] = React.useState(() => detailResult);
  const [refreshError, setRefreshError] = React.useState(null);
  const entity = base.data;
  const memory = WorkbenchHandlerMemory.useFormMemory();
  const [value, setValue] = React.useState(() => ({ declared_operator: memory.open(), reason: '' })),
    seen = React.useRef(null),
    form = React.useId();
  const formElement = React.useRef(null),
    refreshErrorRef = React.useRef(null),
    feedbackRef = React.useRef(null),
    done = command.phase === 'done';
  const reread = useGuardedRun({ intent: command, getSubject: () => entity.ref });
  const locked = command.busy || command.refreshing || reread.loading || done;
  const editLocked = locked;
  const entered = memory.changed(value.declared_operator) || value.reason !== '';
  const filled = value.declared_operator.trim() !== '' && value.reason.trim() !== '';
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    dirty: subjectGuardDirty(subjectRetired, entered, { done, busy: command.busy }),
    message: '撤出登记尚未完成，离开会放弃本次填写。',
  });
  useFormErrorReveal({ error: refreshError, scopeRef: formElement, feedbackRef: refreshErrorRef });
  useFormErrorReveal({ error: command.error, scopeRef: formElement, feedbackRef });
  React.useEffect(() => {
    if (!done || seen.current === command.result.receipt_ref) return;
    seen.current = command.result.receipt_ref;
    memory.confirmed(command.intent.input.declared_operator);
  }, [done, command.result]);
  async function close(detail) {
    if (command.busy || command.refreshing || reread.loading || settlement.loading) return;
    if (
      !done &&
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    onClose();
  }
  function refreshStatus() {
    if (locked || subjectRetired) return;
    return reread.run(
      (signal) => {
        setRefreshError(null);
        return APSBatchAPI.detail(entity.ref, signal);
      },
      {
        onCommit: (fresh) => {
          setBase(fresh);
          if (onDetailRefreshed) onDetailRefreshed(fresh);
          command.reset();
          setRefreshError(null);
        },
        onError: (problem) => {
          if (onReadFailure) onReadFailure(problem);
          setRefreshError(problem);
        },
      },
    );
  }
  const needsRefresh = command.stale || (command.error?.status === 409 && command.error.code === 'constraint_conflict');
  const reason = subjectRetired
    ? '该批次已不存在，请关闭后返回批次列表。'
    : refreshError
      ? '最新状态尚未刷新成功，请再次点「刷新最新状态」后重试。'
      : needsRefresh
        ? '批次或当前正式计划已变化，请点「刷新最新状态」核对后再确认撤出。'
        : B.reason(entity, 'withdraw') || (!filled ? '请填写' + WorkbenchTerms.handler + '和撤出原因。' : '');
  const blocked = locked || Boolean(reason);
  const showRefresh = !done && !subjectRetired && (reread.loading || Boolean(refreshError) || needsRefresh);
  function submit(event) {
    event.preventDefault();
    if (blocked) return;
    command.submit('batch', 'withdraw', entity.ref, {
      ...value,
      expected_batch_revision: entity.revision,
      expected_plan_version: entity.plan_membership.version,
    });
  }
  const set = (key) => (event) => {
    setValue({ ...value, [key]: event.target.value });
    if (!needsRefresh) command.clearRejection();
  };
  return (
    <Modal
      title={'从当前计划撤出 · ' + entity.business_code}
      icon="minus"
      guardOwner={guardOwner}
      locked={command.busy || command.refreshing || reread.loading || settlement.loading}
      onClose={close}
      footer={
        <>
          <Button onClick={close} disabled={command.busy || command.refreshing || reread.loading || settlement.loading}>
            {done || subjectRetired ? '关闭' : '取消'}
          </Button>
          {!done && (
            <Button
              busy={command.busy}
              type="submit"
              form={form}
              icon="check"
              className="btn danger"
              disabled={blocked}
              reason={reason}
            >
              确认撤出
            </Button>
          )}
        </>
      }
    >
      <form id={form} ref={formElement} className="modal-b form" onSubmit={submit} noValidate>
        <p>当前计划：{B.membership(entity.plan_membership)}</p>
        <p>撤出后不能撤销；要做时在排产里重新勾选这个批次；历史版本照常可以回看。</p>
        <div className="fgrid batch-fields">
          <Field label={WorkbenchTerms.handler} path="declared_operator" error={command.error} required>
            <input
              value={value.declared_operator}
              maxLength={200}
              disabled={editLocked}
              onChange={set('declared_operator')}
            />
          </Field>
          <Field label="撤出原因" path="reason" error={command.error} required full>
            <textarea value={value.reason} disabled={editLocked} onChange={set('reason')} />
          </Field>
        </div>
        <ErrorBox ref={refreshErrorRef} error={refreshError} />
        <div ref={feedbackRef}>
          <Feedback command={command} excludePaths={['declared_operator', 'reason']} settlement={settlement} />
        </div>
        {showRefresh && (
          <Button icon="refresh-cw" busy={reread.loading} disabled={locked || subjectRetired} onClick={refreshStatus}>
            刷新最新状态
          </Button>
        )}
        {done && <SavedResult settlement={settlement} />}
      </form>
    </Modal>
  );
}

export { BatchWithdrawDialog };
export default BatchWithdrawDialog;
