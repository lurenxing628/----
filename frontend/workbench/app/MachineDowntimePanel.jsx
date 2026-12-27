import { Button, CommandAction, ErrorBox, Field, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import APSResourceAPI from './resource-api.js';
import { failure, reconcileDraft, reconcileNotice, sameLocalTimeText, sameTrimText } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import S from './shared/session/command-session.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { useWriteSettlement } from './shared/session/write-settlement.js';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchGuards from './WorkbenchGuards.js';

const blank = () => ({ start_time: '', end_time: '', reason_code: 'maintenance', reason_detail: '' });
function toDraft(row) {
  if (!row) return blank();
  return {
    start_time: row.start_time.replace(' ', 'T'),
    end_time: row.end_time.replace(' ', 'T'),
    reason_code: row.reason_code,
    reason_detail: row.reason_detail || '',
  };
}
const sameWindow = (a, b) => sameLocalTimeText(a.start_time, b.start_time) && sameLocalTimeText(a.end_time, b.end_time);
function sameDowntimeDraft(a, b) {
  return sameWindow(a, b) && a.reason_code === b.reason_code && sameTrimText(a.reason_detail, b.reason_detail);
}
const downtimeSpecs = [
  { keys: ['start_time', 'end_time'], label: '停机时段', same: sameWindow },
  { key: 'reason_code', label: '停机原因', kind: 'exact' },
  { key: 'reason_detail', label: '原因说明', kind: 'trim' },
];
// 停机窗每次打开都自己读停机记录，写入依据的持有者就留在窗内：开窗首读和保存后的写后读直接成为草稿依据 base；
// 手动“读取最新记录”读到的新资料发布给持有者，待用户采用后才成为 base。
// 保存确收后按回执重读停机记录（写后读结算）：重读进行中锁住编辑与关闭；读到后才复位命令、清空这一笔的填写，
// 并把回执交给宿主重读列表；读不到时窗内给「刷新保存结果」（只重读），手动关窗时补交回执。
function MachineDowntimePanel({ entity, onClose, onCommitted }) {
  const api = APSResourceAPI.forNamespace('resources'),
    command = S.useCommand(api),
    [selection, setSelection] = React.useState(null);
  const lifecycle = useSubjectLifecycle(entity.ref);
  const basis = useWriteBasis(command.ledger, null);
  const [base, setBase] = React.useState(null),
    [readState, setReadState] = React.useState({ loading: true, error: null });
  const [draft, setDraft] = React.useState(blank),
    [original, setOriginal] = React.useState(blank),
    [error, setError] = React.useState(null);
  const [confirmCancel, setConfirmCancel] = React.useState(false);
  const formRef = React.useRef(null),
    readErrorRef = React.useRef(null),
    errorRef = React.useRef(null),
    feedbackRef = React.useRef(null);
  const ownerId = 'machine-downtime-' + React.useId();
  useFormErrorReveal({ error: readState.error, feedbackRef: readErrorRef });
  useFormErrorReveal({ error, scopeRef: formRef, feedbackRef: errorRef });
  useFormErrorReveal({ error: command.error, scopeRef: formRef, feedbackRef });
  const reread = useGuardedRun({ intent: command, guardOwner: ownerId, getSubject: () => entity.ref });
  // 开窗首读与手动重读是同一串读取：后开始的一次让先开始的作废。
  const autoSeq = React.useRef(0),
    autoController = React.useRef(null);
  function cancelAutoRead() {
    autoSeq.current += 1;
    if (autoController.current) {
      autoController.current.abort();
      autoController.current = null;
    }
  }
  function readAuto() {
    cancelAutoRead();
    const seq = autoSeq.current,
      controller = new AbortController();
    autoController.current = controller;
    setBase(null);
    setReadState({ loading: true, error: null });
    api.downtimes(entity.ref, controller.signal).then(
      (latest) => {
        if (autoSeq.current !== seq) return;
        autoController.current = null;
        basis.publish(latest);
        setBase(latest);
        setReadState({ loading: false, error: null });
      },
      (problem) => {
        if (autoSeq.current !== seq) return;
        autoController.current = null;
        if (isEntityNotFound(problem)) lifecycle.retire();
        else basis.fail();
        setReadState({ loading: false, error: problem });
      },
    );
  }
  React.useEffect(() => {
    readAuto();
    return cancelAutoRead;
  }, [entity.ref]);
  const data = base && base.data,
    done = command.phase === 'done',
    reading = reread.loading;
  const locked = command.busy || command.refreshing || done || reading,
    editLocked = locked || Boolean(command.unconfirmed) || lifecycle.inactive;
  // 待采用的最新记录是派生的：持有者现值不是草稿所依据的那次读取；有读取进行中或最近一次读取失败时不提供采用。
  const review =
    !readState.loading && !reading && !basis.loadFailed && basis.current !== null && basis.current !== base
      ? basis.current
      : null;
  // 离开提醒只看在途写、结果未决和改过的字段：重读停机记录是只读的，取消确认只是确认步骤（R13）；切换记录仍要先退出取消确认。
  const edited = !sameDowntimeDraft(draft, original),
    dirty = confirmCancel || edited,
    form = React.useId();
  const owner = WorkbenchGuards.useDirtyGuard({
    owner: ownerId,
    dirty: lifecycle.guardDirty(edited, { done, busy: command.busy, unconfirmed: command.unconfirmed }),
    message: '停机资料尚未保存或存在待核对提交，离开会丢失本次填写。',
  });
  function readLatest(signal) {
    cancelAutoRead();
    setReadState({ loading: false, error: null });
    setError(null);
    return api.downtimes(entity.ref, signal);
  }
  const settlement = useWriteSettlement(done ? command.result.receipt_ref : null, {
    read: readLatest,
    onSettled: (latest) => {
      const empty = blank();
      basis.publish(latest);
      setBase(latest);
      setSelection(null);
      setDraft(empty);
      setOriginal(empty);
      setConfirmCancel(false);
      onCommitted(command.result);
      command.reset();
    },
  });
  async function close(detail) {
    if (command.busy || command.refreshing || reading || settlement.loading) return;
    if (
      (detail && detail.guardConfirmed && detail.guardOwner === owner) ||
      (await WorkbenchGuards.confirmLeave({ owner }))
    ) {
      if (!settlement.dismiss(() => onCommitted(command.result))) return;
      if (command.unconfirmed) command.abandon();
      else if (!command.reset()) return;
      onClose();
    }
  }
  function select(row) {
    command.clearRejection();
    const value = toDraft(row);
    setSelection(row);
    setDraft(value);
    setOriginal(value);
    setConfirmCancel(false);
    setError(null);
  }
  function updateDraft(key, value) {
    command.clearRejection();
    setError(null);
    setDraft((current) => ({ ...current, [key]: value }));
  }
  // 首读等待或失败时还没有 data；读到的停机记录必带写入上下文和写票。
  // 设备或停机已不存在、记录已取消、写票已旧都是过期码，命令会话把所发写票登记为拒绝，这里只问持有者。
  const needsRefresh = Boolean(data && !basis.usable(data.write_context.write_token));
  const saveBlocked = lifecycle.inactive || basis.loadFailed || !data || Boolean(review) || needsRefresh;
  async function save(event) {
    event.preventDefault();
    if (command.unconfirmed || locked || saveBlocked) return;
    const action = confirmCancel ? 'cancel' : selection ? 'update' : 'create';
    let payload = {};
    if (!confirmCancel) {
      let start_time = '',
        end_time = '';
      try {
        start_time = WorkbenchDatePickerModel.factoryTime(draft.start_time);
        end_time = WorkbenchDatePickerModel.factoryTime(draft.end_time);
      } catch (_) {
        setError(failure('请填写有效的停机起止时间，结束必须晚于开始。'));
        return;
      }
      if (!start_time || !end_time || end_time <= start_time) {
        setError(failure('请填写有效的停机起止时间，结束必须晚于开始。'));
        return;
      }
      payload = { ...draft, start_time, end_time };
    }
    setError(null);
    await command.submit('machine', 'downtime_' + action, entity.ref, data.write_context, {
      ...payload,
      ...(selection ? { downtime_ref: selection.ref } : {}),
    });
  }
  // 手动重读：有待核对提交时先确认离开，读取成功才放弃它；开始时让还没回来的开窗首读作废。
  async function reload() {
    if (locked || lifecycle.retired) return;
    await reread.run(readLatest, {
      onCommit: (latest) => basis.publish(latest),
      onError: (problem) => {
        if (isEntityNotFound(problem)) {
          lifecycle.retire();
          setConfirmCancel(false);
        } else basis.fail();
        setReadState({ loading: false, error: problem });
      },
    });
  }
  function acceptReview() {
    if (locked || lifecycle.inactive || !review) return;
    command.reset();
    setBase(review);
    if (!selection) {
      // 新建停机草稿不受最新列表变化影响，保留草稿继续编辑。
      setError(null);
      return;
    }
    const freshRow = review.data.rows.find((row) => row.ref === selection.ref);
    if (!freshRow || freshRow.status !== 'active') {
      const empty = blank();
      setSelection(null);
      setDraft(empty);
      setOriginal(empty);
      setConfirmCancel(false);
      setError(failure('原停机记录已取消或不存在，已切换到最新停机列表。'));
      return;
    }
    const freshDraft = toDraft(freshRow);
    const remoteEdited = !sameDowntimeDraft(freshDraft, original);
    const merged = reconcileDraft(draft, original, freshDraft, downtimeSpecs);
    const notice = reconcileNotice(merged);
    setSelection(freshRow);
    setOriginal(freshDraft);
    setDraft(merged.draft);
    if (confirmCancel && remoteEdited) {
      setConfirmCancel(false);
      setError(
        failure('该停机计划在最新记录中已有改动，已退出取消确认，请核对后再操作。' + (notice ? ' ' + notice : '')),
      );
      return;
    }
    setError(notice ? failure(notice) : null);
  }
  const saveReason = lifecycle.retired
    ? '当前设备已删除或不存在，请关闭弹窗。'
    : basis.loadFailed
      ? '最新停机记录尚未读取成功，请再次读取最新记录。'
      : review
        ? '请先采用最新停机记录后再保存。'
        : needsRefresh
          ? '停机记录已变化或已取消，请先读取并采用最新记录。'
          : '';
  return (
    <Modal
      title={'停机计划 · ' + entity.business_code}
      icon="wrench"
      onClose={close}
      guardOwner={owner}
      locked={command.busy || command.refreshing || reading || settlement.loading}
      footer={
        <>
          <Button onClick={close} disabled={command.busy || command.refreshing || reading || settlement.loading}>
            关闭
          </Button>
          {!done && (
            <CommandAction
              pending={command.unconfirmed}
              busy={command.busy}
              locked={locked}
              onReplay={() => {
                setError(null);
                command.replay();
              }}
            >
              <Button
                busy={command.busy}
                icon="check"
                form={form}
                type="submit"
                className="btn primary"
                disabled={locked || saveBlocked}
                reason={saveReason}
              >
                {confirmCancel ? '确认取消这段停机' : '保存停机计划'}
              </Button>
            </CommandAction>
          )}
        </>
      }
    >
      <form id={form} ref={formRef} className="modal-b form scroll" onSubmit={save}>
        <p>停机计划按起止时间限制排产。设备改为可用后，已有有效停机计划仍然生效；取消计划会保留原记录。</p>
        <ErrorBox ref={readErrorRef} error={readState.error} />
        {readState.loading && <p role="status">正在读取停机记录…</p>}
        <div className="wb-table-frame">
          <table className="tbl wb-table" aria-label="设备停机计划">
            <thead>
              <tr>
                <th>开始</th>
                <th>结束</th>
                <th>原因</th>
                <th>状态</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {data &&
                data.rows.map((row) => (
                  <tr key={row.ref}>
                    <td>{WorkbenchFormat.dateTime(row.start_time, { seconds: true, fractions: true })}</td>
                    <td>{WorkbenchFormat.dateTime(row.end_time, { seconds: true, fractions: true })}</td>
                    <td>
                      {data.reasons[row.reason_code]} {row.reason_detail}
                    </td>
                    <td>{row.status === 'active' ? '有效' : '已取消'}</td>
                    <td>
                      <Button disabled={editLocked || dirty || row.status === 'cancelled'} onClick={() => select(row)}>
                        {row.status === 'active' ? '编辑 / 取消' : '已取消'}
                      </Button>
                    </td>
                  </tr>
                ))}
            </tbody>
          </table>
        </div>
        {!done && (
          <Button disabled={editLocked || dirty} onClick={() => select(null)}>
            新增停机
          </Button>
        )}
        {!done && (
          <>
            <div className="fgrid">
              {['start_time', 'end_time'].map((key, index) => (
                <Field key={key} label={index ? '停机结束' : '停机开始'}>
                  <input
                    type="text"
                    data-picker-type="factory-local"
                    spellCheck={false}
                    placeholder="2026-10-12 08:00:00"
                    value={draft[key]}
                    disabled={editLocked || confirmCancel}
                    onChange={(event) => updateDraft(key, event.target.value)}
                  />
                </Field>
              ))}
              <Field label="停机原因">
                <select
                  value={draft.reason_code}
                  disabled={editLocked || confirmCancel}
                  onChange={(event) => updateDraft('reason_code', event.target.value)}
                >
                  {data &&
                    Object.entries(data.reasons).map(([key, label]) => (
                      <option key={key} value={key}>
                        {label}
                      </option>
                    ))}
                </select>
              </Field>
              <Field label="原因说明">
                <input
                  value={draft.reason_detail}
                  disabled={editLocked || confirmCancel}
                  onChange={(event) => updateDraft('reason_detail', event.target.value)}
                />
              </Field>
            </div>
            {selection && selection.status === 'active' && (
              <Button
                disabled={editLocked}
                onClick={() => {
                  setConfirmCancel(!confirmCancel);
                  setError(null);
                  command.clearRejection();
                }}
              >
                {confirmCancel ? '返回编辑' : '取消这段停机'}
              </Button>
            )}
            {confirmCancel && (
              <div role="status">
                <p>
                  已保存停机记录：
                  <b>
                    {WorkbenchFormat.dateTime(selection.start_time, { seconds: true, fractions: true })} 至{' '}
                    {WorkbenchFormat.dateTime(selection.end_time, { seconds: true, fractions: true })}
                  </b>
                  （{data.reasons[selection.reason_code]}
                  {selection.reason_detail ? ' · ' + selection.reason_detail : ''}）。
                </p>
                <p>
                  将取消上述已保存停机记录，上方未保存草稿不会生效。确认后，该时段不再限制设备排产，已有排程不会自动重排。
                </p>
              </div>
            )}
            <Button onClick={reload} disabled={locked || lifecycle.retired}>
              读取最新记录
            </Button>
          </>
        )}
        {review && !lifecycle.retired && (
          <div role="status">
            <p>已读取最新停机记录，采用后将保留仍有效的停机草稿和新增草稿。</p>
            <Button disabled={locked || lifecycle.inactive} onClick={acceptReview}>
              采用最新记录并保留有效草稿
            </Button>
          </div>
        )}
        <ErrorBox ref={errorRef} error={error} />
        <div ref={feedbackRef}>
          <Feedback command={command} settlement={settlement} />
        </div>
        {done && <SavedResult settlement={settlement} subject="停机记录" />}
      </form>
    </Modal>
  );
}

export { MachineDowntimePanel };
export default MachineDowntimePanel;
