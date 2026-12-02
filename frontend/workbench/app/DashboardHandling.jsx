import React from './shared/runtime/react.js';
import C from './DashboardContract.js';
import P from './DashboardPanels.jsx';
import { Button, Modal, ErrorBox } from './ResourceControls.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { failure, sameSecondText, sameTrimText, reconcileDraft, reconcileNotice } from './shared/contract/kit.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { useGuardedRun } from './shared/session/preview-session.js';

function draftFor(item) { return { target_status: item.handling.status, ...Object.fromEntries(C.fields.filter(k => k !== 'evidence_ref').map(k => [k, item.handling[k] || ''])), reason: '' }; }
function sameHandlingDraft(a, b, reopen) {
  if (a === b) return true;
  if (!a || !b) return false;
  if (reopen) return sameTrimText(a.reason, b.reason);
  if (a.target_status !== b.target_status) return false;
  return C.fields.filter(k => k !== 'evidence_ref').every(k =>
    k === 'completed_at' ? sameSecondText(a[k], b[k]) : sameTrimText(a[k], b[k])
  );
}

function inputFor(draft, reopen) {
  const normalized = text => text.trim() || null;
  if (reopen) { C.check(normalized(draft.reason), '请填写重开原因。'); return { reason: draft.reason.trim() }; }
  const input = { target_status: draft.target_status, ...Object.fromEntries(C.fields.filter(k => k !== 'evidence_ref').map(k => [k, normalized(draft[k])])) };
  if (input.completed_at && /^\d{4}-\d\d-\d\dT\d\d:\d\d$/.test(input.completed_at)) input.completed_at += ':00';
  C.check(input.remark, '请填写原因说明。');
  if (input.target_status !== 'new') C.check(input.owner && input.deadline && input.action, '请填写责任人、期限和处置行动。');
  if (input.target_status === 'closed') C.check(input.completed_at && input.completion_evidence && input.evidence_reference_text, '关闭前请填写完成时间、具体完成结果和可核对凭据。');
  return input;
}

function Receipt({ saved, onFinish }) {
  return <><div className="dy-note success" role="status">
    {WorkbenchTerms.outcomes.done('处置', saved.receipt.result === 'unchanged' ? '内容和原来一样，没有新增历史记录' : '处置和历史都已保存')}</div>
    <p>{saved.subject}</p><WorkbenchReference entries={{ '结果编号': saved.receipt.receipt_ref }} />
    <P.Facts handling={saved.receipt.data.handling} />
    <Button reasonDisplay="inline" icon="check" onClick={onFinish}>完成</Button></>;
}

