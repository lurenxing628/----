import React from './shared/runtime/react.js';
import A from './RunJobAPI.js';
import U from './RunJobControls.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import { useIntentKey, useRefreshLock, NO_FAILURE, commandFailure } from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { WorkbenchError } from './WorkbenchReferences.jsx';
import { Reasons } from './PreflightControls.jsx';

function RunJobPanel({ preflight, preflightOwner, onRecheck, onNavigate }) {
  const [confirming, setConfirming] = React.useState(false);
  const [confirmationData, setConfirmationData] = React.useState(null), [timeBudget, setTimeBudget] = React.useState(null);
  const [editingBudget, setEditingBudget] = React.useState(false);
  const [submitting, setSubmitting] = React.useState(false);
  const [failure, setFailure] = React.useState(NO_FAILURE);
  const [acceptedRun, setAcceptedRun] = React.useState(null);
  // 预览答复这份检查结果已经开始过排产（409 input_already_used）时记下它：这张检查票不能再核对，只能重新排产检查换新票。
  const [usedInput, setUsedInput] = React.useState(null);
  const runKey = useIntentKey('run');
  const alive = React.useRef(false), locked = React.useRef(false), budgetSeq = React.useRef(0);
  const refreshLock = useRefreshLock(locked);
  const confirmationSession = React.useRef(null), activeInput = React.useRef(null);
  const inputRef = preflight ? preflight.input_ref : null;
  const hasBlockers = Boolean(preflight && preflight.blockers.length > 0);
  const acceptedRunRef = acceptedRun && acceptedRun.inputRef === inputRef ? acceptedRun.runRef : null;
  const inputUsed = inputRef !== null && usedInput === inputRef;
  activeInput.current = inputRef;
  const unconfirmed = runKey.unconfirmed;
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    dirty: confirming && (editingBudget || submitting || unconfirmed),
    message: submitting ? '正在提交排产请求，离开前请等待结果返回。' : unconfirmed ? '上次排产提交结果尚未确认，离开前请先核对排产记录。' : '排产计算预算修改尚未确认，离开会放弃本次调整。'
  });
  // 结束上一笔已确定的提交失败；结果未知（未决）时不清，原键与它的错误留给重放。
  const clearRejection = React.useCallback(() => {
    if (!runKey.isUnconfirmed()) setFailure(NO_FAILURE);
  }, [runKey.isUnconfirmed]);
  // 排产预检经发布门：确认被明确拒绝（rejection）时按票撤下被拒的那份预检；重检（含改预算时先做的排产检查）被服务端明确否决
  // 或判旧也撤下，结果未知的失败保留；新预检发布即结束上一笔提交失败（clearRejection）。本次读取错误优先于上一笔提交错误显示。
  const runSession = React.useMemo(() => ({
    isUnconfirmed: runKey.isUnconfirmed,
    frozen: runKey.frozen,
    abandon: runKey.abandon,
    runRefresh: refreshLock.runRefresh,
    rejection: failure.rejection,
    clearRejection,
  }), [runKey.isUnconfirmed, runKey.frozen, runKey.abandon, refreshLock.runRefresh, failure.rejection, clearRejection]);
  const previewSession = usePublishedPreview({
    intent: runSession,
    guardOwner,
    getSubject: () => confirmationSession.current,
    tokenOf: value => value.write_context.write_token,
  });
  const preview = previewSession.value;
  const error = previewSession.error || failure.error;
  const effectiveBusy = submitting || previewSession.loading || refreshLock.refreshing;

  function clearConfirmation() {
    budgetSeq.current++;
    confirmationSession.current = null;
    runKey.clear();
    previewSession.clear();
    setConfirming(false);
    setConfirmationData(null);
    setEditingBudget(false);
    setFailure(NO_FAILURE);
  }
  async function closeConfirmation(detail) {
    if (locked.current) return;
    if (!(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) && !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    runKey.abandon();
    clearConfirmation();
  }
  React.useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      budgetSeq.current++;
      confirmationSession.current = null;
    };
  }, []);
  React.useEffect(() => {
    setAcceptedRun(prev => prev && prev.inputRef === inputRef ? prev : null);
  }, [inputRef]);
  React.useEffect(() => {
    if (runKey.isUnconfirmed()) return;
    // A budget check continues the same confirmation even while the parent clears its old result.
    // Its owner also prevents a closed confirmation from reopening when a check has already finished.
    if (preflightOwner) { if (confirmationSession.current !== preflightOwner) clearConfirmation(); return; }
    if (!inputRef && confirmationSession.current && confirmationSession.current.rechecking) return;
    clearConfirmation();
  }, [inputRef, preflightOwner]);

  function applyPreviewValue(value) {
    setConfirming(value.write_context.capabilities['scheduling.run']);
  }
  async function inspect() {
    if (locked.current || refreshLock.isRefreshing() || previewSession.loading || !inputRef || hasBlockers || acceptedRunRef || inputUsed || runKey.isUnconfirmed()) return;
    const owner = { preflight, rechecking: false };
    confirmationSession.current = owner;
    if (preview && preview.input_ref !== inputRef) previewSession.clear();
    setConfirmationData(preflight);
    setTimeBudget(preflight.run_options === null ? null : preflight.run_options.time_budget_seconds);
    setConfirming(false);
    await previewSession.run(signal => A.preview(preflight.input_ref, signal), {
      onCommit: applyPreviewValue,
      onError: problem => { if (problem.code === 'input_already_used') setUsedInput(preflight.input_ref); },
    });
  }
  function handleEditingBudget(next) {
    setEditingBudget(next);
    if (confirmationSession.current && confirmationSession.current.rechecking) {
      budgetSeq.current++;
      confirmationSession.current.rechecking = false;
      previewSession.cancel();
    }
  }
  async function recheckBudget(seconds) {
    const owner = confirmationSession.current;
    if (locked.current || !owner) return false;
    const seq = ++budgetSeq.current;
    let checkedRecheck = null;
    const outcome = await previewSession.run(async (signal, { isCurrent }) => {
      owner.rechecking = true;
      const baseInput = owner.preflight.normalized_input;
      const nextInput = { ...baseInput, batch_refs: owner.preflight.selected_batch_refs, time_budget_seconds: seconds };
      const recheck = await onRecheck(nextInput, signal, owner);
      if (!recheck || budgetSeq.current !== seq || !isCurrent()) return undefined;
      const nextPreview = await A.preview(recheck.data.input_ref, signal);
      if (budgetSeq.current !== seq || !isCurrent()) return undefined;
      checkedRecheck = recheck;
      return nextPreview;
    }, {
      canCommit: () => budgetSeq.current === seq && checkedRecheck.commit(),
      onCommit: nextPreview => {
        owner.preflight = checkedRecheck.data;
        owner.rechecking = false;
        setConfirmationData(checkedRecheck.data);
        setTimeBudget(seconds);
        applyPreviewValue(nextPreview);
      },
    });
    if (budgetSeq.current === seq && confirmationSession.current === owner) owner.rechecking = false;
    if (outcome.status === 'committed') return true;
    if (outcome.status === 'failed' || outcome.status === 'cancelled') return false;
    return null;
  }
  async function dispatchRun(entry) {
    locked.current = true; setSubmitting(true); setFailure(NO_FAILURE); previewSession.clearError();
    try {
      const receipt = await A.accept(entry.payload, entry.writeToken, entry.requestKey);
      runKey.settle(null);
      confirmationSession.current = null;
      previewSession.clear();
      if (alive.current) {
        setSubmitting(false); setConfirming(false); setEditingBudget(false);
        setAcceptedRun({ inputRef: entry.payload, runRef: receipt.run_ref });
        WorkbenchGuards.clearOwner(guardOwner);
        onNavigate('run', { run_ref: receipt.run_ref });
      }
    } catch (e) {
      runKey.settle(e);
      if (alive.current) setFailure(commandFailure(e, entry.writeToken, e.confirmedUncommitted));
    } finally {
      locked.current = false;
      if (alive.current) setSubmitting(false);
    }
  }
  async function submit() {
    if (locked.current || refreshLock.isRefreshing()) return;
    if (runKey.isUnconfirmed()) return dispatchRun(runKey.frozen());
    if (previewSession.loading || !confirmationSession.current || confirmationSession.current.rechecking
        || !preview || previewSession.valueRef.current !== preview
        || preview.input_ref !== activeInput.current || preview.write_context.capabilities['scheduling.run'] !== true) return;
    const entry = runKey.acquire(preview.write_context.write_token, preview.input_ref);
    return dispatchRun(entry);
  }
  async function replay() {
    if (locked.current || refreshLock.isRefreshing() || !runKey.isUnconfirmed()) return;
    return dispatchRun(runKey.frozen());
  }

  const effectiveRefs = preflight && preflight.effective_batch_refs;
  const matchedPreview = preview && preview.input_ref === inputRef ? preview : null;
  const previewReasons = React.useMemo(
    () => matchedPreview ? matchedPreview.write_context.blocked_reasons.concat(matchedPreview.warnings) : [],
    [matchedPreview]
  );
  const unavailable = matchedPreview && !matchedPreview.write_context.capabilities['scheduling.run']
    ? matchedPreview.write_context.blocked_reasons[0].message : '';
  const effective = matchedPreview ? preflight.effective_config : null;
  const reason = !inputRef ? '请先完成排产检查。' : effectiveRefs && !effectiveRefs.length ? '请先选择要排产的批次。' : hasBlockers ? preflight.blockers[0].message : acceptedRunRef ? '本次排产已受理，请查看排产进度或重新排产检查。'
    : inputUsed ? '这份检查结果已经开始过排产，请点「重新检查」后再开始下一次。' : unavailable;
  return <section className="plana run-job-panel" data-run-job-panel="true" aria-label="候选排产">
    <div className="rj-heading"><div><h3>候选排产</h3><p className="rj-muted">选择范围并完成检查后，计算本次候选方案。</p></div></div>
    <div className="rj-actions"><div className="rj-tools">
      <U.Button icon="play" className={inputRef && effectiveRefs && effectiveRefs.length && !hasBlockers && !acceptedRunRef && !inputUsed ? 'btn primary' : 'btn'} reason={reason} reasonDisplay="tooltip" busy={effectiveBusy} onClick={inspect}>核对并开始排产</U.Button>
      {unavailable && !acceptedRunRef && <U.Button icon="refresh-cw" busy={effectiveBusy} onClick={inspect}>重新核对排产条件</U.Button>}
    </div>{reason && <p className="rj-muted rj-action-reason">{reason}</p>}</div>
    {acceptedRunRef && <div className="rj-notice" role="status"><p>本次排产已受理（排产记录编号：{acceptedRunRef}）。</p>
      <U.Button icon="arrow-right" className="btn primary" onClick={() => onNavigate('run', { run_ref: acceptedRunRef })}>查看本次排产进度</U.Button></div>}
    <WorkbenchError error={error} />
    {matchedPreview && !confirming && <><U.Scope preview={matchedPreview} effective={effective} />{previewReasons.length > 0 && <Reasons key={'run-reasons-' + matchedPreview.input_ref} rows={previewReasons} data={preflight} className="rj-notice" />}</>}
    {confirming && confirmationData && <U.Confirmation preview={preview} preflight={confirmationData} effective={confirmationData.effective_config}
      batches={confirmationData.included_batches.concat(confirmationData.excluded_batches)} operationCount={confirmationData.counts.selected_tasks}
      timeBudget={timeBudget} onBudgetChange={recheckBudget} onEditingBudget={handleEditingBudget} guardOwner={guardOwner} busy={effectiveBusy} submitting={submitting} unconfirmed={unconfirmed} error={error}
      onConfirm={submit} onReplay={replay} onClose={closeConfirmation} onRetry={() => recheckBudget(timeBudget)} />}
  </section>;
}
export { RunJobPanel };
export default RunJobPanel;
