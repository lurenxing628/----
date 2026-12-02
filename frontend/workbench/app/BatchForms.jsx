import React from './shared/runtime/react.js';
import B from './BatchContract.js';
import APSBatchAPI from './BatchAPI.js';
import { useQuery } from './shared/session/query.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { subjectGuardDirty } from './shared/session/subject-lifecycle.js';
import { Button, Modal, ErrorBox, Issues, focusFirstInvalid } from './ResourceControls.jsx';
import { BaseFields, display, rawDateEntry, rawDateEntries } from './BatchControls.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import { Feedback } from './ResourceForms.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { failure, reconcileDraft, reconcileNotice } from './shared/contract/kit.js';

// Maintenance and confirmation values keep the accepted numeric precision.
const ENTERED_HOURS = { exact: true }, ENTERED_DAYS = { exact: true };
// basis 是本弹窗依据的写入依据持有者：新增用列表读取的持有者（取 create_context），编辑用打开批次的详情持有者。
// 草稿建在开窗时的现值 base 上；刷新成功就把读到的资料发布给持有者，现值与 base 不是同一份时显示核对、等用户采用。
// 刷新失败交给宿主的 onReadFailure 判定（编辑时整批 404 由宿主退役批次）；subjectRetired 是宿主对打开批次的退役结论，新增时恒为 false。
function BaseEditor({ creating, basis, onReadFailure, subjectRetired, command, onClose, onCommitted }) {
  const [base, setBase] = React.useState(() => basis.current);
  const entity = creating ? null : base.data, context = creating ? base.data.create_context : entity.write_context;
  const baseDraft = React.useMemo(() => B.draft(entity), [entity]);
  const [value, setValue] = React.useState(baseDraft);
  const [error, setError] = React.useState(null);
  const form = React.useId(), guardId = React.useId(), action = entity ? 'update' : 'create', seen = React.useRef(null);
  const formElement = React.useRef(null);
  const paths = ['business_code', 'part_ref', ...B.fields.map(key => 'fields.' + key)];
  const admitted = React.useMemo(() => B.admitDraft(value, entity), [value, entity]);
  const currentError = error || command.error;
  const formDirty = React.useMemo(() => entity
    ? admitted.errors.length > 0 || Object.keys(admitted.body.fields).length > 0
    : value.business_code !== baseDraft.business_code || value.part_ref !== baseDraft.part_ref
      || B.fields.some(key => key === 'quantity' ? value.quantity.trim() !== '' : !B.sameField(key, value[key], baseDraft[key])),
    [entity, admitted, value, baseDraft]);
  const done = command.phase === 'done';
  const reread = useGuardedRun({ intent: command, guardOwner: guardId, getSubject: () => (entity ? entity.ref : null) });
  const guardOwner = WorkbenchGuards.useDirtyGuard({ owner: guardId, dirty: subjectGuardDirty(subjectRetired, formDirty, { done, busy: command.busy || reread.loading, unconfirmed: command.unconfirmed }),
    message: '批次资料尚未保存或存在待核对提交，离开会丢失本次填写。' });
  React.useEffect(() => { if (currentError) focusFirstInvalid(formElement.current); }, [currentError]);
  async function close(detail) {
    if (command.busy || command.refreshing || reread.loading) return;
    if (!(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) && !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  const choices = useQuery(signal => APSBatchAPI.choices(signal), [], { enabled: !entity });
  React.useEffect(() => {
    if (!done || seen.current === command.result.receipt_ref) return;
    seen.current = command.result.receipt_ref; onCommitted(command.result);
  }, [done, command.result]);
  const locked = command.busy || command.refreshing || done || reread.loading;
  const editLocked = locked || command.unconfirmed || subjectRetired || Boolean(entity && basis.loadFailed);
  const latest = !done && basis.current !== null && basis.current !== base ? basis.current : null;
  const review = latest && !reread.loading && !basis.loadFailed && !subjectRetired ? latest : null;
  const refreshFailed = basis.loadFailed || Boolean(!entity && choices.error);
  const submitReason = subjectRetired ? '该批次已不存在，请关闭后返回批次列表。'
    : review ? '请先核对最新资料。'
    : refreshFailed ? '最新资料尚未刷新成功，请再次刷新或取消关闭。'
    : !basis.usable(context.write_token) ? (entity ? '原批次资料已变化，请先刷新并采用最新资料后再保存。' : '批次列表已变化，请先刷新最新资料后再新增。') : '';
  const submitBlocked = command.unconfirmed
    ? locked
    : (locked || Boolean(submitReason) || (!entity && !choices.result));
  function reload() {
    if (locked || subjectRetired) return;
    // 新增依据要后台另读第 1 页（不改用户正在看的列表页）并重读图号候选，两者都成功才算刷新成功。
    let choicesProblem = null;
    const load = entity
      ? signal => { setError(null); return APSBatchAPI.detail(entity.ref, signal); }
      : async signal => {
        setError(null);
        const [listRes, choicesRes] = await Promise.allSettled([
          APSBatchAPI.list({ page: 1, size: 20, sort: 'business_code', direction: 'asc' }, signal),
          choices.reloadAndWait()
        ]);
        if (listRes.status === 'rejected') throw listRes.reason;
        if (choicesRes.status === 'rejected') { choicesProblem = choicesRes.reason; throw choicesProblem; }
        return listRes.value;
      };
    return reread.run(load, {
      onCommit: read => basis.publish(read),
      onError: problem => {
        onReadFailure(problem);
        // 图号候选读取失败由候选自己的错误框显示。
        if (problem !== choicesProblem) setError(problem);
      }
    });
  }
  function acceptReview() {
    let notice = '';
    if (entity) {
      const next = review.data, fresh = B.draft(next);
      const specs = B.fields.map(key => ({
        key, label: B.fieldNames[key], kind: B.fieldKinds[key], writable: B.fieldWritable(next, key)
      }));
      const merged = reconcileDraft(value, baseDraft, fresh, specs);
      notice = reconcileNotice(merged);
      setValue(merged.draft);
    } else if (value.part_ref && !choices.result.data.parts.some(row => row.ref === value.part_ref)) {
      setValue(current => ({ ...current, part_ref: '' }));
    }
    setBase(review); command.reset();
    setError(notice ? failure(notice) : null);
  }
  async function submit(event) {
    event.preventDefault();
    if (submitBlocked) return;
    if (command.unconfirmed) {
      setError(null); await command.replay(); return;
    }
    if (admitted.errors.length) { setError(failure('请核对标红的项。', { fields: admitted.errors })); return; }
    if (!Object.keys(admitted.body.fields).length) { setError(failure('没有需要保存的变更。')); return; }
    setError(null);
    try {
      await command.submit('batch', action, entity ? entity.ref : null, context, admitted.body);
    }
    catch (error) { setError(error); }
  }
  return <Modal title={entity ? '编辑批次基础信息' : '新增批次'} icon="box" guardOwner={guardOwner} locked={command.busy || command.refreshing || reread.loading} onClose={close} footer={<>
    <Button onClick={close} disabled={command.busy || command.refreshing || reread.loading}>{done || subjectRetired ? '关闭' : '取消'}</Button>
    {!done && <Button type="submit" form={form} icon="check" className="btn primary" disabled={submitBlocked}
      reasonDisplay="inline" reason={command.unconfirmed ? '' : submitReason}>{entity ? '保存基础信息' : '确认新增'}</Button>}</>}>
    <form id={form} ref={formElement} className="modal-b form" onSubmit={submit} noValidate>
      <BaseFields value={value} setValue={next => { setValue(next); setError(null); command.clearRejection(); }} entity={entity} disabled={editLocked} choices={choices.result && choices.result.data} error={currentError} />
      <ErrorBox error={error} excludePaths={paths} /><ErrorBox error={choices.error} /><Feedback command={command} excludePaths={error ? [] : paths} />
      {!done && <Button icon="refresh-cw" disabled={locked || subjectRetired} onClick={reload}>{WorkbenchTerms.refresh_latest}</Button>}
      {review && <div className="batch-band"><Issues issues={[{ message: '已读到最新资料，已填写的内容没有被覆盖。' }]} />
        {entity && <dl>{B.fields.map(key => {
          const raw = review.data.fields[key], rawEntry = rawDateEntry(key, raw);
          return <React.Fragment key={key}><dt>{B.fieldNames[key]}</dt><dd>{display(key, raw)}{rawEntry && <WorkbenchReference label="原值" entries={rawEntry} />}</dd></React.Fragment>;
        })}</dl>}
        <Button onClick={acceptReview} disabled={locked}>{WorkbenchTerms.accept_latest}</Button></div>}
    </form>
  </Modal>;
}
function SyncPreview({ preview }) {
  const changeNames = { added: '新增', removed: '删除', updated: '修改', unchanged: '内容不变' };
  const operation = row => row ? <><div>{row.label} · {WorkbenchTerms.operation_sources[row.source]}</div>
    {row.source === 'internal' ? <div>换型 {WorkbenchFormat.hours(row.setup_hours, ENTERED_HOURS)} / 单件 {WorkbenchFormat.hours(row.unit_hours, ENTERED_HOURS)}</div>
      : <><div>{row.external_group && row.external_group.merge_mode === 'merged' ? '整组周期 ' + WorkbenchFormat.number(row.external_group.total_days, ENTERED_DAYS) : '本序周期 ' + WorkbenchFormat.number(row.external_days, ENTERED_DAYS)} 天</div>
        {row.external_group && <div>外协段：工序 {row.external_group.start_sequence} 至 {row.external_group.end_sequence}</div>}
        <div>供应商：{row.resources.supplier ? row.resources.supplier.label : '未填写'}</div></>}</> : '—';
  const groups = preview.external_groups, groupList = rows => rows.length ? <ul>{rows.map((row, index) => <li key={index}>
    工序 {row.start_sequence} 至 {row.end_sequence}{row.piece_id ? ' · 分件 ' + row.piece_id : ''}；成员：{row.member_sequences.join('、')}；
    {row.merge_mode === 'merged' ? '整段只计算一次 ' + WorkbenchFormat.number(row.total_days, ENTERED_DAYS) + ' 天' : '按各工序周期分别计算'}
  </li>)}</ul> : '无外协段';
  return <><div className="batch-sync-summary">{Object.entries(changeNames).map(([key, label]) => <span key={key}>{label} <b>{preview.change_counts[key]}</b> 道</span>)}</div>
    <div className="batch-preview wb-table-frame" data-sticky-head><table className="tbl wb-table batch-sync-table" aria-label="工序更新前后对照"><caption className="wb-visually-hidden">工序更新前后对照</caption>
      <thead><tr><th scope="col" style={{ width: 90 }}>工序 / 变化</th><th scope="col">当前批次工序</th><th scope="col">更新后</th></tr></thead><tbody>
        {preview.changes.map((row, index) => <tr key={index}><td><div>{row.sequence}{row.piece_id ? ' · ' + row.piece_id : ''}</div><div>{changeNames[row.change]}</div></td><td>{operation(row.before)}</td><td>{operation(row.after)}</td></tr>)}
      </tbody></table></div>
    {(groups.before.length > 0 || groups.after.length > 0) && <section aria-label="外协段更新前后对照"><h3>外协段更新前后对照</h3>
      <div className="wb-table-frame"><table className="tbl wb-table"><caption className="wb-visually-hidden">外协段更新前后对照</caption>
        <thead><tr><th scope="col">当前批次外协段</th><th scope="col">更新后外协段</th></tr></thead>
        <tbody><tr><td>{groupList(groups.before)}</td><td>{groupList(groups.after)}</td></tr></tbody></table></div></section>}
    <div className="batch-sync-resources"><h3>设备和人员指定</h3>{preview.cleared_resources.length ? <><p>以下 {preview.cleared_resources.length} 道工序的指定将被清除，更新后可重新指定。</p>
      <ul>{preview.cleared_resources.map(row => <li key={row.business_code}>{row.business_code}：{[row.machine && '设备 ' + row.machine.label, row.operator && '人员 ' + row.operator.label].filter(Boolean).join('；')}</li>)}</ul></>
      : <p>当前工序没有设备或人员指定，无需清除。</p>}</div>
    <p>确认后，将用上表中的工艺工序替换本批次现有工序。</p></>;
}
// preview 是宿主发布、本窗展示的这份预检；confirmable 是宿主给出的这次发布能否确认（确认被明确拒绝后为 false，窗内没有重新预检的入口）。
function Preview({ preview, confirmable, command, onClose, onCommitted }) {
  const seen = React.useRef(null), [acknowledged, setAcknowledged] = React.useState(false);
  const [now, setNow] = React.useState(() => Date.now());
  const action = preview.operation.split('.')[1], subject = action === 'bulk_confirm' ? preview.preview_ref : preview.entity_ref;
  // 批量变更与工序更新的预检成功响应必签确认票和到期时间。
  const expiresAt = preview.write_context.expires_at;
  React.useEffect(() => {
    const remaining = Date.parse(expiresAt) - Date.now();
    if (remaining <= 0) { setNow(Date.now()); return undefined; }
    const timer = setTimeout(() => setNow(Date.now()), Math.min(remaining + 1, 2147483647));
    return () => clearTimeout(timer);
  }, [expiresAt]);
  const expired = now >= Date.parse(expiresAt);
  const guardOwner = WorkbenchGuards.useDirtyGuard({ dirty: command.phase !== 'done' && (acknowledged && !expired && confirmable || command.busy || command.unconfirmed),
    message: '批次变更确认尚未完成，离开会放弃本次确认。' });
  React.useEffect(() => {
    if (command.phase !== 'done' || seen.current === command.result.receipt_ref) return;
    seen.current = command.result.receipt_ref; onCommitted(command.result);
  }, [command.phase, command.result]);
  async function close(detail) {
    if (command.busy) return;
    if (command.phase !== 'done' && !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) && !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  const value = row => {
    if (!row) return '删除';
    const rawEntries = rawDateEntries(row.fields);
    return <><div>{[row.business_code, row.relationships.part_no, ...B.fields.map(key => display(key, row.fields[key]))].join(' · ')}</div>
      {rawEntries && <WorkbenchReference label="原值" entries={rawEntries} />}
      {row.operations.map((op, index) => <div key={index}>{op.business_code} · {op.sequence} · {op.label} · {WorkbenchTerms.operation_sources[op.source]} ·
        {Object.values(op.resources).filter(Boolean).map(resource => resource.label).join(' / ')} · {op.source === 'internal'
          ? <>换型 {WorkbenchFormat.hours(op.setup_hours, ENTERED_HOURS)} / 单件 {WorkbenchFormat.hours(op.unit_hours, ENTERED_HOURS)}</>
          : <>{op.external_group && op.external_group.merge_mode === 'merged' ? '整组周期 ' + WorkbenchFormat.number(op.external_group.total_days, ENTERED_DAYS) : '本序周期 ' + WorkbenchFormat.number(op.external_days, ENTERED_DAYS)} 天</>} · {WorkbenchTerms.execution_states[op.execution_state]}</div>)}
      <div>物料需求 {row.relationships.material_requirement_count} 项</div></>;
  };
  const deleting = action === 'bulk_confirm' && preview.action === 'delete';
  // 只删一个批次时标题直接点名；删除要先核对明细并勾选，主按钮按危险动作着色。
  const single = deleting && preview.rows.length === 1 && preview.rows[0].before ? preview.rows[0].before.business_code : null;
  const title = action === 'sync_confirm' ? '确认更新批次工序' : single ? '确认删除批次 ' + single : '确认批量' + ({ update: '修改', delete: '删除', copy: '复制' })[preview.action];
  const reason = !confirmable ? '当前预检已失效，请关闭后重新核对再确认。' : expired ? '当前预检已过期，请关闭后重新核对再确认。' : deleting && !acknowledged ? '请先核对明细并勾选确认删除。' : '';
  const confirmBlocked = command.unconfirmed ? command.busy : (command.busy || Boolean(reason));
  return <Modal title={title} icon={deleting ? 'trash-2' : 'check'} guardOwner={guardOwner} locked={command.busy} onClose={close}
    footer={<><Button onClick={close} disabled={command.busy}>{command.phase === 'done' ? '关闭' : '取消'}</Button>{command.phase !== 'done' && <Button icon={deleting ? 'trash-2' : 'check'} className={'btn ' + (deleting ? 'danger' : 'primary')} disabled={confirmBlocked} reason={command.unconfirmed ? '' : reason}
      onClick={() => { if (confirmBlocked) return; if (command.unconfirmed) command.replay(); else command.submit('batch', action, subject, preview.write_context, { preview_ref: preview.preview_ref }); }}>{action === 'sync_confirm' ? '确认更新工序' : deleting ? '确认删除' : '确认变更'}</Button>}</>}>
    <div className="modal-b">{action === 'sync_confirm' ? <SyncPreview preview={preview} /> : <div className="batch-preview wb-table-frame" data-sticky-head><table className="tbl wb-table"><caption className="wb-visually-hidden">批次变更前后对照</caption><thead><tr><th scope="col">原记录</th><th scope="col">确认后</th></tr></thead><tbody>
      {preview.rows.map(row => <tr key={row.entity_ref}><td>{value(row.before)}</td><td>{value(row.after)}</td></tr>)}
    </tbody></table></div>}
      <Issues issues={preview.warnings} />
      {deleting && command.phase !== 'done' && <label className="batch-check"><input type="checkbox" checked={acknowledged} disabled={command.busy || command.unconfirmed || expired || !confirmable} onChange={event => setAcknowledged(event.target.checked)} />
        {single ? '已核对明细，确认删除批次 ' + single + '。' : '已核对全部明细，确认删除这 ' + WorkbenchFormat.number(preview.rows.length, { digits: 0 }) + ' 个批次。'}</label>}
      <Feedback command={command} action={deleting ? 'delete' : 'save'} /></div>
  </Modal>;
}
const BatchForms = { BaseEditor, Preview };

export { BatchForms, BaseEditor, Preview };
export default BatchForms;
