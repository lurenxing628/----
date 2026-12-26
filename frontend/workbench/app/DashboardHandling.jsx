import React from './shared/runtime/react.js';
import C from './DashboardContract.js';
import P from './DashboardPanels.jsx';
import { Button, CommandAction, Modal, ErrorBox, useFormErrorReveal } from './ResourceControls.jsx';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { failure, sameSecondText, sameTrimText, reconcileDraft, reconcileNotice } from './shared/contract/kit.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { fieldErrors, fieldMessages } from './resource-contract.js';
import { findBadNativeInputs } from './shared/dom/native-input-validity.js';

const HANDLING_FORM_FIELDS = [
  'reason',
  'target_status',
  'owner',
  'deadline',
  'completed_at',
  'action',
  'remark',
  'completion_evidence',
  'evidence_reference_text',
];

// 本次动作说明每次开窗都从空起草，不带入条目上保留的上一次原因说明。
function draftFor(item) {
  return {
    target_status: item.handling.status,
    ...Object.fromEntries(C.fields.filter((k) => k !== 'remark').map((k) => [k, item.handling[k] || ''])),
    remark: '',
    reason: '',
  };
}
function sameHandlingDraft(a, b, reopen) {
  if (a === b) return true;
  if (reopen) return sameTrimText(a.reason, b.reason);
  if (a.target_status !== b.target_status) return false;
  return C.fields.every((k) => (k === 'completed_at' ? sameSecondText(a[k], b[k]) : sameTrimText(a[k], b[k])));
}

// 状态转移的退回标记与必填项规则由后端 workbench_dashboard_input.transition_rules 随条目交付，前端直接消费，不按状态顺序自猜。
function transitionRule(item, targetStatus) {
  const rules = item.transition_rules;
  if (item.handling.status === 'closed') return { backward: false, required_fields: rules.reopen.required_fields };
  return rules.transitions[targetStatus];
}

function fieldValidationError(fields) {
  const err = failure(fields.length === 1 ? fields[0].message : '请补齐标有 * 的必填项后再提交。');
  err.fields = fields;
  return err;
}

function inputFor(draft, item) {
  const normalized = (text) => text.trim() || null;
  const reopen = item.handling.status === 'closed';
  const rule = transitionRule(item, draft.target_status);
  if (reopen) {
    const reason = normalized(draft.reason);
    if (rule.required_fields.includes('reason') && !reason) {
      throw fieldValidationError([{ path: 'reason', message: '请填写重开原因。' }]);
    }
    return { reason };
  }
  const input = {
    target_status: draft.target_status,
    ...Object.fromEntries(C.fields.map((k) => [k, normalized(draft[k])])),
  };
  if (input.completed_at && /^\d{4}-\d\d-\d\dT\d\d:\d\d$/.test(input.completed_at)) input.completed_at += ':00';
  const missing = rule.required_fields.filter((k) => !input[k]);
  if (missing.length) {
    throw fieldValidationError(
      missing.map((path) => ({
        path,
        message:
          path === 'remark' && rule.backward
            ? '退回到更早的处置状态请填写退回原因。'
            : '请填写' + C.labels[path] + '。',
      })),
    );
  }
  return input;
}

// 处置回执的结果说明：窗内回执与关窗后值班台上的提示共用这一句。
function receiptText(saved) {
  return WorkbenchTerms.outcomes.done(
    '处置',
    saved.receipt.result === 'unchanged' ? '内容没有变化，无需重复保存' : '已保存处置记录',
  );
}
// 已确认的回执留在窗内，直到宿主按这次回执读回值班台后关窗；读回进行中或失败由 SavedResult 说明，「刷新保存结果」只重读不重提交。
function Receipt({ saved, settlement }) {
  return (
    <>
      <div className="dy-note success" role="status">
        {receiptText(saved)}
      </div>
      <p>{saved.subject}</p>
      <WorkbenchReference entries={{ 结果编号: saved.receipt.receipt_ref }} />
      <P.Facts handling={saved.receipt.data.handling} />
      <SavedResult settlement={settlement} subject="值班台" />
    </>
  );
}

function renderFieldLabel(text, required) {
  return (
    <>
      {text}
      {required && (
        <span className="req" aria-hidden="true">
          *
        </span>
      )}
    </>
  );
}

