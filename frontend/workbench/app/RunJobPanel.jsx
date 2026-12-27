import { Reasons } from './PreflightControls.jsx';
import { useFormErrorReveal } from './ResourceControls.jsx';
import A from './RunJobAPI.js';
import U from './RunJobControls.jsx';
import React from './shared/runtime/react.js';
import { commandFailure, NO_FAILURE, useIntentKey, useRefreshLock } from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { WorkbenchError } from './WorkbenchReferences.jsx';

function RunJobPanel({ preflight, preflightOwner, onRecheck, onNavigate }) {
  const [confirming, setConfirming] = React.useState(false);
  const [confirmationData, setConfirmationData] = React.useState(null);
  const [submitting, setSubmitting] = React.useState(false);
  const [failure, setFailure] = React.useState(NO_FAILURE);
  const [acceptedRun, setAcceptedRun] = React.useState(null);
  // 预览答复这份检查结果已经开始过排产（409 input_already_used）时记下它：这张检查票不能再核对，只能重新排产检查换新票。
  const [usedInput, setUsedInput] = React.useState(null);
  const runKey = useIntentKey('run');
  const alive = React.useRef(false),
    locked = React.useRef(false),
    tierSeq = React.useRef(0);
  const refreshLock = useRefreshLock(locked);
  const confirmationSession = React.useRef(null),
    activeInput = React.useRef(null),
    panelRef = React.useRef(null),
    feedbackRef = React.useRef(null);
  const inputRef = preflight ? preflight.input_ref : null;
  const hasBlockers = Boolean(preflight && preflight.blockers.length > 0);
  const acceptedRunRef = acceptedRun && acceptedRun.inputRef === inputRef ? acceptedRun.runRef : null;
  const inputUsed = inputRef !== null && usedInput === inputRef;
  activeInput.current = inputRef;
  const unconfirmed = runKey.unconfirmed;
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    dirty: confirming && (submitting || unconfirmed),
    message: submitting ? '正在提交排产，离开前请等待结果返回。' : '上次排产提交结果尚未确认，离开前请先核对排产记录。',
  });
  // 结束上一笔已确定的提交失败；结果未知（未决）时不清，原键与它的错误留给重放。
  const clearRejection = React.useCallback(() => {
    if (!runKey.isUnconfirmed()) setFailure(NO_FAILURE);
  }, [runKey.isUnconfirmed]);
  // 排产预检经发布门：确认被明确拒绝（rejection）时按票撤下被拒的那份预检；重检（含改搜索深度时先做的排产检查）被服务端明确否决
  // 或判旧也撤下，结果未知的失败保留；新预检发布即结束上一笔提交失败（clearRejection）。本次读取错误优先于上一笔提交错误显示。
  const runSession = React.useMemo(
    () => ({
      isUnconfirmed: runKey.isUnconfirmed,
      frozen: runKey.frozen,
      abandon: runKey.abandon,
      runRefresh: refreshLock.runRefresh,
      rejection: failure.rejection,
      clearRejection,
    }),
    [runKey.isUnconfirmed, runKey.frozen, runKey.abandon, refreshLock.runRefresh, failure.rejection, clearRejection],
  );
  const previewSession = usePublishedPreview({
    intent: runSession,
    guardOwner,
    getSubject: () => confirmationSession.current,
    tokenOf: (value) => value.write_context.write_token,
  });
  const preview = previewSession.value;
  const error = previewSession.error || failure.error;
  const effectiveBusy = submitting || previewSession.loading || refreshLock.refreshing;
  useFormErrorReveal({
    error,
    scopeRef: panelRef,
    feedbackRef,
    active: !(confirming && confirmationData),
  });

  function clearConfirmation() {
    tierSeq.current++;
    confirmationSession.current = null;
    runKey.clear();
    previewSession.clear();
    setConfirming(false);
    setConfirmationData(null);
    setFailure(NO_FAILURE);
  }
  async function closeConfirmation(detail) {
    if (locked.current) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    runKey.abandon();
    clearConfirmation();
  }
  React.useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      tierSeq.current++;
      confirmationSession.current = null;
    };
  }, []);
  React.useEffect(() => {
    setAcceptedRun((prev) => (prev && prev.inputRef === inputRef ? prev : null));
  }, [inputRef]);
  React.useEffect(() => {
    if (runKey.isUnconfirmed()) return;
    // A search depth check continues the same confirmation even while the parent clears its old result.
    // Its owner also prevents a closed confirmation from reopening when a check has already finished.
    if (preflightOwner) {
      if (confirmationSession.current !== preflightOwner) clearConfirmation();
      return;
    }
    if (!inputRef && confirmationSession.current && confirmationSession.current.rechecking) return;
    clearConfirmation();
  }, [inputRef, preflightOwner]);

  function applyPreviewValue(value) {
    setConfirming(value.write_context.capabilities['scheduling.run']);
  }
  async function inspect() {
    if (
      locked.current ||
      refreshLock.isRefreshing() ||
      previewSession.loading ||
      !inputRef ||
      hasBlockers ||
      acceptedRunRef ||
      inputUsed ||
      runKey.isUnconfirmed()
    )
      return;
    const owner = { preflight, rechecking: false };
    confirmationSession.current = owner;
    if (preview && preview.input_ref !== inputRef) previewSession.clear();
    setConfirmationData(preflight);
    setConfirming(false);
    await previewSession.run((signal) => A.preview(preflight.input_ref, signal), {
      onCommit: applyPreviewValue,
      onError: (problem) => {
        if (problem.code === 'input_already_used') setUsedInput(preflight.input_ref);
      },
    });
  }
  // 选回已核对的搜索深度：撤下在途的重新检查，已发布的核对结果照旧可提交。
  function cancelTierRecheck() {
    if (confirmationSession.current && confirmationSession.current.rechecking) {
      tierSeq.current++;
      confirmationSession.current.rechecking = false;
      previewSession.cancel();
    }
  }
  // 按档位重新检查并核对。chosen：用户在确认窗主动选了这一档，检查提交时由排产检查页随结果写进当前草稿（tierOverride）；
  // 「重新核对」按这份检查的档位重做，不改草稿是否显式带档位，没指定档位的草稿不会被固化成默认档。
  async function recheckTier(tier, chosen) {
    const owner = confirmationSession.current;
    if (locked.current || !owner) return false;
    const seq = ++tierSeq.current;
    let checkedRecheck = null;
    const outcome = await previewSession.run(
      async (signal, { isCurrent }) => {
        owner.rechecking = true;
        const baseInput = owner.preflight.normalized_input;
        const nextInput = { ...baseInput, batch_refs: owner.preflight.selected_batch_refs, search_depth_tier: tier };
        const recheck = await onRecheck(nextInput, signal, owner, chosen ? tier : undefined);
        if (!recheck || tierSeq.current !== seq || !isCurrent()) return undefined;
        const nextPreview = await A.preview(recheck.data.input_ref, signal);
        if (tierSeq.current !== seq || !isCurrent()) return undefined;
        checkedRecheck = recheck;
        return nextPreview;
      },
      {
        canCommit: () => tierSeq.current === seq && checkedRecheck.commit(),
        onCommit: (nextPreview) => {
          owner.preflight = checkedRecheck.data;
          owner.rechecking = false;
          setConfirmationData(checkedRecheck.data);
          applyPreviewValue(nextPreview);
        },
      },
    );
    if (tierSeq.current === seq && confirmationSession.current === owner) owner.rechecking = false;
    if (outcome.status === 'committed') return true;
    if (outcome.status === 'failed' || outcome.status === 'cancelled') return false;
    return null;
  }
  async function dispatchRun(entry) {
    locked.current = true;
    setSubmitting(true);
    setFailure(NO_FAILURE);
    previewSession.clearError();
    try {
      const receipt = await A.accept(entry.payload, entry.writeToken, entry.requestKey);
      runKey.settle(null);
      confirmationSession.current = null;
      previewSession.clear();
      if (alive.current) {
        setSubmitting(false);
        setConfirming(false);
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
    if (locked.current || refreshLock.isRefreshing() || runKey.isUnconfirmed()) return;
    if (
      previewSession.loading ||
      !confirmationSession.current ||
      confirmationSession.current.rechecking ||
      !preview ||
      previewSession.valueRef.current !== preview ||
      preview.input_ref !== activeInput.current ||
      preview.write_context.capabilities['scheduling.run'] !== true
    )
      return;
    const entry = runKey.acquire(preview.write_context.write_token, preview.input_ref);
    return dispatchRun(entry);
  }
  async function replay() {
    if (locked.current || refreshLock.isRefreshing() || !runKey.isUnconfirmed()) return;
    return runKey.runReplay(dispatchRun, (e, entry) => {
      previewSession.clearError();
      if (alive.current) setFailure(commandFailure(e, entry.writeToken, false));
    });
  }

  const effectiveRefs = preflight && preflight.effective_batch_refs;
  const matchedPreview = preview && preview.input_ref === inputRef ? preview : null;
  const previewReasons = React.useMemo(
    () => (matchedPreview ? matchedPreview.write_context.blocked_reasons.concat(matchedPreview.warnings) : []),
    [matchedPreview],
  );
  const unavailable =
    matchedPreview && !matchedPreview.write_context.capabilities['scheduling.run']
      ? matchedPreview.write_context.blocked_reasons[0].message
      : '';
  const effective = matchedPreview ? preflight.effective_config : null;
  const reason = !inputRef
    ? '请先完成排产检查。'
    : effectiveRefs && !effectiveRefs.length
      ? '请先选择要排产的批次。'
      : hasBlockers
        ? preflight.blockers[0].message
        : acceptedRunRef
          ? '本次排产已提交，请查看排产进度或重新排产检查。'
          : inputUsed
            ? '这份检查结果已经开始过排产，请点「重新检查」后再开始下一次。'
            : unavailable;
  return (
    <section ref={panelRef} className="plana run-job-panel" data-run-job-panel="true" aria-label="候选排产">
      <div className="rj-heading">
        <div>
          <h3>候选排产</h3>
        </div>
      </div>
      <div className="rj-actions">
        <div className="rj-tools">
          <U.Button
            icon="play"
            className={
              inputRef && effectiveRefs && effectiveRefs.length && !hasBlockers && !acceptedRunRef && !inputUsed
                ? 'btn primary'
                : 'btn'
            }
            reason={reason}
            reasonDisplay="tooltip"
            busy={effectiveBusy && !confirming && !unavailable}
            disabled={effectiveBusy}
            onClick={inspect}
          >
            核对并开始排产
          </U.Button>
          {unavailable && !acceptedRunRef && (
            <U.Button icon="refresh-cw" busy={effectiveBusy && !confirming} disabled={effectiveBusy} onClick={inspect}>
              重新核对排产条件
            </U.Button>
          )}
        </div>
        {reason && <p className="rj-muted rj-action-reason">{reason}</p>}
      </div>
      {acceptedRunRef && (
        <div className="rj-notice" role="status">
          <p>本次排产已提交，正在后台计算。</p>
          <U.Button
            icon="arrow-right"
            className="btn primary"
            onClick={() => onNavigate('run', { run_ref: acceptedRunRef })}
          >
            查看本次排产进度
          </U.Button>
        </div>
      )}
      <WorkbenchError ref={feedbackRef} error={error} />
      {matchedPreview && !confirming && (
        <>
          <U.Scope preview={matchedPreview} effective={effective} />
          {previewReasons.length > 0 && (
            <Reasons
              key={'run-reasons-' + matchedPreview.input_ref}
              rows={previewReasons}
              data={preflight}
              className="rj-notice"
            />
          )}
        </>
      )}
      {confirming && confirmationData && (
        <U.Confirmation
          preview={preview}
          preflight={confirmationData}
          effective={confirmationData.effective_config}
          batches={confirmationData.included_batches.concat(confirmationData.excluded_batches)}
          operationCount={confirmationData.counts.selected_tasks}
          onTierChange={(tier) => recheckTier(tier, true)}
          onCancelRecheck={cancelTierRecheck}
          guardOwner={guardOwner}
          busy={effectiveBusy}
          submitting={submitting}
          unconfirmed={unconfirmed}
          error={error}
          onConfirm={submit}
          onReplay={replay}
          onClose={closeConfirmation}
          onRetry={() => recheckTier(confirmationData.run_options.search_depth_tier, false)}
        />
      )}
    </section>
  );
}
export { RunJobPanel };
export default RunJobPanel;
