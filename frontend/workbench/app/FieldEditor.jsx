import React from './shared/runtime/react.js';
import C from './FieldContract.js';
import M from './FieldDraftModel.js';
import { Button, ErrorBox, Feedback } from './FieldControls.jsx';
import ResourceControls from './ResourceControls.jsx';
import FieldEditorFields from './FieldEditorFields.jsx';
import { failure, reconcileNotice } from './shared/contract/kit.js';

function FieldEditor({ task, record, action, basis, command, retained, onDraft, onRefresh, onClose, onDone }) {
  const previousReport = React.useMemo(() => action === 'create' ? M.previous(task) : null, [action, task]);
  const [initial] = React.useState(() => M.initialize({ record, action, retained, previousReport }));
  const [draft, setDraft] = React.useState(initial.draft), [baseDraft, setBaseDraft] = React.useState(initial.initialDraft);
  const [suggestions, setSuggestions] = React.useState(initial.suggestions);
  const [error, setError] = React.useState(null);
  const context = record ? record.write_context : task.execution.write_context;
  const currentBaseline = {
    task_ref: task.task_ref, plan_ref: task.plan_ref,
    report_ref: record ? record.report_ref : null,
    revision_ref: record ? record.revision_ref : null,
    closed_out_maintenance: Boolean(task.execution.closed_out_maintenance),
    ...(action === 'create' ? {
      execution_state: task.execution.execution_state,
      report_count: task.execution.reports.length,
      known_completed_quantity: task.execution.known_completed_quantity,
      previous_report_ref: previousReport ? previousReport.report_ref : null,
      previous_revision_ref: previousReport ? previousReport.revision_ref : null
    } : {})
  };
  // 草稿依据就是 baseline 记下的事实：记录版本与任务事实相同、只是换了票的重读自动接纳（草稿照旧，写票随当前详情）；
  // 事实真变了才待核对，由用户采用（报工修订做三方合并）或取消。
  const [baseline, setBaseline] = React.useState(() => retained ? retained.baseline : currentBaseline);
  const changed = JSON.stringify(baseline) !== JSON.stringify(currentBaseline);
  const basisStale = !basis.usable(context.write_token);
  const sameCreateTask = changed && action === 'create' && task.task_ref === baseline.task_ref && task.plan_ref === baseline.plan_ref;
  const createBlocked = sameCreateTask ? C.blocked(context, 'create') : '';
  const sameRecordUpdated = changed && Boolean(record) && task.task_ref === baseline.task_ref && record.report_ref === baseline.report_ref;
  const sameCreateUpdated = sameCreateTask && !createBlocked;
  const canAcceptLatest = sameRecordUpdated || sameCreateUpdated;
  const dirty = C.fields.some(key => !C.sameField(key, draft[key], baseDraft[key]))
    || draft.reason !== baseDraft.reason || draft.declared_operator !== baseDraft.declared_operator
    || command.busy || command.unconfirmed;
  // 自动接纳之后的写入依据可用（读取晚于拒绝）时，收起上次提交的过期反馈；依据仍是被拒前的读取就保留，提示刷新。
  React.useLayoutEffect(() => {
    if (command.stale && !changed && !basisStale) command.clearRejection({ includeStale: true });
  }, [command.stale, changed, basisStale]);
  React.useLayoutEffect(() => { onDraft({ draft, baseline, initialDraft: baseDraft, suggestions, dirty }); }, [draft, baseline, baseDraft, suggestions, dirty, onDraft]);
  const form = React.useRef(null), first = React.useRef(null);
  const title = action === 'create' ? '本次报工' : action === 'supplement' ? '补齐本次报工' : '更正报工';
  const disabled = command.busy || command.phase === 'done' || changed, editLocked = disabled || command.unconfirmed;
  const reason = sameRecordUpdated ? '原报工记录已更新，暂存内容未写入；请核对上方最新记录后点「采用最新记录继续编辑」或取消重选。'
    : sameCreateUpdated ? '当前任务报工资料已更新，暂存内容未写入；请核对上方最新记录后点「采用最新任务资料继续编辑」或取消重选。'
    : sameCreateTask && createBlocked ? createBlocked + ' 请取消后查看最新记录。'
    : changed ? '原记录或任务已变化，暂存内容未写入；请取消后重新核对。'
    : basisStale ? '当前写入依据已过期，请点「刷新写入依据」刷新后再保存。'
    : C.blocked(context, action);
  const shownError = error || command.error;
  React.useEffect(() => {
    form.current.scrollIntoView({ block: 'start', inline: 'nearest' });
    const target = first.current.disabled ? form.current.querySelector('input:not(:disabled),select:not(:disabled),textarea:not(:disabled)') : first.current;
    if (target) target.focus({ preventScroll: true });
  }, []);
  React.useEffect(() => { if (shownError) ResourceControls.focusFirstInvalid(form.current); }, [shownError]);
  React.useEffect(() => {
    if (command.phase !== 'done') return undefined;
    const timer = setTimeout(() => onDone(), 0);
    return () => clearTimeout(timer);
  }, [command.phase, command.result, onDone]);
  function change(key, value) {
    setDraft(current => ({ ...current, [key]: value })); setError(null); command.clearRejection();
    setSuggestions(current => { const next = { ...current }; delete next[key]; return next; });
  }
  function acceptLatestRecord() {
    if (action === 'create') {
      const fresh = C.draft(null);
      const locked = [];
      const next = { ...draft };
      C.fields.forEach(key => {
        if (C.fieldReadonly(task, null, action, key) && !C.sameField(key, draft[key], fresh[key])) {
          next[key] = fresh[key];
          locked.push(C.fieldNames[key]);
        }
      });
      const previousChanged = baseline.previous_report_ref !== currentBaseline.previous_report_ref
        || baseline.previous_revision_ref !== currentBaseline.previous_revision_ref;
      setDraft(next);
      setBaseline(currentBaseline);
      command.clearRejection({ includeStale: true });
      const parts = [];
      const lockNotice = reconcileNotice({ locked });
      if (lockNotice) parts.push(lockNotice);
      if (previousChanged) parts.push('前序有效报工已更新，请重新核对本次实际开工与起止时间后再保存。');
      setError(parts.length ? failure(parts.join(' ')) : null);
      return;
    }
    const fresh = C.draft(record);
    const merged = M.reconcile(draft, baseDraft, fresh, task, record, action);
    merged.draft.reason = draft.reason;
    merged.draft.declared_operator = draft.declared_operator;
    setDraft(merged.draft);
    setBaseDraft(fresh);
    setBaseline(currentBaseline);
    command.clearRejection({ includeStale: true });
    const notice = reconcileNotice(merged);
    setError(notice ? failure(notice) : null);
  }
  async function save(value, next = false) {
    if (command.unconfirmed && !command.busy && command.phase !== 'done') {
      setError(null);
      await command.replay();
      return;
    }
    if (disabled || reason) return;
    try {
      const input = C.input(value, record);
      if (!form.current.reportValidity()) return;
      setError(null);
      await command.submit('execution', action, record ? record.report_ref : task.task_ref, context, input, null,
        { continueAfter: next, previousContext: context, taskRef: task.task_ref, operationRef: task.operation_ref });
    } catch (failure) { setError(failure); }
  }
  function copy() {
    const value = M.copyPrevious(draft, previousReport); setDraft(value); setError(null); command.clearRejection();
    setSuggestions(Object.fromEntries(['actual_start', 'actual_end'].filter(key => value[key]).map(key => [key, '复制自同任务上一条报工，请重新核对'])));
  }
  const fresh = action === 'create';
  const hasPrevious = React.useMemo(() => fresh && Boolean(previousReport), [fresh, previousReport]);
  const mapped = C.fields.concat(['reason', 'declared_operator']);
  return <form ref={form} className="field-editor" aria-label={title} noValidate onSubmit={event => { event.preventDefault(); save(draft); }}>
    <div className="field-editor-heading"><h3>{title}{record ? ' · ' + record.report_no : ''}</h3>
      {fresh && <Button disabled={editLocked} reason={!hasPrevious ? '同任务同工序暂无可复制的有效报工。' : ''} reasonDisplay="inline" onClick={copy}>复制上一条</Button>}</div>
    <FieldEditorFields {...{ task, record, action, draft, suggestions, disabled: editLocked, first, change }} error={shownError} />
    <ErrorBox error={error} excludePaths={mapped} /><Feedback command={command} onDone={onDone} excludePaths={mapped} />
    <div className="field-footer"><Button onClick={onClose} disabled={command.busy}>取消</Button>
      {basisStale && <Button icon="refresh-cw" disabled={command.busy || command.unconfirmed} onClick={onRefresh}>刷新写入依据</Button>}
      {canAcceptLatest && <Button icon="check" disabled={command.busy || command.unconfirmed} onClick={acceptLatestRecord}>{sameRecordUpdated ? '采用最新记录继续编辑' : '采用最新任务资料继续编辑'}</Button>}
      {fresh && <Button disabled={editLocked} reason={reason} reasonDisplay="tooltip" onClick={() => save(draft, true)}>保存并继续</Button>}
      <Button type="submit" icon="check" className="btn primary" disabled={command.unconfirmed ? command.busy || command.phase === 'done' : disabled} busy={command.busy} reason={command.unconfirmed ? '' : reason}>{action === 'correct' ? '保存更正' : '保存报工'}</Button></div>
  </form>;
}
export { FieldEditor };
export default FieldEditor;
