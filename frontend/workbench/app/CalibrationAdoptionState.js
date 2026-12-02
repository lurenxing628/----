import React from './shared/runtime/react.js';
import A from './CalibrationAdoptionAPI.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { useIntentKey, useRefreshLock, NO_FAILURE, commandFailure } from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { equal } from './shared/contract/kit.js';

function useSession({ selected, detail, loading, detailError, stale, onStageRefresh, onCommitted }) {
  const [draft, setDraft] = React.useState({ reason: '', declared_operator: '' });
  const [open, setOpen] = React.useState(false), [consentFor, setConsentFor] = React.useState(null);
  const [result, setResult] = React.useState(null);
  const [busy, setBusy] = React.useState(false), [failure, setFailure] = React.useState(NO_FAILURE);
  const intentKey = useIntentKey('calibration');
  const unconfirmed = intentKey.unconfirmed;
  const mounted = React.useRef(false), lock = React.useRef(false), source = React.useRef(null);
  const refreshLock = useRefreshLock(lock);
  const guardId = React.useId();
  const suggestion = detail && detail.suggestion;
  const bindingKey = suggestion ? JSON.stringify(A.binding(suggestion)) : null;
  const prevSubjectRef = React.useRef(selected), prevBindingKey = React.useRef(bindingKey), resultRef = React.useRef(result);
  resultRef.current = result;
  const lifecycle = useSubjectLifecycle(selected);
  // 结束上一笔已确定的采用失败；结果未知（未决）时不清，原键与它的错误留给重放。
  const clearRejection = React.useCallback(() => {
    if (!intentKey.isUnconfirmed()) setFailure(NO_FAILURE);
  }, [intentKey.isUnconfirmed]);
  // 采用预检经发布门。重检被服务端明确否决或判旧（含预检回包发现模板依据已变的 calibration_source_changed）由发布门撤下预检，
  // 结果未知的失败（500、超时）保留；新预检发布即结束上一笔采用失败（clearRejection），刷新所选模板以 null 交接，不清。
  // 原因与经办人在预检时已规范校验，确认发的是预检交回的 input，所以确认被明确拒绝（rejection）就按票撤下这份预检，没有可就地改正的字段例外。
  const sessionIntent = React.useMemo(() => ({
    isUnconfirmed: intentKey.isUnconfirmed,
    frozen: intentKey.frozen,
    abandon: intentKey.abandon,
    runRefresh: refreshLock.runRefresh,
    rejection: failure.rejection,
    clearRejection
  }), [intentKey.isUnconfirmed, intentKey.frozen, intentKey.abandon, refreshLock.runRefresh, failure.rejection, clearRejection]);
  const previewSession = usePublishedPreview({
    intent: sessionIntent, guardOwner: guardId, getSubject: () => selected,
    tokenOf: value => value.write_context.write_token
  });
  const rawPreview = previewSession.value;
  const preview = rawPreview && (unconfirmed || (
    rawPreview.suggestion.template_operation_ref === selected
    && (!suggestion || equal(A.binding(suggestion), A.binding(rawPreview.suggestion)))
  )) ? rawPreview : null;
  // 勾选只属于勾选时那份预检：预检换新或被撤下，勾选随之失效。
  const consent = preview !== null && consentFor === preview;
  const effectiveBusy = busy || previewSession.loading || refreshLock.refreshing;
  const draftDirty = Boolean(draft.reason || draft.declared_operator || preview);
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: open && lifecycle.guardDirty(draftDirty, { done: Boolean(result), busy: effectiveBusy, unconfirmed }),
    message: unconfirmed ? '上次定额采用结果尚未确认，离开前请先核对。' : '模板定额采用原因、经办人或预检尚未提交。'
  });
  const notified = React.useRef(null), stageRefreshRef = React.useRef(onStageRefresh), committedCallback = React.useRef(onCommitted);
  stageRefreshRef.current = onStageRefresh;
  committedCallback.current = onCommitted;
  source.current = { detail, loading: Boolean(loading), stale };
  const seenDetailRef = React.useRef(detail);
  React.useLayoutEffect(() => {
    if (detail && detail !== seenDetailRef.current) {
      seenDetailRef.current = detail;
      lifecycle.markActive();
      return;
    }
    seenDetailRef.current = detail;
    if (loading || detail) return;
    if (!detailError || detailError.name === 'AbortError') return;
    if (isEntityNotFound(detailError)) lifecycle.markOutOfScope();
  }, [loading, detail, detailError, lifecycle.markActive, lifecycle.markOutOfScope]);
  React.useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  React.useEffect(() => {
    const prevSubject = prevSubjectRef.current;
    const prevBinding = prevBindingKey.current;
    prevSubjectRef.current = selected;
    if (bindingKey !== null) prevBindingKey.current = bindingKey;
    else if (selected !== prevSubject) prevBindingKey.current = null;
    if (resultRef.current !== null || intentKey.isUnconfirmed()) return;
    if (selected !== prevSubject && prevSubject !== null) {
      intentKey.clear();
      previewSession.clear();
      setFailure(NO_FAILURE);
      setDraft({ reason: '', declared_operator: '' });
    } else if (bindingKey !== null && prevBinding !== null && bindingKey !== prevBinding) {
      intentKey.clear();
      previewSession.clear();
    }
  }, [selected, bindingKey, previewSession.clear]);
  React.useEffect(() => {
    if (!stale || resultRef.current !== null || intentKey.isUnconfirmed()) return;
    intentKey.clear();
    previewSession.clear();
  }, [stale, previewSession.clear]);

  function change(value) {
    if (lifecycle.inactive) return;
    previewSession.clear();
    setDraft(value); clearRejection();
  }
  async function inspect() {
    if (lock.current || refreshLock.isRefreshing() || Boolean(loading) || stale || lifecycle.inactive || !detail) return;
    let values; try { values = A.input(draft); } catch (e) { setFailure({ ...NO_FAILURE, error: e }); return; }
    const targetDetail = detail;
    await previewSession.run(
      signal => A.preview(targetDetail.suggestion, values, signal),
      {
        canCommit: () => !source.current.stale && !source.current.loading && targetDetail === source.current.detail,
        onError: e => {
          if (isEntityNotFound(e)) lifecycle.markOutOfScope();
        }
      }
    );
  }
  async function refresh() {
    if (lock.current || refreshLock.isRefreshing()) return;
    let staged = null;
    await previewSession.run(
      async signal => {
        staged = await stageRefreshRef.current(signal);
        if (staged === undefined) return undefined;
        return null;
      },
      {
        canCommit: () => staged.commit(),
        onCommit: () => lifecycle.markActive(),
        onError: problem => {
          if (problem.templateNotFound && isEntityNotFound(problem)) lifecycle.markOutOfScope();
        }
      }
    );
  }
  async function dispatchAdopt(entry) {
    const { preview: frozenPreview } = entry.payload;
    lock.current = true; setBusy(true); setFailure(NO_FAILURE); previewSession.clearError();
    let shouldNotify = false;
    try {
      const value = await A.adopt(frozenPreview, entry.writeToken, entry.requestKey);
      intentKey.settle(null);
      if (mounted.current) {
        resultRef.current = value;
        previewSession.clear();
        setResult(value);
        // RC-6：确收时即去重通知父页刷新一次，点 X 关窗也不漏刷。
        if (notified.current !== value.receipt_ref) {
          notified.current = value.receipt_ref;
          shouldNotify = true;
        }
      }
    } catch (e) {
      intentKey.settle(e);
      if (mounted.current) {
        if (isEntityNotFound(e)) lifecycle.markOutOfScope();
        setFailure(commandFailure(e, entry.writeToken, e.confirmedUncommitted));
      }
    } finally {
      lock.current = false;
      if (mounted.current) setBusy(false);
    }
    if (shouldNotify) committedCallback.current();
  }
  async function submit() {
    if (lock.current || refreshLock.isRefreshing() || previewSession.loading) return;
    if (intentKey.isUnconfirmed()) return dispatchAdopt(intentKey.frozen());
    if (Boolean(loading) || stale || lifecycle.inactive || !preview || !preview.validation.can_adopt || !consent) return;
    const entry = intentKey.acquire(preview.write_context.write_token, { preview });
    return dispatchAdopt(entry);
  }
  async function replay() {
    if (lock.current || refreshLock.isRefreshing() || previewSession.loading || !intentKey.isUnconfirmed()) return;
    return dispatchAdopt(intentKey.frozen());
  }
  function openDialog() {
    if (open || lock.current || refreshLock.isRefreshing()) return;
    previewSession.clear();
    resultRef.current = null;
    setResult(null); setFailure(NO_FAILURE);
    setDraft({ reason: '', declared_operator: '' });
    setOpen(true);
  }
  function finish() {
    if (lock.current || refreshLock.isRefreshing()) return;
    previewSession.clear();
    resultRef.current = null;
    setOpen(false); setResult(null);
    setFailure(NO_FAILURE); setDraft({ reason: '', declared_operator: '' });
  }
  async function close(detailArg) {
    if (lock.current || refreshLock.isRefreshing()) return;
    if (!(detailArg && detailArg.guardConfirmed === true && detailArg.guardOwner === guardOwner) && !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    previewSession.clear();
    intentKey.abandon();
    resultRef.current = null;
    setOpen(false); setFailure(NO_FAILURE);
    setResult(null); setDraft({ reason: '', declared_operator: '' });
  }

  const shownError = previewSession.error || failure.error;
  return {
    result, draft, open, preview, consent, busy: effectiveBusy, unconfirmed, error: shownError,
    inactive: lifecycle.inactive, guardOwner, openDialog, setConsent: checked => setConsentFor(checked ? preview : null),
    change, inspect, refresh, submit, replay, finish, close
  };
}

const CalibrationAdoptionState = { useSession };
export { CalibrationAdoptionState, useSession };
export default CalibrationAdoptionState;
