import React from './shared/runtime/react.js';
import A from './CalibrationAdoptionAPI.js';
import RunAdoptionAPI from './RunAdoptionAPI.js';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { useIntentKey, useRefreshLock, NO_FAILURE, commandFailure } from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { useWriteSettlement } from './shared/session/write-settlement.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { equal } from './shared/contract/kit.js';

// onStageRefresh 是宿主按当前筛选重读列表与所选模板的暂存读取：交回 { inScope, commit() }，commit() 才落到页面，读取失败就抛出；
// 读取期间被别的读取取代时交回 undefined，commit() 时已被取代则交回 false。
// inScope 是后端按完整筛选结果核对的所选模板去留；离开筛选时宿主不读详情，落页面即退选、收起详情。
// 采用确收后由写后读结算（useWriteSettlement）按这次回执调用它：读到并落到页面才关窗，在操作区留下可关闭的成功提示（notice）；
// 读回失败或被取代时窗口保持，SavedResult 给「刷新保存结果」，只重读、不再提交。
// 关窗契约：重读进行中（settlement.loading）锁住全部关闭入口；读回失败或被取代后用户手动关窗，经 settlement.dismiss
// 向操作区补交这张已确收回执的成功提示（页面没落新结果，详情未收起），与读回成功的自动关窗共用“每张回执只交付一次”。
function useSession({ selected, detail, loading, stale, onStageRefresh }) {
  // 经办人按“开窗初值 + 确收后写”：开窗或换模板时读一次初值，服务端确收后才用这次提交的经办人写回。
  const memory = WorkbenchHandlerMemory.useFormMemory();
  const freshDraft = () => ({ reason: '', declared_operator: memory.open() });
  const [draft, setDraft] = React.useState(freshDraft);
  const [open, setOpen] = React.useState(false),
    [notice, setNotice] = React.useState(null);
  const [result, setResult] = React.useState(null);
  const [busy, setBusy] = React.useState(false),
    [failure, setFailure] = React.useState(NO_FAILURE);
  const intentKey = useIntentKey('calibration');
  const unconfirmed = intentKey.unconfirmed;
  const mounted = React.useRef(false),
    lock = React.useRef(false),
    source = React.useRef(null);
  const refreshLock = useRefreshLock(lock);
  const guardId = React.useId();
  const suggestion = detail && detail.suggestion;
  const bindingKey = suggestion ? JSON.stringify(A.binding(suggestion)) : null;
  const prevSubjectRef = React.useRef(selected),
    prevBindingKey = React.useRef(bindingKey),
    resultRef = React.useRef(result);
  resultRef.current = result;
  const lifecycle = useSubjectLifecycle(selected);
  const stageRefreshRef = React.useRef(onStageRefresh);
  stageRefreshRef.current = onStageRefresh;
  // 采用确收后的写后读：模板离开当前筛选时宿主落下新列表并退选，同样算读回，提示里说明已离开筛选。
  const settlement = useWriteSettlement(result ? result.receipt_ref : null, {
    read: async (signal) => {
      const staged = await stageRefreshRef.current(signal);
      if (staged === undefined || !staged.commit()) throw new DOMException('校准列表已被另一次读取取代', 'AbortError');
      return staged;
    },
    onSettled: (staged) => {
      setNotice({ receipt: resultRef.current, leftScope: !staged.inScope });
      finish();
    },
  });
  // 所选模板能否开采用窗、发起预检和提交的唯一资格：有读到的详情，不在读取中、没过期，也没离开当前筛选；不可用时 openReason 是原因。
  // 工具栏按钮、开窗、预检、提交都只看它；未确收的同键重放（intentKey.isUnconfirmed）不受它限制。本会话的停用只来自离开筛选。
  const openReason = lifecycle.inactive
    ? '所选模板已不在当前筛选结果里，请刷新列表后重新选择。'
    : !detail || loading || stale
      ? '请先读取有效的所选模板和完工记录。'
      : '';
  // 结束上一笔已确定的采用失败；结果未知（未决）时不清，原键与它的错误留给重放。
  const clearRejection = React.useCallback(() => {
    if (!intentKey.isUnconfirmed()) setFailure(NO_FAILURE);
  }, [intentKey.isUnconfirmed]);
  // 采用预检经发布门。重检被服务端明确否决或判旧（含预检回包发现模板依据已变的 calibration_source_changed）由发布门撤下预检，
  // 结果未知的失败（500、超时）保留；新预检发布即结束上一笔采用失败（clearRejection），刷新所选模板以 null 交接，不清。
  // 预检不收填写，经办人与原因随确认送出：确认被明确拒绝（rejection，判据见 RunAdoptionAPI.invalidatesAdoptionPreview）按票撤下这份预检，
  // 只有这两项的字段错误能在窗内改正后凭同一份预检重发。
  const sessionIntent = React.useMemo(
    () => ({
      isUnconfirmed: intentKey.isUnconfirmed,
      frozen: intentKey.frozen,
      abandon: intentKey.abandon,
      runRefresh: refreshLock.runRefresh,
      rejection: failure.rejection,
      clearRejection,
    }),
    [
      intentKey.isUnconfirmed,
      intentKey.frozen,
      intentKey.abandon,
      refreshLock.runRefresh,
      failure.rejection,
      clearRejection,
    ],
  );
  const previewSession = usePublishedPreview({
    intent: sessionIntent,
    guardOwner: guardId,
    getSubject: () => selected,
    tokenOf: (value) => value.write_context.write_token,
  });
  const rawPreview = previewSession.value;
  // 模板离开筛选后不再把旧预检当可采用的结论；未确收的重放用冻结的原键，不靠它。
  const preview =
    rawPreview &&
    !lifecycle.inactive &&
    (unconfirmed ||
      (rawPreview.suggestion.template_operation_ref === selected &&
        (!suggestion || equal(A.binding(suggestion), A.binding(rawPreview.suggestion)))))
      ? rawPreview
      : null;
  const effectiveBusy = busy || previewSession.loading || refreshLock.refreshing || settlement.loading;
  // 离开守卫只看在途的采用提交、结果未决与没提交的填写：开窗自动预检和刷新所选模板都是只读读取，不算；
  // 填写只算填了的原因或偏离初值的经办人；确收以后（含写后重读期间）服务端已落盘，也不算。
  const draftDirty = Boolean(draft.reason) || memory.changed(draft.declared_operator);
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: open && lifecycle.guardDirty(draftDirty, { done: Boolean(result), busy, unconfirmed }),
    message: unconfirmed ? '上次定额采用结果尚未确认，离开前请先核对。' : '模板定额采用原因或经办人尚未提交。',
  });
  source.current = { detail, loading: Boolean(loading), stale };
  // 宿主换上新读到的详情（含「刷新所选模板」落到页面时同票读到的详情），说明所选模板仍在当前筛选里，恢复可编辑；这是恢复的唯一入口。
  const seenDetailRef = React.useRef(detail);
  React.useLayoutEffect(() => {
    if (detail && detail !== seenDetailRef.current) lifecycle.markActive();
    seenDetailRef.current = detail;
  }, [detail, lifecycle.markActive]);
  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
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
      setDraft(freshDraft());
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

  // 改填写不撤预检（预检不收填写），只结束上一次的拒绝与读取错误提示，与另两类正式采用一致。
  function change(value) {
    if (lifecycle.inactive) return;
    setDraft(value);
    clearRejection();
    previewSession.clearError();
  }
  async function inspect() {
    if (lock.current || refreshLock.isRefreshing() || openReason) return;
    const targetDetail = detail;
    await previewSession.run((signal) => A.preview(targetDetail.suggestion, signal), {
      canCommit: () => !source.current.stale && !source.current.loading && targetDetail === source.current.detail,
      onError: (e) => {
        if (isEntityNotFound(e)) lifecycle.markOutOfScope();
      },
    });
  }
  // 「刷新所选模板」（确收之前：开窗后手动刷新，或上次提交结果未知）：读到就落到页面，并以 null 交接撤下旧预检；
  // 所选模板已离开当前筛选就只停用编辑：不落页面、不放弃未决的原键，留给「重试核对上次结果」同键重放。
  async function refresh() {
    if (lock.current || refreshLock.isRefreshing()) return;
    let staged = null;
    await previewSession.run(
      async (signal, { isCurrent }) => {
        staged = await stageRefreshRef.current(signal);
        if (staged === undefined) return undefined;
        if (!staged.inScope) {
          if (isCurrent()) lifecycle.markOutOfScope();
          return undefined;
        }
        return null;
      },
      { canCommit: () => staged.commit() },
    );
  }
  async function dispatchAdopt(entry) {
    const { preview: frozenPreview, values } = entry.payload;
    lock.current = true;
    setBusy(true);
    setFailure(NO_FAILURE);
    previewSession.clearError();
    try {
      const value = await A.adopt(frozenPreview, entry.writeToken, values, entry.requestKey);
      intentKey.settle(null);
      memory.confirmed(values.declared_operator);
      if (mounted.current) {
        resultRef.current = value;
        previewSession.clear();
        setResult(value);
      }
    } catch (e) {
      intentKey.settle(e);
      if (mounted.current) {
        if (isEntityNotFound(e)) lifecycle.markOutOfScope();
        setFailure(commandFailure(e, entry.writeToken, RunAdoptionAPI.invalidatesAdoptionPreview(e)));
      }
    } finally {
      lock.current = false;
      if (mounted.current) setBusy(false);
    }
  }
  async function submit() {
    if (lock.current || refreshLock.isRefreshing() || previewSession.loading || intentKey.isUnconfirmed()) return;
    if (openReason || !preview || !preview.validation.can_adopt) return;
    let values;
    try {
      values = RunAdoptionAPI.input(draft);
    } catch (e) {
      previewSession.clearError();
      setFailure({ ...NO_FAILURE, error: e });
      return;
    }
    const entry = intentKey.acquire(preview.write_context.write_token, { preview, values });
    return dispatchAdopt(entry);
  }
  async function replay() {
    if (lock.current || refreshLock.isRefreshing() || previewSession.loading || !intentKey.isUnconfirmed()) return;
    return intentKey.runReplay(dispatchAdopt, (e, entry) => {
      previewSession.clearError();
      if (mounted.current) setFailure(commandFailure(e, entry.writeToken, false));
    });
  }
  // 开窗即自动预检：预检不收填写，不必等原因和经办人。
  function openDialog() {
    if (open || lock.current || refreshLock.isRefreshing() || openReason) return;
    previewSession.clear();
    resultRef.current = null;
    setResult(null);
    setFailure(NO_FAILURE);
    setNotice(null);
    setDraft(freshDraft());
    setOpen(true);
    void inspect();
  }
  function finish() {
    previewSession.clear();
    resultRef.current = null;
    setOpen(false);
    setResult(null);
    setFailure(NO_FAILURE);
    setDraft(freshDraft());
  }
  async function close(detailArg) {
    if (lock.current || refreshLock.isRefreshing() || settlement.loading) return;
    if (
      !(detailArg && detailArg.guardConfirmed === true && detailArg.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    if (!settlement.dismiss(() => setNotice({ receipt: resultRef.current, leftScope: false }))) return;
    intentKey.abandon();
    finish();
  }

  const shownError = previewSession.error || failure.error;
  return {
    result,
    settlement,
    notice,
    draft,
    open,
    preview,
    busy: effectiveBusy,
    submitting: busy,
    unconfirmed,
    error: shownError,
    inactive: lifecycle.inactive,
    openReason,
    guardOwner,
    openDialog,
    dismissNotice: () => setNotice(null),
    change,
    inspect,
    refresh,
    submit,
    replay,
    close,
  };
}

const CalibrationAdoptionState = { useSession };
export { CalibrationAdoptionState, useSession };
export default CalibrationAdoptionState;