// basis 是宿主按选中条目及当前筛选持有的条目读取：弹窗开窗时取它的现值作草稿依据，窗内重读向它发布、失败也记在它那里，
// 关窗重开时直接接着用；能否发起新提交由它按拒绝事实与刷新失败判断。
// settlement：宿主对这次回执的写后读结算（useWriteSettlement）：读回成功宿主就关窗并交付回执；读回进行中锁住全部关闭入口；
// 读回失败时窗口留着回执与「刷新保存结果」，用户关窗由宿主（onClose）经 settlement.dismiss 补交一次。
function Handling({ basis, scope, command, onClose, settlement }) {
  // 弹窗自持开窗时的条目依据（宿主只在有当前条目时开窗），列表刷新期间宿主读取暂空不会卸载弹窗或丢弃草稿。
  const [base, setBase] = React.useState(basis.current);
  const item = base.data.item;
  const [baseDraft, setBaseDraft] = React.useState(() => draftFor(item));
  const [draft, setDraft] = React.useState(baseDraft);
  const [error, setError] = React.useState(null);
  const bodyRef = React.useRef(null),
    formRef = React.useRef(null),
    errorRef = React.useRef(null);
  const lifecycle = useSubjectLifecycle(item.item_ref);
  const guardId = React.useId();
  const reread = useGuardedRun({ intent: command, guardOwner: guardId, getSubject: () => item.item_ref });
  const reading = reread.loading;
  const saved = command.saved,
    reopen = item.handling.status === 'closed';
  const dirty = !sameHandlingDraft(draft, baseDraft, reopen);
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    // 守的是改过的草稿与在途、未决的提交；「刷新最新条目」只是读取，不算未保存内容。条目出域时草稿怎么守由 lifecycle 统一回答。
    dirty: lifecycle.guardDirty(dirty, {
      done: Boolean(saved),
      busy: command.busy,
      unconfirmed: Boolean(command.unconfirmed),
    }),
    message: command.unconfirmed
      ? '上次处置结果尚未确认，离开前请先核对。'
      : '当前处置填写内容尚未保存，离开会放弃本次填写。',
  });
  async function close(detail) {
    if (closeLocked) return;
    if (
      (detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) ||
      (await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    ) {
      if (command.unconfirmed) command.abandon();
      else command.clearRejection();
      onClose();
    }
  }
  const action = reopen ? 'reopen' : 'transition',
    context = item.write_context;
  const revoked = !basis.usable(context.write_token);
  // 待核对是派生值：宿主持有者的最新读取已不是草稿依据，且这次读取成功、条目仍在范围内，就等用户采用。
  const review =
    !saved && basis.current !== base && !reading && !basis.loadFailed && !lifecycle.inactive
      ? basis.current.data.item
      : null;
  const locked = command.busy || reading || Boolean(command.refreshing),
    closeLocked = locked || settlement.loading;
  const editLocked = locked || !!command.unconfirmed || lifecycle.inactive;
  const update = (k, v) => {
    setDraft((previous) => ({ ...previous, [k]: v }));
    setError(null);
    if (!revoked) command.clearRejection();
  };
  async function reloadItem() {
    if (locked) return;
    const { snapshot_ref: _, ...durable } = scope;
    const cleanQuery = { ...durable, page: 1 };
    await reread.run(
      async (signal, { isCurrent }) => {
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
      },
      {
        onCommit: (read) => {
          lifecycle.markActive();
          basis.publish(read);
        },
        onError: (e) => {
          if (isEntityNotFound(e)) lifecycle.markOutOfScope();
          basis.fail();
          setError(e);
        },
      },
    );
  }
  function acceptReview() {
    if (locked || !review) return;
    const freshReopen = review.handling.status === 'closed';
    const freshDraft = draftFor(review);
    let nextDraft = freshDraft,
      notice = '';
    if (Boolean(reopen) !== freshReopen) {
      notice = '该条目在最新资料中的处置状态已切换，已更新为最新状态，请核对后重新填写。';
    } else if (freshReopen) {
      nextDraft = { ...freshDraft, reason: draft.reason };
    } else {
      const handlingKeys = ['target_status', ...C.fields];
      const specs = [
        {
          keys: handlingKeys,
          label: '处置状态及处置内容',
          same: (a, b) => sameHandlingDraft(a, b, false),
        },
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
    if (command.unconfirmed || locked || review || revoked || lifecycle.inactive) return;
    const badInput = findBadNativeInputs(formRef.current);
    if (badInput) {
      setError(badInput);
      return;
    }
    try {
      const input = inputFor(draft, item);
      setError(null);
      await command.submit(item, action, input);
    } catch (e) {
      setError(e);
    }
  }
  const activeError = error || command.error;
  useFormErrorReveal({ error: [error, command.error], scopeRef: bodyRef, feedbackRef: errorRef });
  const activeFieldErrors = fieldErrors(activeError);
  const fieldMessage = (key) => fieldMessages(activeFieldErrors, key).join(' ');
  const activeRule = saved ? null : transitionRule(item, draft.target_status);
  const requiredFields = new Set(activeRule ? activeRule.required_fields : []);
  const isBackward = Boolean(activeRule && activeRule.backward);
  const disabledReason = review
    ? '已读到最新条目，请先采用最新条目核对后再提交。'
    : lifecycle.outOfScope
      ? '这条记录在最新列表中已消除或不在当前筛选范围，请关闭后刷新列表查看。'
      : basis.loadFailed
        ? '最新条目尚未刷新成功，请再次刷新或关闭弹窗。'
        : revoked
          ? '这条记录状态已变化，请点「刷新最新条目」核对，或请关闭后刷新列表重新打开。'
          : context.capabilities[action] !== true
            ? '这条记录现在不能处置，请刷新后重试。'
            : '';
  return (
    <Modal
      title={saved ? '处置结果' : reopen ? '重新打开处置' : '登记条目处置'}
      icon={reopen ? 'refresh-cw' : 'square-pen'}
      locked={closeLocked}
      guardOwner={guardOwner}
      onClose={close}
      footer={
        <>
          <Button reasonDisplay="inline" onClick={() => close()} disabled={closeLocked}>
            关闭
          </Button>
          {!saved && (
            <Button icon="refresh-cw" busy={reading} disabled={command.busy} onClick={reloadItem}>
              刷新最新条目
            </Button>
          )}
          {!saved && (
            <CommandAction pending={command.unconfirmed} busy={command.busy} locked={locked} onReplay={replay}>
              <Button
                reasonDisplay={activeError && activeError.message === disabledReason ? 'tooltip' : 'inline'}
                icon="check"
                className="btn primary"
                busy={locked}
                disabled={lifecycle.inactive || basis.loadFailed}
                reason={disabledReason}
                onClick={submit}
              >
                {reopen ? '确认重新打开' : '提交处置'}
              </Button>
            </CommandAction>
          )}
        </>
      }
    >
      <div className="dy-dialog-body" ref={bodyRef}>
        <ErrorBox ref={errorRef} error={activeError} excludePaths={HANDLING_FORM_FIELDS} />
        {review && (
          <div className="dy-note" role="status">
            已读到最新条目（当前状态：{C.statuses[review.handling.status]}），可核对并保留已填内容。
            <Button icon="check" disabled={locked} onClick={acceptReview}>
              采用最新条目并保留草稿
            </Button>
          </div>
        )}
        {saved ? (
          <Receipt saved={saved} settlement={settlement} />
        ) : (
          <>
            <h3>{item.subject}</h3>
            <div className="dy-tools">
              <P.Risk risk={item.risk} />
              <P.Status handling={item.handling} />
            </div>
            {reopen ? (
              <>
                <div className="dy-note">
                  重开后状态变为跟进中，本次填的完成内容会清除。原来的完成时间、结果和凭据都留在历史里。
                </div>
                <label className={'dy-form' + (fieldMessage('reason') ? ' err' : '')} data-field-path="reason">
                  <span>{renderFieldLabel('重开原因', requiredFields.has('reason'))}</span>
                  <textarea
                    aria-label="重开原因"
                    aria-required={requiredFields.has('reason') || undefined}
                    aria-invalid={fieldMessage('reason') ? 'true' : undefined}
                    value={draft.reason}
                    disabled={editLocked}
                    onChange={(e) => update('reason', e.target.value)}
                  />
                  {fieldMessage('reason') && (
                    <span className="wb-field-error" role="alert">
                      {fieldMessage('reason')}
                    </span>
                  )}
                </label>
                <P.Facts handling={item.handling} />
              </>
            ) : (
              <form
                ref={formRef}
                className="dy-form"
                noValidate
                onSubmit={(e) => {
                  e.preventDefault();
                  submit();
                }}
              >
                <label className={fieldMessage('target_status') ? 'err' : undefined} data-field-path="target_status">
                  <span>目标处置状态</span>
                  <select
                    aria-label="目标处置状态"
                    aria-invalid={fieldMessage('target_status') ? 'true' : undefined}
                    value={draft.target_status}
                    onChange={(e) => update('target_status', e.target.value)}
                    disabled={editLocked}
                  >
                    {Object.keys(item.transition_rules.transitions).map((s) => (
                      <option key={s} value={s}>
                        {C.statuses[s]}
                      </option>
                    ))}
                  </select>
                  {fieldMessage('target_status') && (
                    <span className="wb-field-error" role="alert">
                      {fieldMessage('target_status')}
                    </span>
                  )}
                </label>
                <label className={fieldMessage('owner') ? 'err' : undefined} data-field-path="owner">
                  <span>{renderFieldLabel('责任人', requiredFields.has('owner'))}</span>
                  <input
                    aria-label="责任人"
                    aria-required={requiredFields.has('owner') || undefined}
                    aria-invalid={fieldMessage('owner') ? 'true' : undefined}
                    value={draft.owner}
                    onChange={(e) => update('owner', e.target.value)}
                    disabled={editLocked}
                  />
                  {fieldMessage('owner') && (
                    <span className="wb-field-error" role="alert">
                      {fieldMessage('owner')}
                    </span>
                  )}
                </label>
                <label className={fieldMessage('deadline') ? 'err' : undefined} data-field-path="deadline">
                  <span>{renderFieldLabel('责任期限', requiredFields.has('deadline'))}</span>
                  <input
                    aria-label="责任期限"
                    type="date"
                    aria-required={requiredFields.has('deadline') || undefined}
                    aria-invalid={fieldMessage('deadline') ? 'true' : undefined}
                    value={draft.deadline}
                    onChange={(e) => update('deadline', e.target.value)}
                    disabled={editLocked}
                  />
                  {fieldMessage('deadline') && (
                    <span className="wb-field-error" role="alert">
                      {fieldMessage('deadline')}
                    </span>
                  )}
                </label>
                <label className={fieldMessage('completed_at') ? 'err' : undefined} data-field-path="completed_at">
                  <span>{renderFieldLabel('完成时间', requiredFields.has('completed_at'))}</span>
                  <input
                    aria-label="完成时间"
                    type="datetime-local"
                    step="1"
                    aria-required={requiredFields.has('completed_at') || undefined}
                    aria-invalid={fieldMessage('completed_at') ? 'true' : undefined}
                    value={draft.completed_at}
                    onChange={(e) => update('completed_at', e.target.value)}
                    disabled={editLocked}
                  />
                  {fieldMessage('completed_at') && (
                    <span className="wb-field-error" role="alert">
                      {fieldMessage('completed_at')}
                    </span>
                  )}
                </label>
                {['action', 'remark', 'completion_evidence', 'evidence_reference_text'].map((k) => {
                  const required = requiredFields.has(k);
                  const label =
                    k !== 'remark' ? C.labels[k] : isBackward ? '退回原因（必填）' : C.labels.remark + '（选填）';
                  const msg = fieldMessage(k);
                  return (
                    <label key={k} className={'wide' + (msg ? ' err' : '')} data-field-path={k}>
                      <span>{renderFieldLabel(label, required)}</span>
                      <textarea
                        aria-label={label}
                        aria-required={required || undefined}
                        aria-invalid={msg ? 'true' : undefined}
                        value={draft[k]}
                        onChange={(e) => update(k, e.target.value)}
                        disabled={editLocked}
                      />
                      {msg && (
                        <span className="wb-field-error" role="alert">
                          {msg}
                        </span>
                      )}
                    </label>
                  );
                })}
              </form>
            )}
          </>
        )}
      </div>
    </Modal>
  );
}

const DashboardHandling = Handling;

export { DashboardHandling, receiptText };
export default DashboardHandling;
