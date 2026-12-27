import K from './CalendarContract.js';
import { Fields, fieldPaths, Policy } from './CalendarFields.jsx';
import { Button, CommandAction, ErrorBox, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import APSResourceAPI from './resource-api.js';
import { failure } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';

// 单日日历：整月读取的写入依据归宿主 ResourceCalendar（basis）。本窗重读整月成功即发布给宿主，草稿仍建在开窗时那一行（base）上；
// 宿主现值里这一天换成了新的一行就显示核对，等用户采用。重读失败记在宿主，关窗重开仍锁住新提交，重放未决命令不受这些限制。
// settlement 是宿主对这次回执的写后读结算：保存确收后窗口留着，重读进行中锁住关闭，读回本月就在上方显示最新的这一天。
function CalendarDayDialog({ day, basis, command, onClose, settlement }) {
  const [base, setBase] = React.useState(day),
    [value, setValue] = React.useState(() => K.draft(day));
  const [error, setError] = React.useState(null),
    [clearing, setClearing] = React.useState(false),
    [readError, setReadError] = React.useState(null);
  const formRef = React.useRef(null),
    errorRef = React.useRef(null),
    feedbackRef = React.useRef(null),
    formId = React.useId();
  const done = command.phase === 'done';
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: 'calendar-day-' + formId,
    dirty: !done && (!K.sameDraft(value, K.draft(base)) || command.busy || command.unconfirmed),
    message: command.unconfirmed ? '上次工作日历提交结果尚未确认，离开前请先核对。' : '工作日历有尚未保存的修改。',
  });
  const reread = useGuardedRun({ intent: command, guardOwner, getSubject: () => base.date });
  const reading = reread.loading;
  const disabled = command.busy || command.refreshing || done || reading,
    editLocked = disabled || command.unconfirmed;
  async function close(detail) {
    if (command.busy || command.refreshing || reading || settlement.loading) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  useFormErrorReveal({ error, scopeRef: formRef, feedbackRef: errorRef });
  useFormErrorReveal({ error: command.error, scopeRef: formRef, feedbackRef });
  // 宿主现值（换身份重读期间为空）里的这一天；不是 base 那一行就要先核对。
  const month = basis.current;
  const latest = month && month.data.days.find((row) => row.date === base.date);
  const rejected = !basis.loadFailed && latest === base && !basis.usable(base.write_context.write_token);
  const reason = !month
    ? '正在读取最新工作日历，请稍候。'
    : basis.loadFailed
      ? '最新资料尚未刷新成功，请再次刷新或取消关闭。'
      : latest !== base
        ? '请先核对最新资料。'
        : rejected
          ? WorkbenchTerms.outcomes.stale
          : '';
  const review = !done && !reading && !basis.loadFailed && month && latest !== base ? latest : null;
  const showRefresh =
    !done && (reading || !month || !latest || basis.loadFailed || rejected || command.stale || Boolean(readError));
  // 上方现状区：编辑期间是开窗时那一行（base）；保存完成且宿主回读成功后，是最新读到的这一天。
  const shownDay = done && settlement.done ? latest : base;
  function reloadContext() {
    if (disabled) return;
    const year = Number(base.date.slice(0, 4)),
      monthNumber = Number(base.date.slice(5, 7));
    return reread.run(
      (signal) => {
        setReadError(null);
        return APSResourceAPI.forNamespace('calendar').query(K.path + '/month', { year, month: monthNumber }, signal);
      },
      {
        onCommit: (read) => basis.publish(read),
        onError: (problem) => {
          setReadError(problem);
          basis.fail();
        },
      },
    );
  }
  async function save(event) {
    event.preventDefault();
    if (command.unconfirmed || disabled || reason) return;
    try {
      const input = clearing ? { date: base.date } : { date: base.date, fields: K.input(value, base) };
      setError(null);
      await command.submit('calendar', clearing ? 'delete' : 'upsert', base.date, base.write_context, input);
    } catch (failure) {
      setError(failure);
    }
  }
  function accept() {
    if (!review || !command.reset()) return;
    const merged = K.reconcile(value, base, review);
    setValue(merged.draft);
    setBase(review);
    setClearing(false);
    setReadError(null);
    setError(merged.notice ? failure(merged.notice) : null);
  }
  function toggleClearing(next) {
    setClearing(next);
    setError(null);
    command.clearRejection();
  }
  return (
    <Modal
      title={base.date + ' · 工作日历'}
      icon="calendar-days"
      onClose={close}
      guardOwner={guardOwner}
      locked={command.busy || reading || settlement.loading}
      footer={
        <>
          <Button disabled={command.busy || reading || settlement.loading} onClick={close}>
            {done ? '关闭' : '取消'}
          </Button>
          {!done && !clearing && base.explicit && (
            <Button icon="minus" disabled={editLocked || Boolean(reason)} onClick={() => toggleClearing(true)}>
              清除单独设置
            </Button>
          )}
          {!done && clearing && (
            <Button disabled={editLocked} onClick={() => toggleClearing(false)}>
              返回编辑
            </Button>
          )}
          {!done && (
            <CommandAction
              pending={command.unconfirmed}
              busy={command.busy}
              locked={disabled}
              onReplay={() => {
                setError(null);
                command.replay();
              }}
            >
              <Button
                type="submit"
                form={formId}
                className="btn primary"
                icon={clearing ? 'minus' : 'save'}
                busy={command.busy}
                disabled={disabled}
                reason={reason}
                reasonDisplay={command.stale || rejected ? 'tooltip' : 'inline'}
              >
                {clearing ? '确认清除，恢复默认' : '保存配置'}
              </Button>
            </CommandAction>
          )}
        </>
      }
    >
      <form id={formId} ref={formRef} className="modal-b form scroll" onSubmit={save} noValidate>
        <div style={{ borderBottom: '1px solid var(--ui-border)', paddingBottom: 12, marginBottom: 16 }}>
          <Policy value={shownDay} />
        </div>
        {clearing ? (
          <p>
            将清除 <b>{base.date}</b> 的单独设置，改用该日期的默认规则。{WorkbenchTerms.personal_calendar}和班次不变。
          </p>
        ) : (
          <Fields
            value={value}
            error={error || command.error}
            disabled={editLocked}
            onChange={(next) => {
              setValue(next);
              setError(null);
              command.clearRejection();
            }}
            restNote={
              K.storedRest(base)
                ? '保存时这一天已登记的安排不变（见上方）。'
                : '保存后这一天将清除工作时段，普通件和急件都不可排。'
            }
          />
        )}
        <ErrorBox ref={errorRef} error={error} excludePaths={clearing ? [] : fieldPaths(value)} />
        <div ref={feedbackRef}>
          <Feedback
            command={command}
            excludePaths={clearing || error ? [] : fieldPaths(value)}
            settlement={settlement}
          />
        </div>
        <ErrorBox error={readError} />
        {showRefresh && (
          <Button icon="refresh-cw" busy={reading} disabled={command.busy} onClick={reloadContext}>
            {WorkbenchTerms.refresh_latest}
          </Button>
        )}
        {review && (
          <div className="match-note is-block">
            <p>最新资料已读取，已填写的内容保持不变。请核对后继续编辑。</p>
            <Policy value={review} />
            <Button disabled={disabled} onClick={accept}>
              {WorkbenchTerms.accept_latest}
            </Button>
          </div>
        )}
        {done && settlement.done && <p role="status">已刷新，显示最新工作日历。</p>}
        {done && <SavedResult settlement={settlement} subject="工作日历" />}
      </form>
    </Modal>
  );
}

export { CalendarDayDialog };
export default CalendarDayDialog;
