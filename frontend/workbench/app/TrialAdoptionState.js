import React from './shared/runtime/react.js';
import A from './TrialAdoptionAPI.js';
import RunAdoptionAPI from './RunAdoptionAPI.js';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { failure as makeFailure } from './shared/contract/kit.js';
import { useIntentKey, useRefreshLock, NO_FAILURE, commandFailure } from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { useWriteExpiry } from './shared/session/write-basis.js';

// 一步采用预检回包（含无 baseline 的红灯 DTO）须精确匹配当前草稿身份与请求修订；绿灯由 sameDraft 一并核对基准正式计划。
function matchesDraftPreview(original, value) {
  return value.validation.can_adopt === true
    ? A.sameDraft(original, value)
    : value.draft_ref === original.draft_ref && value.expected_revision === original.revision;
}

function useSession({ data, disabled, onAdopted, beforeOpen, onReloadDraft, onSyncParentDraft }) {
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
  const [open, setOpen] = React.useState(false);
  const [committed, setCommitted] = React.useState(null);
  const result = committed ? committed.receipt : null;
  const committedInput = committed ? committed.input : null;
  const committedPreview = committed ? committed.preview : null;
  const [busy, setBusy] = React.useState(false),
    [cmdFailure, setCmdFailure] = React.useState(NO_FAILURE);
  const [needsParentReload, setNeedsParentReload] = React.useState(false);
  const [reloadError, setReloadError] = React.useState(null);
  const intentKey = useIntentKey(saveAndAdopt ? 'trial-save-and-adopt' : 'trial-adoption');
  const unconfirmed = intentKey.unconfirmed;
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
  // 结束上一笔已确定的采用失败；结果未知（未决）时不清，原键与它的错误留给重放。
  const clearRejection = React.useCallback(() => {
    if (!intentKey.isUnconfirmed()) setCmdFailure(NO_FAILURE);
  }, [intentKey.isUnconfirmed]);
  // 采用预检经发布门：已保存方案绑来源身份与可读状态；一步采用绑当前草稿实体，单次重检可在发布门内先重读父草稿再续发预检，
  // 离开未决命令的唯一确认与成功发布后放弃旧未决键均由发布门统一执行；父重读或预检失败时保留原未决键可重放。
  const subject = saveAndAdopt ? draftRef : disabled ? null : identity;
  const sessionIntent = React.useMemo(
    () => ({
      isUnconfirmed: intentKey.isUnconfirmed,
      frozen: intentKey.frozen,
      abandon: intentKey.abandon,
      runRefresh: refreshLock.runRefresh,
      rejection: cmdFailure.rejection,
      clearRejection,
    }),
    [
      intentKey.isUnconfirmed,
      intentKey.frozen,
      intentKey.abandon,
      refreshLock.runRefresh,
      cmdFailure.rejection,
      clearRejection,
    ],
  );
  const previewSession = usePublishedPreview({
    intent: sessionIntent,
    guardOwner: guardId,
    getSubject: () => subject,
    tokenOf: (value) => value.write_context.write_token,
  });
  const preview =
    previewSession.value && (!saveAndAdopt || matchesDraftPreview(original, previewSession.value))
      ? previewSession.value
      : null;
  const { expired, checkExpired } = useWriteExpiry(
    !result && preview && preview.validation.can_adopt ? preview.write_context.expires_at : null,
  );
  const inspecting = previewSession.loading || refreshLock.refreshing;
  const submitting = busy && !unconfirmed;
  const replaying = busy && unconfirmed;
  const effectiveBusy = busy || inspecting;
  const frozenEntry = intentKey.frozen();
  const frozenValues = frozenEntry ? frozenEntry.payload.values : null;
  const displayedDraft = frozenValues
    ? saveAndAdopt
      ? {
          name: frozenValues.name,
          reason: frozenValues.reason || '',
          declared_operator: frozenValues.declared_operator,
        }
      : { reason: frozenValues.reason || '', declared_operator: frozenValues.declared_operator }
    : draft;
  const editLocked = effectiveBusy || unconfirmed || draftClosed;
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    // 只读核对（预检与刷新）不算未保存内容：守卫只算在途采用、结果未决与用户填写的名称、原因和经办人。
    dirty:
      open &&
      !result &&
      (busy ||
        unconfirmed ||
        (!draftClosed &&
          ((saveAndAdopt && draft.name !== initialName) || !!draft.reason || memory.changed(draft.declared_operator)))),
    message: unconfirmed
      ? '上次正式采用结果尚未确认，离开前请先核对正式计划。'
      : saveAndAdopt
        ? '试调方案名称、采用原因或经办人还没提交。'
        : '正式采用的原因或经办人还没提交。',
  });
  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const clearPreview = previewSession.clear;
  const withdrawPreview = previewSession.withdraw;
  React.useEffect(() => {
    if (reloadingParentRef.current) return;
    const expected = selfReloadIdentityRef.current;
    if (expected !== null) {
      selfReloadIdentityRef.current = null;
      if (expected === identity && (!disabled || draftClosed)) return;
    }
    if (intentKey.isUnconfirmed()) {
      if (saveAndAdopt) withdrawPreview((value) => !matchesDraftPreview(latestOriginalRef.current, value));
      return;
    }
    intentKey.clear();
    clearPreview();
  }, [identity, disabled, draftClosed, saveAndAdopt, clearPreview, withdrawPreview]);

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
    const pending = syncParentDraftRef.current({ draftRef: targetDraftRef, expectedData, requireFreshBaseline });
    if (!pending) return;
    const startIdentity = liveRef.current.identity;
    reloadingParentRef.current = true;
    let freshData = null;
    pending
      .then(
        (nextData) => {
          freshData = nextData;
        },
        (err) => {
          if (mounted.current && err && err.name !== 'AbortError' && liveRef.current.draftRef === targetDraftRef) {
            setNeedsReload(true);
          }
        },
      )
      .finally(() => {
        if (
          freshData &&
          freshData.draft_ref === targetDraftRef &&
          mounted.current &&
          liveRef.current.open &&
          liveRef.current.draftRef === targetDraftRef
        ) {
          const freshIdentity = JSON.stringify(A.draftSource(freshData));
          if (freshIdentity === startIdentity) {
            const freshClosed = freshData.status !== 'editing';
            const alreadySynced =
              liveRef.current.identity === freshIdentity &&
              (!liveRef.current.disabled || liveRef.current.draftClosed || freshClosed);
            selfReloadIdentityRef.current = alreadySynced ? null : freshIdentity;
          }
        }
        reloadingParentRef.current = false;
      });
  }
  async function inspect() {
    if (lock.current || refreshLock.isRefreshing()) return;
    const shouldReloadParent = saveAndAdopt && (needsParentReloadRef.current || intentKey.isUnconfirmed());
    if (!shouldReloadParent && liveRef.current.disabled && !liveRef.current.draftClosed) return;
    const startDraftRef = liveRef.current.draftRef;
    let targetOriginal, startedData, expectedSelfIdentity, expectedSelfPreIdentity;
    await previewSession.run(
      async (signal) => {
        if (!liveRef.current.open) setDraft(openDraft());
        setOpen(true);
        targetOriginal = latestOriginalRef.current;
        startedData = liveRef.current.data;
        expectedSelfIdentity = null;
        expectedSelfPreIdentity = null;
        if (shouldReloadParent) {
          let freshData = null,
            reloadErr = null;
          const preReloadIdentity = liveRef.current.identity;
          reloadingParentRef.current = true;
          setReloadError(null);
          try {
            freshData = await reloadDraftRef.current();
          } catch (err) {
            reloadErr = err;
          } finally {
            if (
              freshData &&
              freshData.draft_ref === startDraftRef &&
              mounted.current &&
              !signal.aborted &&
              liveRef.current.open &&
              liveRef.current.draftRef === startDraftRef
            ) {
              targetOriginal = A.draftSource(freshData);
              startedData = freshData;
              const freshIdentity = JSON.stringify(targetOriginal);
              const freshClosed = freshData.status !== 'editing';
              const alreadySynced =
                liveRef.current.identity === freshIdentity &&
                (!liveRef.current.disabled || liveRef.current.draftClosed || freshClosed);
              selfReloadIdentityRef.current = alreadySynced ? null : freshIdentity;
              expectedSelfIdentity = selfReloadIdentityRef.current;
              expectedSelfPreIdentity = preReloadIdentity;
            }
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
          if (reloadErr || !freshData || freshData.draft_ref !== startDraftRef) {
            setNeedsReload(true);
            setReloadError(
              reloadErr && reloadErr.name !== 'AbortError'
                ? reloadErr
                : makeFailure('草稿刷新未完成，请点击「重新预检」重试。'),
            );
            return undefined;
          }
          previewSession.withdraw((value) => !matchesDraftPreview(targetOriginal, value));
          setNeedsReload(false);
          setReloadError(null);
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
          return matchesDraftPreview(awaitingSelf ? targetOriginal : latestOriginalRef.current, nextValue);
        },
        onCommit: (nextValue) => {
          setNeedsReload(false);
          setReloadError(null);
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
  async function dispatchAdopt(entry) {
    const { preview: frozenPreview, values } = entry.payload;
    const startedData = liveRef.current.data;
    lock.current = true;
    setBusy(true);
    setCmdFailure(NO_FAILURE);
    setReloadError(null);
    previewSession.clearError();
    let receipt = null;
    try {
      receipt = saveAndAdopt
        ? await A.saveAndAdopt(frozenPreview, entry.writeToken, values, entry.requestKey)
        : await A.adopt(frozenPreview, entry.writeToken, values, entry.requestKey);
      intentKey.settle(null);
    } catch (e) {
      intentKey.settle(e);
      const invalidates = RunAdoptionAPI.invalidatesAdoptionPreview(
        e,
        saveAndAdopt ? A.SAVE_AND_ADOPT_FIELDS : RunAdoptionAPI.INPUT_FIELDS,
      );
      if (saveAndAdopt && e && e.code === 'stale_write') {
        setNeedsReload(true);
      }
      if (mounted.current) setCmdFailure(commandFailure(e, entry.writeToken, invalidates));
      if (mounted.current && saveAndAdopt && e && e.code === 'snapshot_stale') {
        triggerParentSync(frozenPreview.draft_ref, startedData, false);
      }
      return;
    } finally {
      lock.current = false;
      if (mounted.current) setBusy(false);
    }
    // 服务端已确收：结清原键并释放忙态后再写经办人记忆、确立回执并通知宿主。
    memory.confirmed(values.declared_operator);
    if (!mounted.current) return;
    setNeedsReload(false);
    setCommitted({ receipt, input: values, preview: frozenPreview });
    callback.current(receipt);
  }
  async function submit() {
    if (lock.current || refreshLock.isRefreshing() || intentKey.isUnconfirmed()) return;
    if (disabled || draftClosed || !preview || !preview.validation.can_adopt) return;
    if ((!saveAndAdopt && !A.sameScenario(original, preview)) || checkExpired()) return;
    let values;
    try {
      values = saveAndAdopt ? A.saveAndAdoptInput(draft) : RunAdoptionAPI.input(draft);
    } catch (e) {
      previewSession.clearError();
      setReloadError(null);
      setCmdFailure({ ...NO_FAILURE, error: e });
      return;
    }
    const entry = intentKey.acquire(preview.write_context.write_token, { preview, values });
    return dispatchAdopt(entry);
  }
  async function replay() {
    if (lock.current || refreshLock.isRefreshing() || !intentKey.isUnconfirmed()) return;
    return intentKey.runReplay(dispatchAdopt, (e, entry) => {
      setReloadError(null);
      previewSession.clearError();
      if (mounted.current) setCmdFailure(commandFailure(e, entry.writeToken, false));
    });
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
    setReloadError(null);
    previewSession.clear();
    intentKey.abandon();
    setOpen(false);
    setCmdFailure(NO_FAILURE);
    if (committed) setCommitted(null);
    setDraft(emptyDraft());
  }

  return {
    saveAndAdopt,
    draftClosed,
    needsParentReload,
    result,
    committedInput,
    committedPreview,
    draft: displayedDraft,
    open,
    preview,
    expired,
    busy: effectiveBusy,
    inspecting,
    submitting,
    replaying,
    unconfirmed,
    editLocked,
    error: reloadError || previewSession.error || cmdFailure.error,
    original,
    disabled,
    guardOwner,
    change: (value) => {
      setDraft(value);
      clearRejection();
      previewSession.clearError();
      setReloadError(null);
    },
    openDialog,
    inspect,
    submit,
    replay,
    close,
  };
}

const TrialAdoptionState = { useSession };
export { TrialAdoptionState, useSession };
export default TrialAdoptionState;
