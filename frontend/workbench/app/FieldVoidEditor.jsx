import FieldAPI from './FieldAPI.js';
import C from './FieldContract.js';
import FieldControls, { Button, CommandAction, ErrorBox, Feedback, Issues } from './FieldControls.jsx';
import ResourceControls, { useFormErrorReveal } from './ResourceControls.jsx';
import { stale } from './resource-contract.js';
import { failure } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import WorkbenchFormat, { currentReportValue } from './WorkbenchFormat.js';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';

// 「刷新最新报工」在这条报工的当前事实已变时出现：共同过期（被更正 context_stale、报工或工序已删 entity_not_found 等），
// 或已结案、已无当前安排（plan_not_writable）。旧预检撤不撤由预检会话统一回答，与这个入口无关。
const outdated = (problem) => stale(problem) || (problem !== null && problem.code === 'plan_not_writable');
const voidToken = (value) => value.write_context.write_token;

// refreshing：宿主列表或这道工序的详情正在重读（详情照常显示上一次读回），这期间填写、查看撤销影响与确认都锁住，读回后再按最新记录继续。
// 确收后由 FieldWorkspace 收起撤销窗并重读，这里不另行收口。
function FieldVoidEditor({ record, command, retained, guardOwner, refreshing, onDraft, onRefresh, onClose }) {
  // 经办人按“开窗初值 + 确收后写”：开窗读一次本机记忆预填，草稿与脏判断基线共用这一个初值，只有改过原因或经办人
  // 才算有未保存内容；服务端确收后才写回。
  const memory = WorkbenchHandlerMemory.useFormMemory();
  const [initial] = React.useState(() => {
    if (retained) return { draft: retained.draft, initialDraft: retained.initialDraft };
    const value = { reason: '', declared_operator: memory.open() };
    return { draft: value, initialDraft: value };
  });
  const [draft, setDraft] = React.useState(initial.draft),
    [localError, setLocalError] = React.useState(null),
    initialDraft = initial.initialDraft;
  const hasRecord = Boolean(record);
  const [baseline, setBaseline] = React.useState(() =>
    retained
      ? retained.baseline
      : hasRecord
        ? { report_ref: record.report_ref, revision_ref: record.revision_ref }
        : null,
  );
  const form = React.useRef(null),
    inputRef = React.useRef(null),
    focused = React.useRef(false),
    previewFeedbackRef = React.useRef(null),
    commandFeedbackRef = React.useRef(null);
  const lastSubject = React.useRef(null);
  if (
    hasRecord &&
    (!lastSubject.current ||
      lastSubject.current.report_ref !== record.report_ref ||
      lastSubject.current.revision_ref !== record.revision_ref)
  ) {
    lastSubject.current = { report_ref: record.report_ref, revision_ref: record.revision_ref };
  }
  const subject = lastSubject.current;
  // 撤销影响预检绑定最后一次真实详情的 (report_ref, revision_ref)：详情回读在途（record === null）沿用该主体，
  // 修订变了时晚到结果不发布，已发布旧票按回包 target_report 精确撤下（不中止新修订在途请求）；改原因、经办人仍用 clearPreview 撤下。
  // 能否确认只由预检会话回答：确认被拒按票撤下；重检被服务端明确否决或判过期撤下并保留错误，结果未知的失败保留旧预检。
  const previewSession = usePublishedPreview({
    intent: command,
    guardOwner,
    getSubject: () => subject,
    tokenOf: voidToken,
  });
  const published = previewSession.value;
  const oldValue =
    published &&
    (published.target_report.report_ref !== subject.report_ref ||
      published.target_report.original_revision_ref !== subject.revision_ref)
      ? published
      : null;
  const preview = oldValue ? null : published,
    error = previewSession.error,
    reading = previewSession.loading,
    clearPreview = previewSession.clear,
    withdraw = previewSession.withdraw;
  const changed = Boolean(
    hasRecord &&
      baseline &&
      (baseline.report_ref !== record.report_ref || baseline.revision_ref !== record.revision_ref),
  );
  const busyLocked = command.busy || command.phase === 'done' || reading || refreshing,
    editLocked = busyLocked || command.unconfirmed;
  const confirmable = !editLocked && hasRecord && !changed && preview !== null && preview.can_confirm;
  const edited = draft.reason !== initialDraft.reason || draft.declared_operator !== initialDraft.declared_operator;
  React.useEffect(() => {
    if (baseline === null && hasRecord)
      setBaseline({ report_ref: record.report_ref, revision_ref: record.revision_ref });
  }, [baseline, hasRecord, record]);
  React.useLayoutEffect(() => {
    // 草稿只算改过的原因、经办人与在途、未决的提交；查看撤销影响要先填原因，预检本身不另算草稿。
    if (baseline) onDraft({ draft, initialDraft, baseline, dirty: edited || command.busy || command.unconfirmed });
  }, [draft, initialDraft, baseline, edited, command.busy, command.unconfirmed, onDraft]);
  React.useEffect(() => {
    if (!hasRecord || focused.current || !form.current || !inputRef.current) return;
    focused.current = true;
    form.current.scrollIntoView({ block: 'start', inline: 'nearest' });
    inputRef.current.focus({ preventScroll: true });
  }, [hasRecord]);
  // 已发布的旧修订预检精确撤票，不中止新修订在途请求。
  React.useLayoutEffect(() => {
    if (oldValue) withdraw((value) => value === oldValue);
  }, [oldValue, withdraw]);
  const input = (revisionRef = baseline ? baseline.revision_ref : record.revision_ref) => ({
    original_revision_ref: revisionRef,
    reason: draft.reason.trim(),
    declared_operator: draft.declared_operator.trim(),
  });
  function change(key, value) {
    setDraft((current) => ({ ...current, [key]: value }));
    setLocalError(null);
    clearPreview();
    command.clearRejection();
  }
  function validateDraft() {
    const fields = [];
    if (!draft.reason.trim()) fields.push({ path: 'reason', message: '请填写撤销原因。' });
    if (!draft.declared_operator.trim()) fields.push({ path: 'declared_operator', message: '请填写经办人。' });
    if (fields.length) {
      setLocalError(failure(fields[0].message, { fields }));
      return false;
    }
    setLocalError(null);
    return true;
  }
  async function inspect() {
    if (editLocked || !validateDraft()) return;
    const targetReport = record.report_ref,
      targetRevision = record.revision_ref;
    // 普通重新查看不先撤旧预检：新结果发布前旧预检照常显示，结果未知的读取失败也不丢；新预检与它对应的修订一起发布。
    await previewSession.run(
      async (signal) => (await FieldAPI.previewVoid(targetReport, input(targetRevision), signal)).data,
      {
        onCommit: () => setBaseline({ report_ref: targetReport, revision_ref: targetRevision }),
      },
    );
  }
  // 确认只认当前已发布且可确认的预检；结果未知时由操作区 CommandAction 脱离预检按冻结原键重放。
  async function save() {
    if (!confirmable || !validateDraft()) return;
    previewSession.clearError();
    await command.submit('execution', 'report_void', record.report_ref, preview.write_context, input());
  }
  const shownError = localError || error || command.error,
    mapped = ['reason', 'declared_operator'];
  useFormErrorReveal({
    error: localError || error,
    scopeRef: form,
    feedbackRef: previewFeedbackRef,
    active: hasRecord,
  });
  useFormErrorReveal({
    error: command.error,
    scopeRef: form,
    feedbackRef: commandFeedbackRef,
    active: hasRecord,
  });
  if (!hasRecord) return null;
  const progressImpacts = [];
  if (preview) {
    if (preview.before.has_effective_pause && !preview.after.has_effective_pause) {
      progressImpacts.push('撤销后将取消这道工序的全部有效暂停记录。');
    } else if (!preview.before.open_pause && preview.after.open_pause) {
      progressImpacts.push(
        '撤销后将恢复暂停状态（' +
          C.date(preview.after.open_pause.paused_at) +
          ' · ' +
          preview.after.open_pause.reason +
          '）。',
      );
    } else if (preview.before.open_pause && !preview.after.open_pause) {
      progressImpacts.push('撤销后工序将按完工关闭暂停，保留暂停历史。');
    }
    if (preview.before.finish_estimate !== null && preview.after.finish_estimate === null) {
      progressImpacts.push('撤销后将清除当前预计完工时间（原预计 ' + C.date(preview.before.finish_estimate) + '）。');
    }
  }
  return (
    <form
      ref={form}
      className="field-editor"
      aria-label="撤销这次报工"
      noValidate
      onSubmit={(event) => {
        event.preventDefault();
        inspect();
      }}
    >
      <div className="field-editor-heading">
        <h3>撤销这次报工 · {record.report_no}</h3>
      </div>
      <p>
        本次数量 {currentReportValue(record.completed_quantity, (value) => value + ' 件')} · 有效工时{' '}
        {record.processing_hours_applicable === false
          ? '不适用'
          : currentReportValue(
              record.effective_processing_hours,
              (value) => WorkbenchFormat.number(value, { exact: true }) + ' 小时',
            )}
        。撤销后不再计入{record.processing_hours_applicable === false ? '进度' : '进度和工时'}，原记录及更正历史保留。
      </p>
      <div className="field-extra">
        <ResourceControls.Field label="撤销原因" path="reason" error={shownError} required>
          <textarea
            ref={inputRef}
            aria-label="撤销原因"
            required
            value={draft.reason}
            disabled={editLocked}
            onChange={(event) => change('reason', event.target.value)}
          />
        </ResourceControls.Field>
        <ResourceControls.Field label="经办人" path="declared_operator" error={shownError} required>
          <input
            aria-label="经办人"
            required
            value={draft.declared_operator}
            disabled={editLocked}
            onChange={(event) => change('declared_operator', event.target.value)}
          />
        </ResourceControls.Field>
      </div>
      {preview && (
        <section aria-label="撤销影响" className="field-note">
          <h4>撤销后</h4>
          <p>
            累计完成 {C.quantity(preview.before.known_completed_quantity)} →{' '}
            {C.quantity(preview.after.known_completed_quantity)} 件；剩余 {C.quantity(preview.after.remaining_quantity)}{' '}
            件；状态 {C.states[preview.after.execution_state]}。
          </p>
          {progressImpacts.map((line, index) => (
            <p key={index} data-field-void-progress-impact>
              {line}
            </p>
          ))}
          {preview.downstream_impacts.length > 0 && (
            <>
              <p role="alert">以下关联记录需要先处理，本次不能撤销：</p>
              <FieldControls.Conflicts rows={preview.downstream_impacts} />
            </>
          )}
          <Issues issues={preview.warnings} />
          {preview.state === 'voided' && <p>这条报工已经撤销，不会重复扣减。</p>}
        </section>
      )}
      {changed && <p role="alert">原报工已有更新，请核对最新记录后重新查看撤销影响。</p>}
      <ErrorBox ref={previewFeedbackRef} error={localError || error} excludePaths={mapped} />
      <Feedback ref={commandFeedbackRef} command={command} excludePaths={localError || error ? [] : mapped} />
      <div className="field-footer">
        <Button onClick={onClose} disabled={command.busy || reading}>
          取消
        </Button>
        {(outdated(command.error) || outdated(error)) && (
          <Button
            icon="refresh-cw"
            disabled={editLocked}
            onClick={() => {
              clearPreview();
              onRefresh();
            }}
          >
            刷新最新报工
          </Button>
        )}
        <Button type="submit" icon="list-checks" busy={reading} disabled={editLocked}>
          {changed ? '按最新报工重新查看撤销影响' : '查看撤销影响'}
        </Button>
        <CommandAction
          pending={command.unconfirmed}
          busy={command.busy}
          locked={command.phase === 'done' || reading || refreshing || Boolean(command.refreshing)}
          onReplay={command.replay}
        >
          {preview && (
            <Button icon="rotate-ccw" className="btn danger" busy={command.busy} disabled={!confirmable} onClick={save}>
              确认撤销这次报工
            </Button>
          )}
        </CommandAction>
      </div>
    </form>
  );
}
export { FieldVoidEditor };
export default FieldVoidEditor;
