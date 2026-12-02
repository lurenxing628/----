import React from './shared/runtime/react.js';
import { Button, Modal, ErrorBox, Field } from './ResourceControls.jsx';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import RunAdoptionAPI from './RunAdoptionAPI.js';

function Scope({ value, candidateDisplay }) {
  return <><dl className="ra-scope"><div><dt>当前正式计划（本次预检）</dt><dd>{value.baseline.version === null ? '尚无正式计划' : 'v' + value.baseline.version}</dd></div>
    <div><dt>目标候选方案</dt><dd>{candidateDisplay ? candidateDisplay.label : '候选名称未记录'}</dd></div>{candidateDisplay && candidateDisplay.batch_count !== undefined && candidateDisplay.operation_count !== undefined && <div><dt>本次排产批次与工序</dt><dd>{candidateDisplay.batch_count} 批 / {candidateDisplay.operation_count} 道工序</dd></div>}<div><dt>采用工序</dt><dd>{value.task_count} 道</dd></div>
    <div><dt>采用范围</dt><dd>本次可排工序及全部当前正式安排</dd></div></dl>
    <p className="ra-note">将核对通过的安排采用为新一版正式计划，保留历史版本。分阶段放行时，缺料工序仍待排，不会标为完成。恢复旧安排需重新排产并采用。</p></>;
}
function Records({ value, result }) {
  return <details className="ra-records wb-ref"><summary>编号</summary>
    <div>候选方案编号：{value.candidate_ref}</div>{value.run_ref && <div>排产编号：{value.run_ref}</div>}
    {value.baseline && value.baseline.plan_ref && <div>原正式计划编号：{value.baseline.plan_ref}</div>}
    {result && <><div>结果编号：{result.receipt_ref}</div><div>新正式计划编号：{result.data.official_plan.plan_ref}</div></>}
  </details>;
}
function Fields({ draft, onChange, consent, onConsent, busy, canConsent, error }) {
  const memoryHint = WorkbenchHandlerMemory.useHint(draft.declared_operator);
  return <div className="ra-fields"><Field label="采用原因" path="reason" error={error}>
    <textarea rows={3} value={draft.reason} disabled={busy}
      onChange={e => onChange({ ...draft, reason: e.target.value })} /></Field>
    <Field label={WorkbenchTerms.handler} path="declared_operator" error={error} hint={memoryHint}><input value={draft.declared_operator}
      disabled={busy} onChange={e => onChange({ ...draft, declared_operator: e.target.value })} /></Field>
    <label className="ra-consent"><input type="checkbox" checked={consent} disabled={busy || !canConsent} onChange={e => onConsent(e.target.checked)} />
      <span>确认将完整候选方案正式采用。</span></label></div>;
}
function IssueRows({ rows }) {
  return <div className="ra-notice" role="status">{rows.map((item, index) => <div key={index}>{item.batch_id && <><strong>批次 {item.batch_id}</strong>：</>}{item.message}</div>)}</div>;
}
function Dialog({ value, result, preview, candidateDisplay, draft, consent, busy, unconfirmed, error, canStart, guardOwner, onChange, onConsent, onClose, onPreview, onConfirm, onReplay, onNavigate }) {
  const valid = preview && preview.validation.can_adopt === true;
  const canConfirm = canStart && valid && consent && draft.reason.trim() && draft.declared_operator.trim();
  const editLocked = busy || unconfirmed;
  return <Modal title={result ? '正式采用结果' : '确认正式采用'} icon="check" locked={busy} guardOwner={guardOwner} onClose={onClose}
    footer={<><Button disabled={busy} onClick={() => onClose()}>{result ? '完成' : '取消'}</Button>
      {result ? <Button icon="arrow-right" className="btn primary"
        onClick={() => onNavigate('analysis', { plan_ref: result.data.official_plan.plan_ref })}>进入正式计划</Button>
        : <><Button icon="refresh-cw" busy={busy} disabled={!canStart} onClick={onPreview}>重新预检</Button><Button icon="check" className="btn primary" busy={busy}
          disabled={unconfirmed ? busy : !canConfirm} onClick={unconfirmed ? onReplay : onConfirm}>确认正式采用</Button></>}</>}>
    <div className="modal-body ra-body">
      {/* 采用原因与经办人就地认领后端 422 的字段错误，总错误框不再重复这两项。 */}
      <ErrorBox error={error} excludePaths={RunAdoptionAPI.INPUT_FIELDS} />
      {unconfirmed && !busy && <Button icon="refresh-cw" className="btn primary" onClick={onReplay}>重试核对上次结果</Button>}
      {result && <div className="ra-result" role="status">已确认：本次生成第 {result.data.official_plan.version} 版正式计划，共 {result.data.row_count} 道工序。
        <p>当前正式计划可在计划列表查看。</p></div>}
      {value.baseline ? <Scope value={value} candidateDisplay={candidateDisplay} /> : candidateDisplay && <div className="ra-target"><strong>目标方案：{candidateDisplay.label}</strong>{candidateDisplay.batch_count !== undefined && candidateDisplay.operation_count !== undefined && <p>本次排产 {candidateDisplay.batch_count} 批 / {candidateDisplay.operation_count} 道工序</p>}</div>}
      {preview && !valid && <IssueRows rows={preview.validation.issues} />}
      {!preview && error && error.conflicts && error.conflicts.length > 0 && <IssueRows rows={error.conflicts} />}
      {!result && <Fields draft={draft} onChange={onChange} consent={consent} onConsent={onConsent} busy={editLocked} canConsent={Boolean(canStart && valid)} error={error} />}
      {result && <dl className="ra-scope"><div><dt>采用原因</dt><dd>{draft.reason}</dd></div><div><dt>{WorkbenchTerms.handler}</dt><dd>{draft.declared_operator}</dd></div></dl>}
      <Records value={value} result={result} />
    </div></Modal>;
}
const RunAdoptionControls = { Button, Dialog };
export { RunAdoptionControls, Button, Dialog };
export default RunAdoptionControls;
