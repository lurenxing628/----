import React from './shared/runtime/react.js';
import A from './TrialAdoptionAPI.js';
import RunAdoptionAPI from './RunAdoptionAPI.js';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { useIntentKey, useRefreshLock, NO_FAILURE, commandFailure } from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';

function useSession({ data, disabled, onAdopted }) {
  // 开窗或重置草稿时只读一次本机经办人初值，不随其他标签页实时写入 localStorage 漂移。
  const initialOperator = React.useRef(null);
  function freshDraft() {
    const value = WorkbenchHandlerMemory.read().value;
    initialOperator.current = value;
    return { reason: '', declared_operator: value };
  }
  const [draft, setDraft] = React.useState(freshDraft);
  const [open, setOpen] = React.useState(false), [consentFor, setConsentFor] = React.useState(null);
  const [result, setResult] = React.useState(null), [committedInput, setCommittedInput] = React.useState(null), [committedPreview, setCommittedPreview] = React.useState(null);
  const [busy, setBusy] = React.useState(false), [failure, setFailure] = React.useState(NO_FAILURE);
  const intentKey = useIntentKey('trial-adoption');
  const unconfirmed = intentKey.unconfirmed;
  const mounted = React.useRef(false), lock = React.useRef(false);
  const refreshLock = useRefreshLock(lock);
  const guardId = React.useId();
  const callback = React.useRef(onAdopted);
  callback.current = onAdopted;
  const original = React.useMemo(() => A.source(data), [data]);
  const identity = JSON.stringify(original);
  // 结束上一笔已确定的采用失败；结果未知（未决）时不清，原键与它的错误留给重放。
  const clearRejection = React.useCallback(() => {
    if (!intentKey.isUnconfirmed()) setFailure(NO_FAILURE);
  }, [intentKey.isUnconfirmed]);
  // 采用预检经发布门：绑定的事实是试调方案的来源身份（方案、草稿、基准版本与工序数）及当前是否允许采用，读到的预检仍属同一来源才发布。
  // 结果未知的重检失败保留上次预检；重检被服务端明确否决或判旧，或确认被明确拒绝（rejection，判据见 RunAdoptionAPI.invalidatesAdoptionPreview），
  // 由发布门撤下预检；新预检发布即结束上一笔采用失败（clearRejection）。
  const subject = disabled ? null : identity;
  const sessionIntent = React.useMemo(() => ({
    isUnconfirmed: intentKey.isUnconfirmed,
    frozen: intentKey.frozen,
    abandon: intentKey.abandon,
    runRefresh: refreshLock.runRefresh,
    rejection: failure.rejection,
    clearRejection
  }), [intentKey.isUnconfirmed, intentKey.frozen, intentKey.abandon, refreshLock.runRefresh, failure.rejection, clearRejection]);
  const previewSession = usePublishedPreview({
    intent: sessionIntent, guardOwner: guardId, getSubject: () => subject,
    tokenOf: value => value.write_context.write_token
  });
  const preview = previewSession.value;
  // 勾选只属于勾选时那份已发布预检：预检换新或被撤下，勾选随之失效。
  const consent = preview !== null && consentFor === preview;
  const effectiveBusy = busy || previewSession.loading || refreshLock.refreshing;
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: open && !result && (effectiveBusy || unconfirmed || !!draft.reason || draft.declared_operator !== initialOperator.current || consent),
    message: unconfirmed ? '上次正式采用结果尚未确认，离开前请先核对正式计划。' : '正式采用的原因或经办人还没提交。'
  });
  React.useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const clearPreview = previewSession.clear;
  React.useEffect(() => {
    if (intentKey.isUnconfirmed()) return;
    intentKey.clear(); clearPreview();
  }, [identity, disabled, clearPreview]);

  async function inspect() {
    if (lock.current || refreshLock.isRefreshing() || disabled) return;
    const targetOriginal = original;
    await previewSession.run(signal => {
      if (!open) setDraft(freshDraft());
      setOpen(true);
      return A.preview(targetOriginal, signal);
    });
  }
  async function dispatchAdopt(entry) {
    const { preview: frozenPreview, values } = entry.payload;
    lock.current = true; setBusy(true); setFailure(NO_FAILURE); previewSession.clearError();
    try {
      const receipt = await A.adopt(frozenPreview, entry.writeToken, values, entry.requestKey);
      intentKey.settle(null);
      if (!mounted.current) return;
      setResult(receipt); setCommittedInput(values); setCommittedPreview(frozenPreview);
      callback.current(receipt);
    } catch (e) {
      intentKey.settle(e);
      if (mounted.current) setFailure(commandFailure(e, entry.writeToken, RunAdoptionAPI.invalidatesAdoptionPreview(e)));
    } finally {
      lock.current = false;
      if (mounted.current) setBusy(false);
    }
  }
  async function submit() {
    if (lock.current || refreshLock.isRefreshing()) return;
    if (intentKey.isUnconfirmed()) return dispatchAdopt(intentKey.frozen());
    if (disabled || !preview || !preview.validation.can_adopt || !consent
      || !A.sameScenario(original, preview)) return;
    let values;
    try { values = RunAdoptionAPI.input({ reason: draft.reason, declared_operator: draft.declared_operator }); }
    catch (e) { setFailure({ ...NO_FAILURE, error: e }); return; }
    WorkbenchHandlerMemory.write(values.declared_operator);
    const entry = intentKey.acquire(preview.write_context.write_token, { preview, values });
    return dispatchAdopt(entry);
  }
  async function replay() {
    if (lock.current || refreshLock.isRefreshing() || !intentKey.isUnconfirmed()) return;
    return dispatchAdopt(intentKey.frozen());
  }
  async function close(detail) {
    if (lock.current || refreshLock.isRefreshing()) return;
    if (!(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) && !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    previewSession.clear();
    intentKey.abandon();
    setOpen(false); setFailure(NO_FAILURE);
    if (result) { setResult(null); setCommittedInput(null); setCommittedPreview(null); }
    setDraft(freshDraft());
  }

  return {
    result, committedInput, committedPreview, draft, open, preview, consent, busy: effectiveBusy, unconfirmed, error: previewSession.error || failure.error, original, disabled, guardOwner,
    setConsent: checked => setConsentFor(checked ? preview : null),
    change: value => { setDraft(value); clearRejection(); previewSession.clearError(); },
    inspect, submit, replay, close
  };
}

const TrialAdoptionState = { useSession };
export { TrialAdoptionState, useSession };
export default TrialAdoptionState;
