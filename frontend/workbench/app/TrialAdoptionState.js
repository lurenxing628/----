import React from './shared/runtime/react.js';
import A from './TrialAdoptionAPI.js';
import RunAdoptionAPI from './RunAdoptionAPI.js';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { failure as makeFailure } from './shared/contract/kit.js';
import T from './shared/network/transport.js';
import { useRefreshLock, NO_FAILURE, commandFailure } from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';

function useSession({ data, open, setOpen, read, disabled, onAdopted, beforeOpen, onReloadDraft, onSyncParentDraft }) {
  // 经办人按“开窗初值 + 确收后写”：仅在实际开窗初始化草稿时读一次初值，服务端确收后才用这次提交的经办人写回。
  const saveAndAdopt = !data.scenario_ref;
  const draftClosed = saveAndAdopt && data.status !== 'editing';
  const initialName = saveAndAdopt ? data.name || '' : '';
  const memory = WorkbenchHandlerMemory.useFormMemory();
  const emptyDraft = () =>
    saveAndAdopt ? { name: initialName, reason: '', declared_operator: '' } : { reason: '', declared_operator: '' };
  const openDraft = () =>
    saveAndAdopt
      ? { name: initialName, reason: '', declared_operator: memory.open() }
      : { reason: '', declared_operator: memory.open() };
  const [draft, setDraft] = React.useState(emptyDraft);
  const [committed, setCommitted] = React.useState(null);
  const result = committed ? committed.receipt : null;
  const committedInput = committed ? committed.input : null;
  const committedPreview = committed ? committed.preview : null;
  const [busy, setBusy] = React.useState(false),
    [cmdFailure, setCmdFailure] = React.useState(NO_FAILURE);
  const [needsParentReload, setNeedsParentReload] = React.useState(false);
  const mounted = React.useRef(true),
    lock = React.useRef(false),
    opening = React.useRef(false);
  const needsParentReloadRef = React.useRef(false),
    reloadingParentRef = React.useRef(false);
  const selfReloadIdentityRef = React.useRef(null);
  const refreshLock = useRefreshLock(lock);
  const guardId = React.useId();
  const callback = React.useRef(onAdopted);
  callback.current = onAdopted;
  const reloadDraftRef = React.useRef(onReloadDraft);
  reloadDraftRef.current = onReloadDraft;
  const syncParentDraftRef = React.useRef(onSyncParentDraft);
  syncParentDraftRef.current = onSyncParentDraft;
  const original = React.useMemo(() => (saveAndAdopt ? A.draftSource(data) : A.source(data)), [data, saveAndAdopt]);
  const latestOriginalRef = React.useRef(original);
  latestOriginalRef.current = original;
  const identity = JSON.stringify(original);
  const draftRef = saveAndAdopt ? data.draft_ref : null;
  const liveRef = React.useRef(null);
  liveRef.current = { data, disabled, draftClosed, identity, draftRef, open };

  const setNeedsReload = React.useCallback((value) => {
    const next = Boolean(value);
    needsParentReloadRef.current = next;
    if (mounted.current) setNeedsParentReload(next);
  }, []);
  // 结束上一笔采用失败反馈。
  const clearRejection = React.useCallback(() => {
    setCmdFailure(NO_FAILURE);
  }, []);
  // 采用预检经发布门：已保存方案绑来源身份与可读状态；一步采用绑当前草稿实体，单次重检可在发布门内先重读父草稿再续发预检。
  const subject = saveAndAdopt ? draftRef : disabled ? null : identity;
  const sessionIntent = React.useMemo(
    () => ({
      runRefresh: refreshLock.runRefresh,
      rejection: cmdFailure.rejection,
      clearRejection,
    }),
    [refreshLock.runRefresh, cmdFailure.rejection, clearRejection],
  );
  const previewSession = usePublishedPreview({
    intent: sessionIntent,
    getSubject: () => subject,
  });
  const preview =
    previewSession.value && (!saveAndAdopt || A.sameDraft(original, previewSession.value))
      ? previewSession.value
      : null;
  const inspecting = previewSession.loading || refreshLock.refreshing;
  const submitting = busy;
  const effectiveBusy = busy || inspecting;
  const editLocked = effectiveBusy || draftClosed;
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    // 只读核对（预检与刷新）不算未保存内容：守卫只算在途采用与用户填写的名称、原因和经办人。
    dirty:
      open &&
      !result &&
      (busy ||
        (!draftClosed &&
          ((saveAndAdopt && draft.name !== initialName) || !!draft.reason || memory.changed(draft.declared_operator)))),
    message: saveAndAdopt ? '试调方案名称、采用原因或经办人还没提交。' : '正式采用的原因或经办人还没提交。',
  });
  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const clearPreview = previewSession.clear;
  React.useEffect(() => {
    if (reloadingParentRef.current || read.loading) return;
    const expected = selfReloadIdentityRef.current;
    if (expected !== null) {
      selfReloadIdentityRef.current = null;
      if (expected === identity && (!disabled || draftClosed)) return;
    }
    clearPreview();
  }, [identity, disabled, read.loading, draftClosed, clearPreview]);

  async function openDialog() {
    if (open || opening.current || lock.current || refreshLock.isRefreshing() || disabled || draftClosed) return;
    if (saveAndAdopt) {
      const startIdentity = identity;
      opening.current = true;
      let allowed = false;
      try {
        allowed = Boolean(await beforeOpen());
      } finally {
        opening.current = false;
      }
      if (
        !allowed ||
        !mounted.current ||
        liveRef.current.open ||
        liveRef.current.disabled ||
        liveRef.current.draftClosed ||
        liveRef.current.identity !== startIdentity ||
        lock.current ||
        refreshLock.isRefreshing()
      )
        return;
    }
    return inspect();
  }
  function triggerParentSync(targetDraftRef, expectedData, requireFreshBaseline) {
    if (!mounted.current || reloadingParentRef.current) return;
    if (syncParentDraftRef.current({ draftRef: targetDraftRef, expectedData, requireFreshBaseline })) {
      selfReloadIdentityRef.current = liveRef.current.identity;
    }
  }
  async function inspect() {
    if (lock.current || refreshLock.isRefreshing()) return;
    const shouldReloadParent = saveAndAdopt && (needsParentReloadRef.current || read.error);
    if (!shouldReloadParent && liveRef.current.disabled && !liveRef.current.draftClosed) return;
    const startDraftRef = liveRef.current.draftRef;
    let targetOriginal, startedData, expectedSelfIdentity, expectedSelfPreIdentity;
    await previewSession.run(
      async (signal) => {
        if (!liveRef.current.open) {
          setDraft(openDraft());
          setOpen(true);
        }
        targetOriginal = latestOriginalRef.current;
        startedData = liveRef.current.data;
        expectedSelfIdentity = null;
        expectedSelfPreIdentity = null;
        if (shouldReloadParent) {
          const preReloadIdentity = liveRef.current.identity;
          let freshData;
          reloadingParentRef.current = true;
          try {
            freshData = await reloadDraftRef.current();
          } finally {
            reloadingParentRef.current = false;
          }
          if (
            !mounted.current ||
            signal.aborted ||
            !liveRef.current.open ||
            liveRef.current.draftRef !== startDraftRef
          ) {
            return undefined;
          }
          if (!freshData || freshData.draft_ref !== startDraftRef) {
            setNeedsReload(true);
            throw makeFailure('草稿刷新未完成，请点击「重新预检」重试。');
          }
          targetOriginal = A.draftSource(freshData);
          startedData = freshData;
          const freshIdentity = JSON.stringify(targetOriginal);
          const alreadySynced =
            liveRef.current.identity === freshIdentity &&
            (!liveRef.current.disabled || liveRef.current.draftClosed || freshData.status !== 'editing');
          selfReloadIdentityRef.current = alreadySynced ? null : freshIdentity;
          expectedSelfIdentity = selfReloadIdentityRef.current;
          expectedSelfPreIdentity = preReloadIdentity;
          previewSession.withdraw((value) => !A.sameDraft(targetOriginal, value));
          setNeedsReload(false);
        }
        return saveAndAdopt ? A.previewSaveAndAdopt(targetOriginal, signal) : A.preview(targetOriginal, signal);
      },
      {
        canCommit: (nextValue) => {
          if (!saveAndAdopt) return true;
          const awaitingSelf =
            expectedSelfIdentity !== null &&
            selfReloadIdentityRef.current === expectedSelfIdentity &&
            liveRef.current.identity === expectedSelfPreIdentity;
          return A.sameDraft(awaitingSelf ? targetOriginal : latestOriginalRef.current, nextValue);
        },
        onCommit: (nextValue) => {
          setNeedsReload(false);
          if (
            saveAndAdopt &&
            nextValue.validation.can_adopt === false &&
            nextValue.validation.issues.some((item) => item.code === 'trial_baseline_changed')
          ) {
            triggerParentSync(nextValue.draft_ref, startedData, true);
          }
        },
        onError: (problem) => {
          if (saveAndAdopt && problem && problem.code === 'stale_write') {
            setNeedsReload(true);
          }
        },
      },
    );
  }
  async function submit() {
    if (lock.current || refreshLock.isRefreshing() || previewSession.loading) return;
    if (disabled || draftClosed || !preview || !preview.validation.can_adopt) return;
    if (!saveAndAdopt && !A.sameScenario(original, preview)) return;
    let values;
    try {
      values = saveAndAdopt ? A.saveAndAdoptInput(draft) : RunAdoptionAPI.input(draft);
    } catch (e) {
      previewSession.clearError();
      setCmdFailure({ ...NO_FAILURE, error: e });
      return;
    }
    const frozenPreview = preview;
    const startedData = liveRef.current.data;
    const requestKey = T.requestKey(saveAndAdopt ? 'trial-save-and-adopt' : 'trial-adoption');
    lock.current = true;
    setBusy(true);
    setCmdFailure(NO_FAILURE);
    previewSession.clearError();
    let receipt = null;
    try {
      receipt = saveAndAdopt
        ? await A.saveAndAdopt(frozenPreview, values, requestKey)
        : await A.adopt(frozenPreview, values, requestKey);
    } catch (e) {
      const invalidates = RunAdoptionAPI.invalidatesAdoptionPreview(
        e,
        saveAndAdopt ? A.SAVE_AND_ADOPT_FIELDS : RunAdoptionAPI.INPUT_FIELDS,
      );
      if (saveAndAdopt && e && e.code === 'stale_write') {
        setNeedsReload(true);
      }
      if (mounted.current) setCmdFailure(commandFailure(e, frozenPreview.preview_ref, invalidates));
      if (mounted.current && saveAndAdopt && e && e.code === 'snapshot_stale') {
        triggerParentSync(frozenPreview.draft_ref, startedData, false);
      }
      return;
    } finally {
      lock.current = false;
      if (mounted.current) setBusy(false);
    }
    // 服务端已确收：释放忙态后再写经办人记忆、确立回执并通知宿主。
    memory.confirmed(values.declared_operator);
    if (!mounted.current) return;
    setNeedsReload(false);
    setCommitted({ receipt, input: values, preview: frozenPreview });
    callback.current(receipt);
  }
  async function close(detail) {
    if (lock.current || refreshLock.isRefreshing()) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    selfReloadIdentityRef.current = null;
    setNeedsReload(false);
    previewSession.clear();
    setOpen(false);
    setCmdFailure(NO_FAILURE);
    if (committed) setCommitted(null);
    setDraft(emptyDraft());
  }

  return {
    saveAndAdopt,
    draftClosed,
    needsParentReload: needsParentReload || (saveAndAdopt && !!read.error),
    read,
    result,
    committedInput,
    committedPreview,
    draft,
    open,
    preview,
    busy: effectiveBusy,
    inspecting,
    submitting,
    editLocked,
    error: previewSession.error && previewSession.error !== read.error ? previewSession.error : cmdFailure.error,
    original,
    disabled,
    guardOwner,
    change: (value) => {
      setDraft(value);
      clearRejection();
      previewSession.clearError();
    },
    openDialog,
    inspect,
    submit,
    close,
  };
}

const TrialAdoptionState = { useSession };
export { TrialAdoptionState, useSession };
export default TrialAdoptionState;
