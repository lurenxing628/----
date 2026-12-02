import React from './shared/runtime/react.js';
import { Button, Modal, ErrorBox, Field } from './ResourceControls.jsx';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import RunAdoptionAPI from './RunAdoptionAPI.js';

function Scope({ value, label, name }) {
  return <><dl className="ta-scope"><div><dt>{label}</dt><dd>{value.baseline.version === null ? '尚无正式计划' : '第 ' + value.baseline.version + ' 版'}</dd></div>
    <div><dt>采用完整范围</dt><dd>{value.scenario_task_count && value.scenario_task_count !== value.task_count
      ? `完整试调方案共 ${value.scenario_task_count} 道工序，写入新正式计划 ${value.task_count} 道工序`
      : `完整试调方案，共 ${value.task_count} 道工序`}</dd></div>
    <div><dt>试调方案</dt><dd>{name || '未命名试调方案'}</dd></div></dl>
    <p className="ta-note">将完整试调方案采用为新一版正式计划，保留历史版本。恢复旧安排需重新排产并采用。</p></>;
}
function Fields({ session: s }) {
  const memoryHint = WorkbenchHandlerMemory.useHint(s.draft.declared_operator);
  const editLocked = s.busy || !!s.unconfirmed;
  return <div className="ta-fields"><Field label="采用原因" path="reason" error={s.error}>
    <textarea rows={3} value={s.draft.reason} disabled={editLocked}
      onChange={e => s.change({ ...s.draft, reason: e.target.value })} /></Field>
    <Field label={WorkbenchTerms.handler} path="declared_operator" error={s.error} hint={memoryHint}><input value={s.draft.declared_operator}
      disabled={editLocked} onChange={e => s.change({ ...s.draft, declared_operator: e.target.value })} /></Field>
    <label className="ta-consent"><input type="checkbox" checked={s.consent}
      disabled={editLocked || s.disabled || !s.preview || !s.preview.validation.can_adopt} onChange={e => s.setConsent(e.target.checked)} />
      <span>确认将完整试调方案正式采用。</span></label></div>;
}
function Records({ value, result }) {
  return <details className="ta-records wb-ref"><summary>编号与保存记录</summary><div>试调方案编号：{value.scenario_ref}</div>
    {value.draft_ref && <div>试调草稿编号：{value.draft_ref}</div>}{value.baseline.plan_ref && <div>建草稿时的正式计划编号：{value.baseline.plan_ref}</div>}
    {result && <><div>结果编号：{result.receipt_ref}</div><div>新正式计划编号：{result.data.official_plan.plan_ref}</div></>}</details>;
}
const taskLabel = t => `${t.batch_id} · ${t.sequence} ${t.process_label}${t.piece_id ? '（分件 ' + t.piece_id + '）' : ''}`;
function IssueRows({ rows, tasksByRef }) {
  return <div className="ta-notice" role="status">{rows.map((v, i) => {
    const task = v.task_ref && tasksByRef.get(v.task_ref);
    const subject = task ? taskLabel(task) : v.batch_id ? '批次 ' + v.batch_id : null;
    const related = v.related_task_ref && tasksByRef.get(v.related_task_ref);
    return <div key={i}>{subject && <><strong>{subject}</strong>：</>}{v.message}{related && <>（关联：{taskLabel(related)}）</>}</div>;
  })}</div>;
}
function Dialog({ session: s, onNavigate, name, tasks }) {
  const tasksByRef = React.useMemo(() => new Map(tasks.map(t => [t.task_ref, t])), [tasks]);
  const valid = s.preview && s.preview.validation.can_adopt;
  const activePreview = s.result ? s.committedPreview : (valid ? s.preview : null);
  const value = activePreview || s.original;
  const canConfirm = valid && s.consent && s.draft.reason.trim() && s.draft.declared_operator.trim() && !s.disabled;
  return <Modal title={s.result ? '试调方案采用结果' : '确认正式采用试调方案'} icon="check" locked={s.busy} guardOwner={s.guardOwner} onClose={s.close}
    footer={<><Button disabled={s.busy} onClick={() => s.close()}>{s.result ? '完成' : '取消'}</Button>
      {s.result ? <Button icon="arrow-right" className="btn primary" onClick={() => onNavigate('analysis', { plan_ref: s.result.data.official_plan.plan_ref })}>进入正式计划</Button>
        : <><Button icon="refresh-cw" busy={s.busy} disabled={s.disabled} onClick={s.inspect}>重新预检</Button>
          <Button icon="check" className="btn primary" busy={s.busy} disabled={s.unconfirmed ? s.busy : !canConfirm} onClick={s.unconfirmed ? s.replay : s.submit}>确认正式采用</Button></>}</>}>
    <div className="modal-body ta-body">
      {/* 采用原因与经办人就地认领后端 422 的字段错误，总错误框不再重复这两项。 */}
      <ErrorBox error={s.error} excludePaths={RunAdoptionAPI.INPUT_FIELDS} />
      {s.unconfirmed && !s.busy && <Button icon="refresh-cw" className="btn primary" onClick={s.replay}>重试核对上次结果</Button>}
      {!s.result && s.disabled && <div className="ta-notice" role="status">试调方案正在读取，暂时不能开始采用。</div>}
      {s.result && <div className="ta-result" role="status">已确认：这次生成正式计划第 {s.result.data.official_plan.version} 版，共 {s.result.data.row_count} 道工序。
        <p>当前正式计划可在计划列表查看。</p></div>}
      {!s.result && <p className="ta-note" role="status" aria-label="当前采用预检">{s.preview
        ? valid ? '本次采用预检已通过，请核对采用原因和经办人后确认。' : '本次采用预检未通过，请按提示处理后重新预检。'
        : s.busy ? '正在核对当前采用条件。' : '当前采用条件尚未完成预检。'}</p>}
      <Scope value={value} name={name} label={activePreview ? '这次预检核对的正式计划' : '试调方案保存时的正式计划'} />
      {s.preview && !valid && <IssueRows rows={s.preview.validation.issues} tasksByRef={tasksByRef} />}
      {!s.preview && s.error && s.error.conflicts && s.error.conflicts.length > 0 && <IssueRows rows={s.error.conflicts} tasksByRef={tasksByRef} />}
      {!s.result ? <Fields session={s} /> : <dl className="ta-scope"><div><dt>采用原因</dt><dd>{s.committedInput.reason}</dd></div><div><dt>经办人</dt><dd>{s.committedInput.declared_operator}</dd></div></dl>}
      <Records value={value} result={s.result} />
    </div></Modal>;
}
const TrialAdoptionControls = { Button, Dialog };
export { TrialAdoptionControls, Button, Dialog };
export default TrialAdoptionControls;
