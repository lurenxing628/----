import React from './shared/runtime/react.js';
import A from './RunAdoptionAPI.js';
import U from './RunAdoptionControls.jsx';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { useIntentKey, useRefreshLock, NO_FAILURE, commandFailure } from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { ref48 } from './shared/contract/kit.js';

function targetOf(candidateRef, candidateDisplay, candidateCatalog) {
  if (candidateDisplay && candidateDisplay.candidate_ref === candidateRef) return candidateDisplay;
  const saved = candidateCatalog.find((candidate) => candidate.candidate_ref === candidateRef);
  return saved && { candidate_ref: saved.candidate_ref, label: saved.label };
}

// onAdopted 收到已确认的采用回执，宿主据此让它打开着的本方案采用记录重读。
function RunAdoptionAction({
  candidateRef,
  candidateDisplay,
  candidateCatalog,
  onAdopted,
  onNavigate,
  externalLocked = false,
  onLockChange,
}) {
  // 经办人按“开窗初值 + 确收后写”：开窗或重置草稿时读一次初值，服务端确收后才用这次提交的经办人写回。
  const memory = WorkbenchHandlerMemory.useFormMemory();
  const freshDraft = () => ({ reason: '', declared_operator: memory.open() });
  const [draft, setDraft] = React.useState(freshDraft),
    [committedInput, setCommittedInput] = React.useState(null);
  const [result, setResult] = React.useState(null),
    [open, setOpen] = React.useState(false);
  const [busy, setBusy] = React.useState(false),
    [failure, setFailure] = React.useState(NO_FAILURE);
  const intentKey = useIntentKey('adoption');
  const unconfirmed = intentKey.unconfirmed;
  const alive = React.useRef(false),
    lock = React.useRef(false);
  const refreshLock = useRefreshLock(lock);
  const guardId = React.useId();
  // 结束上一笔已确定的采用失败；结果未知（未决）时不清，原键与它的错误留给重放。
  const clearRejection = React.useCallback(() => {
    if (!intentKey.isUnconfirmed()) setFailure(NO_FAILURE);
  }, [intentKey.isUnconfirmed]);
  // 采用预检经发布门：绑定当前候选与未决意图，有未决先确认离开、加刷新锁，读到的预检仍属当前候选才发布。
  // 结果未知的重检失败保留上次预检；重检被服务端明确否决或判旧，或确认被明确拒绝（rejection，判据见 RunAdoptionAPI.invalidatesAdoptionPreview），
  // 由发布门撤下预检；新预检发布即结束上一笔采用失败（clearRejection）。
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
    getSubject: () => candidateRef,
    tokenOf: (value) => value.write_context.write_token,
  });
  const preview = previewSession.value;
  const effectiveBusy = busy || previewSession.loading || refreshLock.refreshing;
  const adoptionLocked = effectiveBusy || unconfirmed;
  const onLockChangeRef = React.useRef(onLockChange);
  onLockChangeRef.current = onLockChange;
  React.useEffect(() => {
    if (onLockChangeRef.current) onLockChangeRef.current(adoptionLocked);
  }, [adoptionLocked]);
  React.useEffect(
    () => () => {
      if (onLockChangeRef.current) onLockChangeRef.current(false);
    },
    [],
  );
  // 离开确认只算在途采用提交（busy）、结果未决与已填的原因或改过的经办人；开窗自动预检与重检只是读取，不拦离开。
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: open && !result && (busy || unconfirmed || !!draft.reason || memory.changed(draft.declared_operator)),
    message: unconfirmed ? '上次正式采用结果尚未确认，离开前请先核对正式计划。' : '正式采用的原因或经办人还没提交。',
  });
  React.useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  // 换了当前候选：还没提交的预检、在途预检和同键意图都属于上一个候选，一并作废重建；未确认提交期间保持冻结。
  const clearPreview = previewSession.clear;
  React.useEffect(() => {
    if (intentKey.isUnconfirmed()) return;
    clearPreview();
    intentKey.clear();
    setResult(null);
    setCommittedInput(null);
    setFailure(NO_FAILURE);
    setOpen(false);
    setDraft(freshDraft());
  }, [candidateRef, clearPreview]);

  async function inspect() {
    if (externalLocked || lock.current || refreshLock.isRefreshing() || !ref48(candidateRef)) return;
    const targetRef = candidateRef;
    await previewSession.run((signal) => {
      if (!open) setDraft(freshDraft());
      setOpen(true);
      return A.preview(targetRef, signal);
    });
  }
  async function dispatchAdopt(entry) {
    const { preview: frozenPreview, values } = entry.payload;
    lock.current = true;
    setBusy(true);
    setFailure(NO_FAILURE);
    previewSession.clearError();
    try {
      const receipt = await A.adopt(frozenPreview, entry.writeToken, values, entry.requestKey);
      intentKey.settle(null);
      memory.confirmed(values.declared_operator);
      if (alive.current) {
        setResult(receipt);
        setCommittedInput(values);
        onAdopted(receipt);
      }
    } catch (e) {
      intentKey.settle(e);
      if (alive.current) setFailure(commandFailure(e, entry.writeToken, A.invalidatesAdoptionPreview(e)));
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function submit() {
    if (externalLocked || lock.current || refreshLock.isRefreshing() || intentKey.isUnconfirmed()) return;
    if (!preview || !preview.validation.can_adopt || candidateRef !== preview.candidate_ref) return;
    let values;
    try {
      values = A.input(draft);
    } catch (e) {
      previewSession.clearError();
      setFailure({ ...NO_FAILURE, error: e });
      return;
    }
    const entry = intentKey.acquire(preview.write_context.write_token, { preview, values });
    return dispatchAdopt(entry);
  }
  async function replay() {
    if (externalLocked || lock.current || refreshLock.isRefreshing() || !intentKey.isUnconfirmed()) return;
    return intentKey.runReplay(dispatchAdopt, (e, entry) => {
      previewSession.clearError();
      if (alive.current) setFailure(commandFailure(e, entry.writeToken, false));
    });
  }
  async function close(detail) {
    if (lock.current || refreshLock.isRefreshing()) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    previewSession.clear();
    intentKey.abandon();
    setOpen(false);
    setFailure(NO_FAILURE);
    if (result) {
      setResult(null);
      setCommittedInput(null);
    }
    setDraft(freshDraft());
  }

  const canStart = ref48(candidateRef);
  const label = '采用前核对';
  const display = preview || { candidate_ref: candidateRef || '未指定' };
  const targetDisplay = targetOf(display.candidate_ref, candidateDisplay, candidateCatalog);
  return (
    <span className="plana run-adoption-action" data-run-adoption-action="true">
      <U.Button
        icon="check"
        className="btn primary"
        disabled={!canStart || externalLocked}
        onClick={inspect}
        aria-expanded={open}
        aria-label={targetDisplay ? '采用前核对 ' + targetDisplay.label : label}
        title={targetDisplay ? '采用前核对 ' + targetDisplay.label : undefined}
        busy={effectiveBusy && !open}
      >
        {label}
      </U.Button>
      {open && (
        <U.Dialog
          value={display}
          result={result}
          committedInput={committedInput}
          preview={preview}
          draft={draft}
          busy={effectiveBusy}
          submitting={busy}
          unconfirmed={unconfirmed}
          externalLocked={externalLocked}
          candidateDisplay={targetDisplay}
          canStart={canStart}
          error={previewSession.error || failure.error}
          guardOwner={guardOwner}
          onChange={(value) => {
            setDraft(value);
            clearRejection();
            previewSession.clearError();
          }}
          onClose={close}
          onPreview={inspect}
          onConfirm={submit}
          onReplay={replay}
          onNavigate={onNavigate}
        />
      )}
    </span>
  );
}
export { RunAdoptionAction };
export default RunAdoptionAction;
