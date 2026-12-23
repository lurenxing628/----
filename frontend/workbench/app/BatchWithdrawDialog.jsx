import React from './shared/runtime/react.js';
import B from './BatchContract.js';
import { Button, Modal, Field, focusFirstInvalid } from './ResourceControls.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { subjectGuardDirty } from './shared/session/subject-lifecycle.js';
import { Feedback } from './ResourceForms.jsx';
import { SavedResult } from './shared/ui/SavedResult.jsx';

// 从当前正式计划撤出一个批次：在当前正式版上登记撤出，不改历史版本。basis 是打开批次的详情持有者，按开窗时的详情写票提交，
// 窗里显示这份详情的当前计划与撤出资格（batch.withdraw）。写票被判过期后关窗重开，宿主先重读详情再开窗（BatchWorkspace.openWithdraw），
// 重开的窗就建在新读到的详情上。
// 经办人按“开窗初值 + 确收后写”：开窗读一次本机记忆预填，草稿与脏判断基线共用这一个初值，预填本身不算未保存内容；
// 修改了经办人或填写了撤出原因即算草稿（subjectGuardDirty），两项都填了才能提交；仅在服务端确收后写回本机记忆。
// settlement：宿主对本窗这次回执的写后读结算（「刷新保存结果」只重读）：重读进行中锁住全部关闭入口，读到后宿主就关窗。
function BatchWithdrawDialog({ basis, subjectRetired, command, onClose, settlement }) {
  const [base] = React.useState(() => basis.current);
  const entity = base.data,
    context = entity.write_context;
  const memory = WorkbenchHandlerMemory.useFormMemory();
  const [value, setValue] = React.useState(() => ({ declared_operator: memory.open(), reason: '' })),
    seen = React.useRef(null),
    form = React.useId();
  const formElement = React.useRef(null),
    done = command.phase === 'done',
    locked = command.busy || command.refreshing || done;
  const editLocked = locked || command.unconfirmed;
  const entered = memory.changed(value.declared_operator) || value.reason !== '';
  const filled = value.declared_operator.trim() !== '' && value.reason.trim() !== '';
  const memoryHint = memory.hint(value.declared_operator, !editLocked);
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    dirty: subjectGuardDirty(subjectRetired, entered, { done, busy: command.busy, unconfirmed: command.unconfirmed }),
    message: '撤出登记尚未完成，离开会放弃本次填写。',
  });
  React.useEffect(() => {
    if (command.error) focusFirstInvalid(formElement.current);
  }, [command.error]);
  React.useEffect(() => {
    if (!done || seen.current === command.result.receipt_ref) return;
    seen.current = command.result.receipt_ref;
    memory.confirmed(command.intent.input.declared_operator);
  }, [done, command.result]);
  async function close(detail) {
    if (command.busy || command.refreshing || settlement.loading) return;
    if (
      !done &&
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  const reason = subjectRetired
    ? '该批次已不存在，请关闭后返回批次列表。'
    : !basis.usable(context.write_token)
      ? '批次资料已变化，请关闭后重新打开撤出，会先读取最新资料。'
      : B.reason(context, 'withdraw') || (!filled ? '请填写' + WorkbenchTerms.handler + '和撤出原因。' : '');
  const blocked = command.unconfirmed ? locked : locked || Boolean(reason);
  function submit(event) {
    event.preventDefault();
    if (blocked) return;
    if (command.unconfirmed) {
      command.replay();
      return;
    }
    command.submit('batch', 'withdraw', entity.ref, context, value);
  }
  const set = (key) => (event) => {
    setValue({ ...value, [key]: event.target.value });
    command.clearRejection();
  };
  return (
    <Modal
      title={'从当前计划撤出 · ' + entity.business_code}
      icon="minus"
      guardOwner={guardOwner}
      locked={command.busy || command.refreshing || settlement.loading}
      onClose={close}
      footer={
        <>
          <Button onClick={close} disabled={command.busy || command.refreshing || settlement.loading}>
            {done ? '关闭' : '取消'}
          </Button>
          {!done && (
            <Button
              type="submit"
              form={form}
              icon="check"
              className="btn danger"
              disabled={blocked}
              reasonDisplay="inline"
              reason={command.unconfirmed ? '' : reason}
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
          <Field
            label={WorkbenchTerms.handler}
            path="declared_operator"
            error={command.error}
            hint={memoryHint || undefined}
            required
          >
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
        {memory.notice && (
          <p className="fhint" role="status">
            {memory.notice}
          </p>
        )}
        <Feedback command={command} excludePaths={['declared_operator', 'reason']} settlement={settlement} />
        {done && <SavedResult settlement={settlement} />}
      </form>
    </Modal>
  );
}

export { BatchWithdrawDialog };
export default BatchWithdrawDialog;
