import { periodsText } from './CalendarContract.js';
import { Button, CommandAction, ErrorBox, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import APSResourceAPI from './resource-api.js';
import { samePeriods } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { useQuery } from './shared/session/query.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkPeriodFields from './WorkPeriodFields.jsx';

// 默认工作时间每次开窗自己读，写入依据持有者留在窗内：latest 是本窗最近一次读取（重读进行中或失败时为空），
// base 是草稿所依据的那次读取。重读到的新读取不覆盖草稿，派生成待核对，由用户选择保留草稿还是采用最新设置。
// settlement 是宿主对这次回执的写后读结算：重读进行中锁住全部关闭入口，读回本月宿主就关窗，读不回窗口留着给「刷新保存结果」。
// 时段合法性（含至少一段）只由后端准入：保存原样提交草稿，422 的 periods 错误由时段控件整组认领并聚焦，草稿保留供继续修改。
function CalendarDefaultsDialog({ command, onClose, settlement }) {
  const request = useQuery((signal) => APSResourceAPI.forNamespace('calendar').calendarDefaults(signal), []);
  const basis = useWriteBasis(command.ledger, request.result),
    latest = basis.current;
  const [base, setBase] = React.useState(null),
    [periods, setPeriods] = React.useState(null);
  const formRef = React.useRef(null),
    feedbackRef = React.useRef(null),
    formId = React.useId(),
    done = command.phase === 'done',
    disabled = command.busy || done || request.loading,
    editLocked = disabled || command.unconfirmed;
  React.useEffect(() => {
    if (base || !latest) return;
    setBase(latest);
    setPeriods(latest.data.periods);
  }, [base, latest]);
  useFormErrorReveal({ error: command.error, scopeRef: formRef, feedbackRef });
  const review = base && latest && latest !== base ? latest : null;
  const localChanged = Boolean(base && periods && !samePeriods(periods, base.data.periods));
  const remoteChanged = Boolean(review && !samePeriods(review.data.periods, base.data.periods));
  const hasConflict = Boolean(localChanged && remoteChanged && !samePeriods(periods, review.data.periods));
  const sameAsReview = Boolean(localChanged && remoteChanged && !hasConflict);
  const showDraftChoice = localChanged && !sameAsReview;
  const owner = WorkbenchGuards.useDirtyGuard({
    owner: 'calendar-defaults-' + formId,
    dirty: !done && !!base && (localChanged || command.busy || command.unconfirmed),
    message: '默认工作时间有尚未保存的修改或待核对提交。',
  });
  const reread = useGuardedRun({ intent: command, guardOwner: owner, getSubject: () => 'calendar-defaults' });
  async function close(detail) {
    if (command.busy || settlement.loading) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === owner) &&
      !(await WorkbenchGuards.confirmLeave({ owner }))
    )
      return;
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  const stale = Boolean(base && latest === base && !basis.usable(base.data.write_context.write_token));
  const refreshFailed = Boolean(base && request.error);
  const reason = !base
    ? '请先读取默认工作时间。'
    : review
      ? '已读取最新默认工作时间，请先核对后继续保存。'
      : refreshFailed
        ? '最新默认工作时间尚未刷新成功，请再次刷新或取消关闭。'
        : stale
          ? '默认工作时间已变化，请先刷新最新设置。'
          : '';
  async function save(event) {
    event.preventDefault();
    if (command.unconfirmed || disabled || reason) return;
    await command.submit('calendar', 'defaults', 'calendar-defaults', base.data.write_context, { periods });
  }
  // 重读默认工作时间：replaceDraft 为真时按新读取重新填写，否则保留草稿、新读取交给核对。读取失败由 request.error 展示并锁住保存；
  // 有未决提交时受守卫的读取先确认离开，读到新设置才放弃原键，失败则保留核对出口。
  function reload(replaceDraft) {
    if (command.busy || request.loading) return;
    return reread.run(() => request.reloadAndWait(), {
      onCommit: (fresh) => {
        if (!replaceDraft) return;
        command.reset();
        setBase(fresh);
        setPeriods(fresh.data.periods);
      },
    });
  }
  function acceptReview(replaceDraft) {
    if (!review || !command.reset()) return;
    // 默认工作时间是整包提交：若本地其实未改过时段（与旧基线等价），绝不得保留旧基线时段覆盖远端新设置。
    const useLatest = replaceDraft || !localChanged;
    setBase(review);
    if (useLatest) setPeriods(review.data.periods);
  }
  function updatePeriods(next) {
    setPeriods(next);
    command.clearRejection();
  }
  return (
    <Modal
      title="修改默认工作时间"
      icon="calendar-days"
      onClose={close}
      guardOwner={owner}
      locked={command.busy || settlement.loading}
      footer={
        <>
          <Button disabled={command.busy || settlement.loading} onClick={close}>
            {done ? '关闭' : '取消'}
          </Button>
          {!done && (
            <CommandAction
              pending={command.unconfirmed}
              busy={command.busy}
              locked={disabled}
              onReplay={command.replay}
            >
              <Button
                type="submit"
                form={formId}
                className="btn primary"
                icon="save"
                busy={command.busy}
                disabled={disabled || !!review}
                reason={reason}
              >
                保存默认工作时间
              </Button>
            </CommandAction>
          )}
        </>
      }
    >
      <form id={formId} ref={formRef} className="modal-b form scroll" onSubmit={save} noValidate>
        <p>保存后，所有未单独设置的工作日使用这些时段；已有单日班表和个人班表按各自设置执行，周末默认休息。</p>
        {periods && (
          <WorkPeriodFields
            value={periods}
            path="periods"
            error={command.error}
            onChange={updatePeriods}
            disabled={editLocked}
            label="默认工作时段"
          />
        )}
        {request.loading && <p role="status">正在读取默认工作时间…</p>}
        <ErrorBox error={request.error} />
        <div ref={feedbackRef}>
          <Feedback command={command} excludePaths={periods ? ['periods'] : []} settlement={settlement} />
        </div>
        {!done && (request.error || stale || command.phase === 'rejected') && (
          <div className="wb-actions">
            {stale && (
              <Button disabled={command.busy || request.loading} icon="refresh-cw" onClick={() => reload(false)}>
                刷新最新设置（保留草稿）
              </Button>
            )}
            <Button disabled={command.busy || request.loading} icon="refresh-cw" onClick={() => reload(true)}>
              采用最新设置，重新填写
            </Button>
          </div>
        )}
        {review && !done && (
          <div role="status">
            {hasConflict ? (
              <p>
                其他页面刚修改了默认工作时间：您的草稿为「{periodsText(periods)}」，最新已存设置为「
                {periodsText(review.data.periods)}」。请选择要保留的版本：
              </p>
            ) : sameAsReview ? (
              <p>已读到最新默认工作时间（{periodsText(review.data.periods)}），与您当前填写一致，采用后可继续保存。</p>
            ) : !localChanged ? (
              <p>
                已读到最新默认工作时间（{periodsText(review.data.periods)}
                ），您尚未修改草稿，采用后将更新为最新默认时段。
              </p>
            ) : (
              <p>已读到最新设置，默认工作时间（{periodsText(review.data.periods)}）未变化，可保留草稿继续保存。</p>
            )}
            <div className="wb-actions">
              {showDraftChoice && (
                <Button disabled={disabled} onClick={() => acceptReview(false)}>
                  {hasConflict ? '保留我的草稿（将覆盖最新设置）' : '保留草稿并采用最新设置'}
                </Button>
              )}
              <Button disabled={disabled} onClick={() => acceptReview(true)}>
                {showDraftChoice ? '采用最新默认时段（放弃草稿）' : '采用最新默认时段'}
              </Button>
            </div>
          </div>
        )}
        {done && <SavedResult settlement={settlement} subject="工作日历" />}
      </form>
    </Modal>
  );
}

export { CalendarDefaultsDialog };
export default CalendarDefaultsDialog;
