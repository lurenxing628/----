import C from './FieldContract.js';
import { Button, ErrorBox, Feedback, Modal } from './FieldControls.jsx';
import M from './FieldDraftModel.js';
import FieldEditorFields from './FieldEditorFields.jsx';
import ResourceControls from './ResourceControls.jsx';
import ResourceContract from './resource-contract.js';
import { failure, reconcileNotice } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';

const RESOURCE_FIELDS = [
  ['actual_machine_ref', 'machine'],
  ['actual_operator_ref', 'operator'],
];

function newReportRef() {
  const bytes = new Uint8Array(24);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

function selectedResourcesFromReport(report) {
  if (!report) return {};
  const result = {};
  RESOURCE_FIELDS.forEach(([key, kind]) => {
    const ref = report[key];
    if (!ref) return;
    const businessCode = report['actual_' + kind + '_business_code'];
    const label = report['actual_' + kind + '_label'];
    if (!label && !businessCode) return;
    result[key] = {
      ref,
      business_code: businessCode,
      label: label || businessCode,
      status: null,
      fields: {},
    };
  });
  return result;
}

function syncSelectedResources(current, targetDraft, latestByKey) {
  const next = {};
  let changed = false;
  RESOURCE_FIELDS.forEach(([key]) => {
    const ref = targetDraft[key];
    const existing = current[key];
    if (!ref) {
      if (existing) changed = true;
      return;
    }
    const kept = existing && existing.ref === ref ? existing : null;
    const latest = latestByKey[key] && latestByKey[key].ref === ref ? latestByKey[key] : null;
    if (latest) {
      const merged = kept && kept.status != null ? { ...latest, status: kept.status } : latest;
      next[key] = merged;
      if (!kept || kept.business_code !== merged.business_code || kept.label !== merged.label) changed = true;
    } else if (kept) {
      next[key] = kept;
    } else if (existing) {
      changed = true;
    }
  });
  return changed ? next : current;
}

// refreshing：宿主列表或这道工序的详情正在重读（详情照常显示上一次读回），这期间填写与保存锁住，等读回后接着编辑。
// 确收后由 FieldWorkspace 收起编辑器、记经办人并重读（「保存并继续」等新详情读回再开下一条），编辑器不另行收口。
function FieldEditor({
  task,
  record,
  action,
  command,
  retained,
  refreshing,
  refreshVersion = 0,
  onDraft,
  onRefresh,
  onClose,
}) {
  const previousReport = React.useMemo(() => (action === 'create' ? M.previous(task) : null), [action, task]);
  const sourceReport = record || previousReport;
  // 经办人按“开窗初值 + 确收后写”：开窗读一次本机记忆作草稿与脏判断基线的初值，服务端确收后才写回。
  const memory = WorkbenchHandlerMemory.useFormMemory();
  const [initial] = React.useState(
    () => retained || M.initialize({ record, action, previousReport, handler: memory.open() }),
  );
  const [draft, setDraft] = React.useState(initial.draft),
    [baseDraft, setBaseDraft] = React.useState(initial.initialDraft);
  const [suggestions, setSuggestions] = React.useState(initial.suggestions);
  const [selectedResources, setSelectedResources] = React.useState(() =>
    syncSelectedResources(
      retained && retained.selectedResources ? retained.selectedResources : {},
      initial.draft,
      selectedResourcesFromReport(sourceReport),
    ),
  );
  const lastSourceReportRef = React.useRef(sourceReport);
  const [refreshedResources, setRefreshedResources] = React.useState(null);
  const [choiceStates, setChoiceStates] = React.useState({});
  const handleChoiceVerification = React.useCallback((fieldKey, status) => {
    setChoiceStates((current) => {
      if (status === null) {
        if (!(fieldKey in current)) return current;
        const next = { ...current };
        delete next[fieldKey];
        return next;
      }
      if (current[fieldKey] === status) return current;
      return { ...current, [fieldKey]: status };
    });
  }, []);
  const [error, setError] = React.useState(null);
  const context = record || task.execution;
  const currentSubject = record || task;
  const submittedSubjectRef = React.useRef(null);
  const currentBaseline = {
    task_ref: task.task_ref,
    plan_ref: task.plan_ref,
    report_ref: record ? record.report_ref : null,
    revision_ref: record ? record.revision_ref : null,
    closed_out_maintenance: Boolean(task.execution.closed_out_maintenance),
    ...(action === 'create'
      ? {
          execution_state: task.execution.execution_state,
          report_count: task.execution.reports.length,
          known_completed_quantity: task.execution.known_completed_quantity,
          unknown_record_count: task.execution.unknown_record_count,
          open_pause_ref: task.execution.open_pause ? task.execution.open_pause.pause_ref : null,
          previous_report_ref: previousReport ? previousReport.report_ref : null,
          previous_revision_ref: previousReport ? previousReport.revision_ref : null,
        }
      : {}),
  };
  // 草稿依据就是 baseline 记下的事实：记录版本与任务事实相同、只是重新读取时自动接纳（草稿照旧）；
  // 事实真变了才待核对，由用户采用（报工修订做三方合并）或取消。
  const [baseline, setBaseline] = React.useState(() => (retained ? retained.baseline : currentBaseline));
  const changed = JSON.stringify(baseline) !== JSON.stringify(currentBaseline);
  const basisStale = Boolean(command.stale && submittedSubjectRef.current === currentSubject);
  const sameCreateTask =
    changed && action === 'create' && task.task_ref === baseline.task_ref && task.plan_ref === baseline.plan_ref;
  const createBlocked = sameCreateTask ? C.blocked(context, 'create') : '';
  const sameRecordUpdated =
    changed && Boolean(record) && task.task_ref === baseline.task_ref && record.report_ref === baseline.report_ref;
  const sameCreateUpdated = sameCreateTask && !createBlocked;
  const canAcceptLatest = sameRecordUpdated || sameCreateUpdated;
  const dirty =
    C.fields.some((key) => !C.sameField(key, draft[key], baseDraft[key])) ||
    draft.reason !== baseDraft.reason ||
    draft.declared_operator !== baseDraft.declared_operator ||
    command.busy;
  // 详情刷新带来新的报工或前序报告时，与当前草稿同 ref 的资源立即同步最新编码与名称，并交出权威刷新资料，不动用户脏草稿；首挂已在初始化同步过，跳过重复运行。
  React.useLayoutEffect(() => {
    if (lastSourceReportRef.current === sourceReport) return;
    lastSourceReportRef.current = sourceReport;
    const refreshed = selectedResourcesFromReport(sourceReport);
    setSelectedResources((current) => syncSelectedResources(current, draft, refreshed));
    setRefreshedResources(Object.keys(refreshed).length ? refreshed : null);
  }, [sourceReport]);
  // 自动接纳之后的写入依据可用（读取晚于拒绝）时，收起上次提交的过期反馈；依据仍是被拒前的读取就保留，提示刷新。
  React.useLayoutEffect(() => {
    if (command.stale && !changed && !basisStale) command.clearRejection({ includeStale: true });
  }, [command.stale, changed, basisStale]);
  React.useLayoutEffect(() => {
    onDraft({ draft, baseline, initialDraft: baseDraft, suggestions, selectedResources, dirty });
  }, [draft, baseline, baseDraft, suggestions, selectedResources, dirty, onDraft]);
  const form = React.useRef(null),
    first = React.useRef(null),
    localFeedbackRef = React.useRef(null),
    commandFeedbackRef = React.useRef(null);
  const title = action === 'create' ? '本次报工' : action === 'supplement' ? '补齐本次报工' : '更正报工';
  const activeChoiceFields = React.useMemo(
    () =>
      task.source === 'external'
        ? []
        : [
            { key: 'actual_machine_ref', label: '实际设备' },
            { key: 'actual_operator_ref', label: '实际人员' },
          ].filter((field) => !C.fieldReadonly(task, record, action, field.key)),
    [task, record, action],
  );
  const choiceReason = ResourceContract.choiceVerificationReason(choiceStates, activeChoiceFields);
  const disabled = command.busy || command.phase === 'done' || changed || refreshing,
    editLocked = disabled;
  const reason = sameRecordUpdated
    ? '原报工记录已更新，暂存内容未写入；请核对上方最新记录后点「采用最新记录继续编辑」或取消重选。'
    : sameCreateUpdated
      ? '当前任务报工资料已更新，暂存内容未写入；请核对上方最新记录后点「采用最新任务资料继续编辑」或取消重选。'
      : sameCreateTask && createBlocked
        ? createBlocked + ' 请取消后查看最新记录。'
        : changed
          ? '原记录或任务已变化，暂存内容未写入；请取消后重新核对。'
          : basisStale
            ? '本页数据已过期，请点「刷新数据」后再保存。'
            : C.blocked(context, action) || choiceReason;
  React.useEffect(() => {
    form.current.scrollIntoView({ block: 'start', inline: 'nearest' });
    const target = first.current.disabled
      ? form.current.querySelector('input:not(:disabled),select:not(:disabled),textarea:not(:disabled)')
      : first.current;
    if (target) target.focus({ preventScroll: true });
  }, []);
  // 授权选择归弹窗，返回修改后由设备和人员共同指向一条说明。
  const [choiceDismissed, setChoiceDismissed] = React.useState(null);
  const choiceId = React.useId();
  const returnedChoice = command.error && command.error === choiceDismissed;
  const askCoverChoice = command.error?.code === C.coverChoiceCode && !returnedChoice;
  const formCommandError = askCoverChoice ? null : command.error;
  ResourceControls.useFormErrorReveal({
    error,
    scopeRef: form,
    feedbackRef: localFeedbackRef,
  });
  ResourceControls.useFormErrorReveal({
    error: formCommandError,
    scopeRef: form,
    feedbackRef: commandFeedbackRef,
  });
  const submittedNext = React.useRef(false);
  function change(key, value, selectedMeta) {
    setDraft((current) => ({ ...current, [key]: value }));
    setError(null);
    command.clearRejection();
    setSuggestions((current) => {
      const next = { ...current };
      delete next[key];
      return next;
    });
    if (key === 'actual_machine_ref' || key === 'actual_operator_ref') {
      setSelectedResources((current) => {
        const next = { ...current };
        if (value && selectedMeta) next[key] = selectedMeta;
        else delete next[key];
        return next;
      });
    }
  }
  function acceptLatestRecord() {
    if (action === 'create') {
      const fresh = C.draft(null);
      const locked = [];
      const next = { ...draft };
      C.fields.forEach((key) => {
        if (C.fieldReadonly(task, null, action, key) && !C.sameField(key, draft[key], fresh[key])) {
          next[key] = fresh[key];
          locked.push(C.fieldNames[key]);
        }
      });
      const previousChanged =
        baseline.previous_report_ref !== currentBaseline.previous_report_ref ||
        baseline.previous_revision_ref !== currentBaseline.previous_revision_ref;
      const latestByKey = selectedResourcesFromReport(previousReport);
      setDraft(next);
      setSelectedResources((current) => syncSelectedResources(current, next, latestByKey));
      setBaseline(currentBaseline);
      command.clearRejection({ includeStale: true });
      const parts = [];
      const lockNotice = reconcileNotice({ locked });
      if (lockNotice) parts.push(lockNotice);
      if (previousChanged) parts.push('前序有效报工已更新，请重新核对本次实际开工与起止时间后再保存。');
      setError(parts.length ? failure(parts.join(' ')) : null);
      return;
    }
    const merged = M.reconcile(draft, baseDraft, C.draft(record), task, record, action);
    const latestByKey = selectedResourcesFromReport(record);
    setDraft(merged.draft);
    setBaseDraft(merged.baseDraft);
    setSelectedResources((current) => syncSelectedResources(current, merged.draft, latestByKey));
    setBaseline(currentBaseline);
    command.clearRejection({ includeStale: true });
    const notice = reconcileNotice(merged);
    setError(notice ? failure(notice) : null);
  }
  async function save(value, next = false, choice = null) {
    if (disabled || reason) return;
    try {
      const input = C.input(value, { task, record, action, choice });
      if (!form.current.reportValidity()) return;
      setError(null);
      submittedNext.current = next;
      submittedSubjectRef.current = currentSubject;
      const submitInput =
        action === 'create'
          ? {
              ...input,
              report_ref: newReportRef(),
              expected_summary: {
                task_ref: task.task_ref,
                execution_state: task.execution.execution_state,
                active_report_count: task.execution.reports.length,
                known_completed_quantity: task.execution.known_completed_quantity,
                unknown_quantity_count: task.execution.unknown_record_count,
                open_pause_ref: task.execution.open_pause ? task.execution.open_pause.pause_ref : null,
              },
            }
          : input;
      await command.submit('execution', action, record ? record.report_ref : task.task_ref, submitInput, null, {
        continueAfter: next,
        taskRef: task.task_ref,
        operationRef: task.operation_ref,
      });
    } catch (failure) {
      setError(failure);
    }
  }
  function copy() {
    const value = M.copyPrevious(draft, previousReport);
    const latestByKey = selectedResourcesFromReport(previousReport);
    setDraft(value);
    setSelectedResources((current) => syncSelectedResources(current, value, latestByKey));
    setError(null);
    command.clearRejection();
    setSuggestions(
      Object.fromEntries(
        ['actual_start', 'actual_end']
          .filter((key) => value[key])
          .map((key) => [key, '复制自同任务上一条报工，请重新核对']),
      ),
    );
  }
  const fresh = action === 'create';
  const hasPrevious = React.useMemo(() => fresh && Boolean(previousReport), [fresh, previousReport]);
  const mapped = C.fields.concat(['reason', 'declared_operator']);
  return (
    <form
      ref={form}
      className="field-editor"
      aria-label={title}
      noValidate
      onSubmit={(event) => {
        event.preventDefault();
        save(draft);
      }}
    >
      <div className="field-editor-heading wb-action-row">
        <h3>
          {title}
          {record ? ' · ' + record.report_no : ''}
        </h3>
        {fresh && (
          <Button
            disabled={editLocked}
            reason={!hasPrevious ? '同任务同工序暂无可复制的有效报工。' : ''}
            onClick={copy}
          >
            复制上一条
          </Button>
        )}
      </div>
      <FieldEditorFields
        {...{
          task,
          record,
          action,
          draft,
          selectedResources,
          refreshedResources,
          suggestions,
          disabled: editLocked,
          refreshVersion,
          onChoiceVerificationChange: handleChoiceVerification,
          first,
          change,
        }}
        error={error || formCommandError}
        sharedErrorId={returnedChoice ? choiceId : undefined}
      />
      <ErrorBox ref={localFeedbackRef} error={error} excludePaths={mapped} />
      {!askCoverChoice && <Feedback ref={commandFeedbackRef} command={command} excludePaths={mapped} />}
      <div className="field-footer wb-action-row">
        <Button onClick={onClose} disabled={command.busy}>
          取消
        </Button>
        {basisStale && (
          <Button icon="refresh-cw" disabled={command.busy} onClick={onRefresh}>
            刷新数据
          </Button>
        )}
        {canAcceptLatest && (
          <Button icon="check" disabled={command.busy} onClick={acceptLatestRecord}>
            {sameRecordUpdated ? '采用最新记录继续编辑' : '采用最新任务资料继续编辑'}
          </Button>
        )}
        {fresh && (
          <Button
            icon="arrow-right"
            busy={command.busy && submittedNext.current}
            disabled={editLocked}
            reason={reason}
            reasonDisplay="tooltip"
            onClick={() => save(draft, true)}
          >
            保存并继续
          </Button>
        )}
        <Button
          type="submit"
          icon="save"
          className="btn primary"
          disabled={disabled}
          busy={command.busy && !submittedNext.current}
          reason={reason}
        >
          {action === 'correct' ? '保存更正' : '保存报工'}
        </Button>
      </div>
      {askCoverChoice && (
        <Modal
          title="这个人还没有这台设备的授权"
          icon="users"
          onClose={() => setChoiceDismissed(command.error)}
          footer={
            <>
              <Button onClick={() => setChoiceDismissed(command.error)}>返回修改</Button>
              <Button
                disabled={disabled || Boolean(reason)}
                onClick={() => save(draft, submittedNext.current, 'temporary_cover')}
              >
                {C.coverChoices.temporary_cover}
              </Button>
              <Button
                icon="check"
                className="btn primary"
                disabled={disabled}
                reason={reason}
                onClick={() => save(draft, submittedNext.current, 'grant_machine_permission')}
              >
                {C.coverChoices.grant_machine_permission}
              </Button>
            </>
          }
        >
          <div className="modal-b">
            <p>{command.error.message}</p>
            <ul>
              <li>{C.coverChoices.temporary_cover}：这条报工记为临时顶班，不改人员授权。</li>
              <li>{C.coverChoices.grant_machine_permission}：给这个人加上这台设备的普通授权，和这条报工一起保存。</li>
            </ul>
          </div>
        </Modal>
      )}
    </form>
  );
}
export { FieldEditor };
export default FieldEditor;
