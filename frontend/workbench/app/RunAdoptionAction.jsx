import React from './shared/runtime/react.js';
import A from './RunAdoptionAPI.js';
import U from './RunAdoptionControls.jsx';
import T from './shared/network/transport.js';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { useRefreshLock, NO_FAILURE, commandFailure } from './shared/session/command-session.js';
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
  const alive = React.useRef(false),
    lock = React.useRef(false);
  const refreshLock = useRefreshLock(lock);
  const guardId = React.useId();
  const clearRejection = React.useCallback(() => {
    setFailure(NO_FAILURE);
  }, []);
  const sessionIntent = React.useMemo(
    () => ({
      runRefresh: refreshLock.runRefresh,
      rejection: failure.rejection,
      clearRejection,
    }),
    [refreshLock.runRefresh, failure.rejection, clearRejection],
  );
  const previewSession = usePublishedPreview({
    intent: sessionIntent,
    getSubject: () => candidateRef,
  });
  const preview = previewSession.value;
  const effectiveBusy = busy || previewSession.loading || refreshLock.refreshing;
  const onLockChangeRef = React.useRef(onLockChange);
  onLockChangeRef.current = onLockChange;
  React.useEffect(() => {
    if (onLockChangeRef.current) onLockChangeRef.current(effectiveBusy);
  }, [effectiveBusy]);
  React.useEffect(
    () => () => {
      if (onLockChangeRef.current) onLockChangeRef.current(false);
    },
    [],
  );
  // 离开确认只算在途采用提交（busy）与已填的原因或改过的经办人；开窗自动预检与重检只是读取，不拦离开。
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: open && !result && (busy || !!draft.reason || memory.changed(draft.declared_operator)),
    message: '正式采用的原因或经办人还没提交。',
  });
  React.useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  // 换了当前候选：还没提交的预检、在途预检都属于上一个候选，一并作废重建。
  const clearPreview = previewSession.clear;
  React.useEffect(() => {
    clearPreview();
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
  async function submit() {
    if (externalLocked || lock.current || refreshLock.isRefreshing()) return;
    if (!preview || !preview.validation.can_adopt || !preview.preview_ref || candidateRef !== preview.candidate_ref)
      return;
    let values;
    try {
      values = A.input(draft);
    } catch (e) {
      previewSession.clearError();
      setFailure({ ...NO_FAILURE, error: e });
      return;
    }
    const frozenPreview = preview;
    const requestKey = T.requestKey('adoption');
    lock.current = true;
    setBusy(true);
    setFailure(NO_FAILURE);
    previewSession.clearError();
    try {
      const receipt = await A.adopt(frozenPreview, values, requestKey);
      memory.confirmed(values.declared_operator);
      if (alive.current) {
        setResult(receipt);
        setCommittedInput(values);
        onAdopted(receipt);
      }
    } catch (e) {
      if (alive.current) setFailure(commandFailure(e, frozenPreview.preview_ref, A.invalidatesAdoptionPreview(e)));
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function close(detail) {
    if (lock.current || refreshLock.isRefreshing()) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    previewSession.clear();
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
          onNavigate={onNavigate}
        />
      )}
    </span>
  );
}
export { RunAdoptionAction };
export default RunAdoptionAction;