// basis 是宿主按选中条目及当前筛选持有的条目读取：弹窗开窗时取它的现值作草稿依据，窗内重读向它发布、失败也记在它那里，
// 关窗重开时直接接着用；能否发起新提交由它按拒绝事实与刷新失败判断。没有选中条目时只查看已确认回执，此时依据为空。
function Handling({ basis, scope, command, onClose, onFinish }) {
  // 弹窗自持开窗时的条目依据，列表刷新期间宿主读取暂空不会卸载弹窗或丢弃草稿。
  const [base, setBase] = React.useState(basis.current);
  const item = base && base.data.item;
  const [baseDraft, setBaseDraft] = React.useState(() => item ? draftFor(item) : null);
  const [draft, setDraft] = React.useState(baseDraft);
  const [error, setError] = React.useState(null);
  const lifecycle = useSubjectLifecycle(item ? item.item_ref : null);
  const guardId = React.useId();
  const reread = useGuardedRun({ intent: command, guardOwner: guardId, getSubject: () => item.item_ref });
  const reading = reread.loading;
  const saved = command.saved, reopen = item && item.handling.status === 'closed';
  const dirty = Boolean(item && draft && baseDraft && !sameHandlingDraft(draft, baseDraft, reopen));
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: lifecycle.guardDirty(dirty, { done: Boolean(saved), busy: command.busy || reading, unconfirmed: Boolean(command.unconfirmed) }),
    message: command.unconfirmed ? '上次处置结果尚未确认，离开前请先核对。' : '当前处置填写内容尚未保存，离开会放弃本次填写。'
  });
  async function close(detail) {
    if (command.busy || reading) return;
    if (detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner
        || await WorkbenchGuards.confirmLeave({ owner: guardOwner })) {
      if (command.unconfirmed) command.abandon();
      else command.clearRejection();
      onClose();
    }
  }
  const action = reopen ? 'reopen' : 'transition', context = item && item.write_context;
  const revoked = Boolean(context) && !basis.usable(context.write_token);
  // 待核对是派生值：宿主持有者的最新读取已不是草稿依据，且这次读取成功、条目仍在范围内，就等用户采用。
  const review = item && !saved && basis.current !== base && !reading && !basis.loadFailed && !lifecycle.inactive ? basis.current.data.item : null;
  const locked = command.busy || reading || Boolean(command.refreshing);
  const editLocked = locked || !!command.unconfirmed || lifecycle.inactive;
  const update = (k, v) => { setDraft(previous => ({ ...previous, [k]: v })); setError(null); if (!revoked) command.clearRejection(); };
  async function reloadItem() {
    if (locked || !item) return;
    const { snapshot_ref: _, ...durable } = scope;
    const cleanQuery = { ...durable, page: 1 };
    await reread.run(async (signal, { isCurrent }) => {
      setError(null);
      const listRes = await C.list(cleanQuery, signal, item.item_ref, null);
      if (!listRes.data.checked_item.in_scope) {
        if (isCurrent()) {
          lifecycle.markOutOfScope();
          basis.fail();
          setError(failure('这条记录在最新列表中已消除或不在当前筛选范围，请关闭后刷新列表查看。'));
        }
        return undefined;
      }
      return C.detail(item.item_ref, { ...cleanQuery, snapshot_ref: listRes.meta.snapshot_ref }, undefined, signal);
    }, {
      onCommit: read => { lifecycle.markActive(); basis.publish(read); },
      onError: e => {
        if (isEntityNotFound(e)) lifecycle.markOutOfScope();
        basis.fail();
        setError(e);
      }
    });
  }
  function acceptReview() {
    if (locked || !review) return;
    const freshReopen = review.handling.status === 'closed';
    const freshDraft = draftFor(review);
    let nextDraft = freshDraft, notice = '';
    if (Boolean(reopen) !== freshReopen) {
      notice = '该条目在最新资料中的处置状态已切换，已更新为最新状态，请核对后重新填写。';
    } else if (freshReopen) {
      nextDraft = { ...freshDraft, reason: draft.reason };
    } else {
      const allowedTarget = review.allowed_transitions.includes(draft.target_status);
      const handlingKeys = ['target_status', ...C.fields.filter(k => k !== 'evidence_ref')];
      const specs = [
        {
          keys: handlingKeys,
          label: '处置状态及处置内容',
          same: (a, b) => sameHandlingDraft(a, b, false),
          writable: allowedTarget
        }
      ];
      const merged = reconcileDraft(draft, baseDraft, freshDraft, specs);
      nextDraft = merged.draft;
      notice = reconcileNotice(merged);
    }
    setBase(basis.current);
    setBaseDraft(freshDraft);
    setDraft(nextDraft);
    command.clearRejection();
    setError(notice ? failure(notice) : null);
  }
  async function replay() {
    if (locked || !command.unconfirmed) return;
    setError(null);
    await command.replay();
  }
  async function submit() {
    if (command.unconfirmed) { await replay(); return; }
    if (locked || review || revoked || lifecycle.inactive) return;
    try { const input = inputFor(draft, reopen); setError(null); await command.submit(item, action, input); } catch (e) { setError(e); }
  }
  const activeError = error || command.error;
  const disabledReason = review ? '已读到最新条目，请先采用最新条目核对后再提交。'
    : lifecycle.outOfScope ? '这条记录在最新列表中已消除或不在当前筛选范围，请关闭后刷新列表查看。'
    : basis.loadFailed ? '最新条目尚未刷新成功，请再次刷新或关闭窗口。'
    : revoked ? '这条记录状态已变化，请点「刷新最新条目」核对，或请关闭后刷新列表重新打开。'
    : !context || context.capabilities[action] !== true ? '这条记录现在不能处置，请刷新后重试。' : '';
  return <Modal title={saved ? '处置结果' : reopen ? '重新打开处置' : '登记条目处置'} icon={reopen ? 'refresh-cw' : 'square-pen'} locked={locked} guardOwner={guardOwner} onClose={close}
    footer={<><Button reasonDisplay="inline" onClick={() => close()} disabled={locked}>关闭</Button>
      {!saved && item && <Button icon="refresh-cw" busy={reading} disabled={command.busy} onClick={reloadItem}>刷新最新条目</Button>}
      {!saved && <Button reasonDisplay={activeError && activeError.message === disabledReason ? 'tooltip' : 'inline'} icon="check" className="btn primary" busy={locked} disabled={!command.unconfirmed && (lifecycle.inactive || basis.loadFailed)} reason={command.unconfirmed ? '' : disabledReason} onClick={submit}>{reopen ? '确认重新打开' : '提交处置'}</Button>}</>}>
    <div className="dy-dialog-body"><ErrorBox error={activeError} />
      {command.unconfirmed && !command.busy && <Button icon="refresh-cw" className="btn primary" disabled={locked} onClick={replay}>重试核对上次结果</Button>}
      {review && <div className="dy-note" role="status">已读到最新条目（当前状态：{C.statuses[review.handling.status]}），您的填写内容未被覆盖。
        <Button icon="check" disabled={locked} onClick={acceptReview}>采用最新条目并保留草稿</Button></div>}
      {saved ? <Receipt saved={saved} onFinish={onFinish} /> : item && <><h3>{item.subject}</h3><div className="dy-tools"><P.Risk risk={item.risk} /><P.Status handling={item.handling} /></div>
        {reopen ? <><div className="dy-note">重开后状态变为跟进中，本次填的完成内容会清除。原来的完成时间、结果和凭据都留在历史里。</div><label className="dy-form">重开原因<textarea aria-label="重开原因" value={draft.reason} disabled={editLocked} onChange={e => update('reason', e.target.value)} /></label><P.Facts handling={item.handling} /></> : <form className="dy-form" onSubmit={e => { e.preventDefault(); submit(); }}>
          <label>目标处置状态<select aria-label="目标处置状态" value={draft.target_status} onChange={e => update('target_status', e.target.value)} disabled={editLocked}>{item.allowed_transitions.map(s => <option key={s} value={s}>{C.statuses[s]}</option>)}</select></label>
          <label>责任人<input aria-label="责任人" value={draft.owner} onChange={e => update('owner', e.target.value)} disabled={editLocked} /></label>
          <label>责任期限<input aria-label="责任期限" type="date" value={draft.deadline} onChange={e => update('deadline', e.target.value)} disabled={editLocked} /></label>
          <label>完成时间<input aria-label="完成时间" type="datetime-local" step="1" value={draft.completed_at} onChange={e => update('completed_at', e.target.value)} disabled={editLocked} /></label>
          {['action', 'remark', 'completion_evidence', 'evidence_reference_text'].map(k => <label key={k} className="wide">{C.labels[k]}<textarea aria-label={C.labels[k]} value={draft[k]} onChange={e => update(k, e.target.value)} disabled={editLocked} /></label>)}
        </form>}
      </>}
    </div></Modal>;
}

const DashboardHandling = Handling;

export { DashboardHandling, Handling, draftFor, inputFor };
export default DashboardHandling;
