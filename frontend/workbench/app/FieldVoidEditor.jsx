import React from './shared/runtime/react.js';
import C from './FieldContract.js';
import FieldAPI from './FieldAPI.js';
import FieldControls, { Button, ErrorBox, Feedback, Issues } from './FieldControls.jsx';
import ResourceControls from './ResourceControls.jsx';
import { stale } from './resource-contract.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { currentReportValue } from './WorkbenchFormat.js';

// 「刷新最新报工」在这条报工的当前事实已变时出现：共同过期（被更正 context_stale、报工或工序已删 entity_not_found 等），
// 或已结案、已无当前安排（plan_not_writable）。旧预检撤不撤由预检会话统一回答，与这个入口无关。
const outdated = problem => stale(problem) || (problem !== null && problem.code === 'plan_not_writable');
const voidToken = value => value.write_context.write_token;

function FieldVoidEditor({ record, command, retained, guardOwner, onDraft, onRefresh, onClose, onDone }) {
  const [draft, setDraft] = React.useState(() => retained ? retained.draft : { reason: '', declared_operator: '' });
  const [baseline, setBaseline] = React.useState(() => retained ? retained.baseline : { report_ref: record.report_ref, revision_ref: record.revision_ref });
  const form = React.useRef(null), inputRef = React.useRef(null);
  // 撤销影响预检绑定这条报工的当前修订：修订在读取途中变了，晚到的结果不发布；改原因、经办人即撤下旧预检。
  // 能否确认只由预检会话回答：确认被拒按票撤下；重检被服务端明确否决或判过期撤下并保留错误，结果未知的失败保留旧预检。
  const previewSession = usePublishedPreview({ intent: command, guardOwner, getSubject: () => record.revision_ref, tokenOf: voidToken });
  const preview = previewSession.value, error = previewSession.error, reading = previewSession.loading, clearPreview = previewSession.clear;
  const changed = baseline.report_ref !== record.report_ref || baseline.revision_ref !== record.revision_ref;
  const busyLocked = command.busy || command.phase === 'done' || reading, editLocked = busyLocked || command.unconfirmed;
  const confirmable = !busyLocked && !changed && preview !== null && preview.can_confirm;
  React.useLayoutEffect(() => { onDraft({ draft, baseline, dirty: !!(draft.reason || draft.declared_operator || preview || command.busy || command.unconfirmed) }); }, [draft, baseline, preview, command.busy, command.unconfirmed, onDraft]);
  React.useEffect(() => { form.current.scrollIntoView({ block: 'start', inline: 'nearest' }); inputRef.current.focus({ preventScroll: true }); }, []);
  // 原报工换了修订：旧预检对应的是旧修订，撤下。
  React.useEffect(() => {
    if (changed) clearPreview();
  }, [changed, clearPreview]);
  React.useEffect(() => {
    if (command.phase !== 'done') return undefined;
    const timer = setTimeout(() => onDone(), 0);
    return () => clearTimeout(timer);
  }, [command.phase, command.result, onDone]);
  const input = (revisionRef = baseline.revision_ref) => ({ original_revision_ref: revisionRef, reason: draft.reason.trim(), declared_operator: draft.declared_operator.trim() });
  function change(key, value) {
    setDraft(current => ({ ...current, [key]: value })); clearPreview();
    command.clearRejection();
  }
  async function inspect() {
    if (busyLocked) return;
    if (!form.current.reportValidity()) return;
    const targetRevision = record.revision_ref;
    // 普通重新查看不先撤旧预检：新结果发布前旧预检照常显示，结果未知的读取失败也不丢；新预检与它对应的修订一起发布。
    await previewSession.run(async signal => (await FieldAPI.previewVoid(record.report_ref, input(targetRevision), signal)).data, {
      onCommit: () => setBaseline({ report_ref: record.report_ref, revision_ref: targetRevision })
    });
  }
  // 确认只认当前已发布且可确认的预检（结果未知时 submit 按冻结原键重放）；预检撤下后，重放入口在 Feedback，不依赖预检。
  async function save() {
    if (!confirmable || !form.current.reportValidity()) return;
    await command.submit('execution', 'report_void', record.report_ref, preview.write_context, input());
  }
  const shownError = error || command.error, mapped = ['reason', 'declared_operator'];
  return <form ref={form} className="field-editor" aria-label="撤销这次报工" onSubmit={event => { event.preventDefault(); inspect(); }}>
    <div className="field-editor-heading"><h3>撤销这次报工 · {record.report_no}</h3></div>
    <p>本次数量 {currentReportValue(record.completed_quantity, value => value + ' 件')} · 有效工时 {currentReportValue(record.effective_processing_hours, value => C.hours(value) + ' 小时')}。撤销后不再计入进度和工时，原记录及更正历史保留。</p>
    <div className="field-extra"><ResourceControls.Field label="撤销原因" path="reason" error={shownError} required>
      <textarea ref={inputRef} aria-label="撤销原因" required value={draft.reason} disabled={editLocked} onChange={event => change('reason', event.target.value)} />
    </ResourceControls.Field><ResourceControls.Field label="经办人" path="declared_operator" error={shownError}>
      <input aria-label="经办人" value={draft.declared_operator} disabled={editLocked} onChange={event => change('declared_operator', event.target.value)} />
    </ResourceControls.Field></div>
    {preview && <section aria-label="撤销影响" className="field-note"><h4>撤销后</h4>
      <p>累计完成 {C.quantity(preview.before.known_completed_quantity)} → {C.quantity(preview.after.known_completed_quantity)} 件；剩余 {C.quantity(preview.after.remaining_quantity)} 件；状态 {C.states[preview.after.execution_state]}。</p>
      {preview.downstream_impacts.length > 0 && <><p role="alert">以下关联记录需要先处理，本次不能撤销：</p><FieldControls.Conflicts rows={preview.downstream_impacts} /></>}
      <Issues issues={preview.warnings} />
      {preview.state === 'voided' && <p>这条报工已经撤销，不会重复扣减。</p>}
    </section>}
    {changed && <p role="alert">原报工已有更新，请核对最新记录后重新查看撤销影响。</p>}
    <ErrorBox error={error} excludePaths={mapped} /><Feedback command={command} onDone={onDone} excludePaths={error ? [] : mapped} />
    <div className="field-footer"><Button onClick={onClose} disabled={command.busy || reading}>取消</Button>
      {(outdated(command.error) || outdated(error)) && <Button icon="refresh-cw" disabled={editLocked} onClick={() => { clearPreview(); onRefresh(); }}>刷新最新报工</Button>}
      <Button type="submit" icon="search" busy={reading} disabled={busyLocked}>{changed ? '按最新报工重新查看撤销影响' : '查看撤销影响'}</Button>
      {preview && <Button icon="rotate-ccw" className="btn danger" disabled={!confirmable} onClick={save}>确认撤销这次报工</Button>}
    </div>
  </form>;
}
export { FieldVoidEditor };
export default FieldVoidEditor;
