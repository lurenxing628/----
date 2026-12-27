import A from './ProcessActionContract.js';
import ProcessActionPreview from './ProcessActionPreview.jsx';
import APSProcessAPI from './ProcessAPI.js';
import { Button, CommandAction, ErrorBox, Issues, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import React from './shared/runtime/react.js';
import { useGuardedRun, usePublishedPreview } from './shared/session/preview-session.js';
import { useSnapshotTicket } from './shared/session/query.js';
import { useWriteExpiry } from './shared/session/write-basis.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';

// basis 是新增零件依据的持有者（ProcessWorkspace 的列表读取），base 是新增草稿依据的那次列表读取（开窗时取现值）。
// 新增窗刷新成功即向 basis 发布，现值与 base 不同就是待核对；批量删除只用自己的预检，不碰 basis。
function ProcessCollectionActions({ request, command, basis, onClose, onCommitted, onOpen }) {
  const [base, setBase] = React.useState(() => basis.current);
  const [draft, setDraft] = React.useState({ business_code: '', label: '', route_raw: '', remark: '' });
  const [error, setError] = React.useState(null);
  const [ackedPreview, setAckedPreview] = React.useState(null),
    [opening, setOpening] = React.useState(false);
  const notified = React.useRef(null),
    controller = React.useRef(null),
    bodyRef = React.useRef(null),
    topErrorRef = React.useRef(null),
    commandFeedbackRef = React.useRef(null),
    formId = React.useId();
  const guardId = 'process-collection-' + React.useId();
  const create = request.mode === 'create';
  // 只有批量删除发布预检：确认删除送出预检签出的写票。新增零件直接消费列表的 create_context。
  const preview = usePublishedPreview({
    intent: command,
    guardOwner: guardId,
    getSubject: () => request,
    tokenOf: (value) => value.data.write_context.write_token,
  });
  const reread = useGuardedRun({ intent: command, guardOwner: guardId, getSubject: () => request });
  const ticket = useSnapshotTicket(request.snapshot_ref, (signal) =>
    APSProcessAPI.refreshPartSnapshot(request, signal),
  );
  const done = command.phase === 'done';
  const saved = done ? command.result.data : null;
  useFormErrorReveal({ error: [error, preview.error], scopeRef: bodyRef, feedbackRef: topErrorRef });
  useFormErrorReveal({ error: command.error, scopeRef: bodyRef, feedbackRef: commandFeedbackRef });
  const result = preview.value,
    data = result && result.data;
  // “已核对全部明细”只属于勾选时的那份预检：预检撤下或换新，勾选随之失效。
  const ack = result !== null && ackedPreview === result;
  // 保存成功后父列表随即重读，现值会暂空；回执窗不再核对，也不读现值。
  const review = create && !done && basis.current !== null && basis.current !== base;
  // 离开提醒（R13）：新增看已填的字段；删除窗没有可填写的内容，只读的删除预检和它上面的核对勾选都不算草稿。
  // 两者都守提交在途与结果未决。
  const dirty =
    !done &&
    ((create && Object.values(draft).some((value) => value !== '')) || command.busy || Boolean(command.unconfirmed));
  const locked = command.busy || opening || reread.loading,
    editLocked = locked || Boolean(command.unconfirmed);
  const { expired, checkExpired } = useWriteExpiry(!create && data ? data.expires_at : null);
  const runPreview = (signal) =>
    ticket.withFresh(
      (snap) => {
        const body = A.deleteBody({ ...request, snapshot_ref: snap });
        return APSProcessAPI.bulkPreview(body, signal);
      },
      { isAlive: () => !signal.aborted, signal },
    );
  React.useEffect(
    () => () => {
      if (controller.current) controller.current.abort();
    },
    [],
  );
  const guardMessage = command.unconfirmed
    ? create
      ? '上次新增零件操作尚未收到结果，可能已生效；离开将无法核对本次结果，请先点「重试并核对结果」或刷新列表核对。'
      : '上次删除操作尚未收到结果，删除可能已生效；离开将无法核对本次结果，请先点「重试并核对结果」或刷新列表核对。'
    : create
      ? '新增零件的图号、名称或路线填写尚未保存，离开会丢弃当前内容。'
      : '批量删除正在提交，结果尚未确认；离开将放弃本次结果核对。';
  const guardOwner = WorkbenchGuards.useDirtyGuard({ owner: guardId, dirty, message: guardMessage });
  React.useEffect(() => {
    if (!done || notified.current === command.result.receipt_ref) return;
    notified.current = command.result.receipt_ref;
    onCommitted(command.result);
  }, [done, command.result, onCommitted]);
  // 确认删除被判过期：列表读快照票也已作废，下次预检先续票。
  React.useEffect(() => {
    if (command.stale) ticket.markStale();
  }, [command.stale, ticket]);
  async function close(detail) {
    if (locked) return;
    const confirmed = Boolean(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner);
    if (!done && !confirmed && !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return;
    preview.cancel();
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    onClose();
  }
  async function preflight() {
    if (locked || done || preview.loading) return;
    await preview.run((signal) => {
      setError(null);
      return runPreview(signal);
    });
  }
  async function readCurrent() {
    if (locked || done) return;
    await reread.run(
      (signal) => {
        setError(null);
        return APSProcessAPI.list('part', { ...request.scope, page: 1, size: request.page_size }, signal);
      },
      {
        onCommit: (read) => basis.publish(read),
        onError: (problem) => {
          basis.fail();
          setError(problem);
        },
      },
    );
  }
  async function openCreated() {
    if (!saved || locked || controller.current) return;
    const abort = new AbortController();
    controller.current = abort;
    setOpening(true);
    setError(null);
    try {
      const detail = await APSProcessAPI.detail('part', saved.entity_ref, abort.signal);
      if (!abort.signal.aborted && command.reset()) onOpen(saved.entity_ref, detail);
    } catch (problem) {
      if (!abort.signal.aborted) setError(problem);
    } finally {
      if (controller.current === abort) {
        controller.current = null;
        if (!abort.signal.aborted) setOpening(false);
      }
    }
  }
  const showRefresh =
    create &&
    !done &&
    (reread.loading ||
      basis.loadFailed ||
      (review
        ? !basis.usable(basis.current.data.create_context.write_token)
        : !basis.usable(base.data.create_context.write_token) || command.stale));
  let reason = create ? '' : A.blocked(result);
  if (!create && !reason && expired) reason = '预检已过期，请重新预检。';
  if (!create && !reason && !ack) reason = '请先核对并勾选完整删除范围。';
  if (create && !basis.usable(base.data.create_context.write_token)) reason = '本次未保存，请刷新资料后再试。';
  if (review) reason = '请先核对新读取的资料。';
  else if (create && basis.loadFailed) reason = '最新资料尚未刷新成功，请再次刷新或取消关闭。';
  function updateDraft(key, value) {
    setDraft((current) => ({ ...current, [key]: value }));
    setError(null);
    command.clearRejection();
  }
  function replay() {
    if (locked || done || preview.loading || !command.unconfirmed) return;
    setError(null);
    preview.clearError();
    return command.replay();
  }
  function confirm(event) {
    if (event) event.preventDefault();
    if (command.unconfirmed || locked || done || preview.loading) return;
    if (reason || (!create && checkExpired())) return;
    setError(null);
    preview.clearError();
    try {
      if (create) command.submit('process', 'create', null, base.data.create_context, A.createInput(draft));
      else
        command.submit('process_bulk', 'confirm', data.preview_ref, data.write_context, {
          preview_ref: data.preview_ref,
        });
    } catch (problem) {
      setError(problem);
    }
  }
  return (
    <div className={'plana rm-actions' + (data ? ' rm-wide' : '')}>
      <Modal
        title={create ? '新增零件' : request.refs && request.refs.length === 1 ? '删除零件' : '批量删除零件'}
        icon={create ? 'plus' : 'trash-2'}
        guardOwner={guardOwner}
        locked={locked}
        onClose={close}
        footer={
          <>
            {done && !create && <p role="status">{'已确认删除 ' + saved.deleted_count + ' 个零件。'}</p>}
            <Button disabled={locked} onClick={() => close()}>
              {done ? '完成' : '取消'}
            </Button>
            {!create && !done && (
              <Button icon="check" disabled={locked} busy={preview.loading} onClick={preflight}>
                {result || preview.error || command.phase === 'rejected' ? '重新预检' : '检查删除范围'}
              </Button>
            )}
            {!done && (
              <CommandAction
                pending={command.unconfirmed}
                busy={command.busy}
                locked={locked || preview.loading}
                onReplay={replay}
              >
                {(create || data) && (
                  <Button
                    busy={command.busy}
                    icon={create ? 'plus' : 'trash-2'}
                    className={'btn ' + (create ? 'primary' : 'danger')}
                    disabled={locked || preview.loading}
                    reason={reason}
                    type={create ? 'submit' : 'button'}
                    form={create ? formId : undefined}
                    onClick={create ? undefined : confirm}
                  >
                    {create ? '保存零件' : '确认删除'}
                  </Button>
                )}
              </CommandAction>
            )}
            {done && create && (
              <Button icon="arrow-right" className="btn primary" busy={opening} disabled={locked} onClick={openCreated}>
                打开工艺详情
              </Button>
            )}
          </>
        }
      >
        <div className="modal-b scroll rm-body" ref={bodyRef}>
          {create && !done && (
            <form id={formId} className="fgrid" onSubmit={confirm}>
              {[
                ['business_code', '图号'],
                ['label', '零件名称'],
                ['route_raw', '路线文字（选填）'],
                ['remark', '备注（选填）'],
              ].map(([key, label]) => (
                <label className={'field' + (['route_raw', 'remark'].includes(key) ? ' full' : '')} key={key}>
                  {label}
                  {['route_raw', 'remark'].includes(key) ? (
                    <textarea
                      aria-label={label}
                      rows={key === 'route_raw' ? 4 : 2}
                      disabled={editLocked}
                      value={draft[key]}
                      onChange={(event) => updateDraft(key, event.target.value)}
                    />
                  ) : (
                    <input
                      aria-label={label}
                      required
                      disabled={editLocked}
                      value={draft[key]}
                      onChange={(event) => updateDraft(key, event.target.value)}
                    />
                  )}
                </label>
              ))}
            </form>
          )}
          {create && !done && (
            <>
              <p>新增后，可打开工艺详情补齐路线、归属和工时。</p>
              {showRefresh && (
                <Button icon="refresh-cw" disabled={locked} onClick={readCurrent}>
                  {WorkbenchTerms.refresh_latest}
                </Button>
              )}
            </>
          )}
          {review && (
            <div role="status">
              <p>已读取最新资料，填写内容未改。请核对后继续保存。</p>
              <Button
                disabled={locked}
                onClick={() => {
                  if (command.reset()) setBase(basis.current);
                }}
              >
                {WorkbenchTerms.accept_latest}
              </Button>
            </div>
          )}
          {!create && (
            <p>
              本次选中 {request.refs.length}{' '}
              个零件（含其他页已选）；已被批次使用的零件不能删除。有一项不能删，本次就一项也不删。
            </p>
          )}
          {preview.loading && <p role="status">正在检查删除范围…</p>}
          <div ref={topErrorRef}>
            <ErrorBox error={error} />
            <ErrorBox error={preview.error} />
          </div>
          <Issues issues={(result && result.warnings) || []} />
          {/* 整批不能提交（can_confirm 为假）时只列各行事实与原因，不引导勾选。 */}
          {data && (
            <>
              <ProcessActionPreview key={data.preview_ref} data={data} />
              {!done && data.can_confirm && (
                <label className="rm-check">
                  <input
                    type="checkbox"
                    checked={ack}
                    disabled={editLocked || preview.loading || expired}
                    onChange={(event) => setAckedPreview(event.target.checked ? result : null)}
                  />
                  已核对全部明细，确认删除这些零件。
                </label>
              )}
            </>
          )}
          {done ? (
            <>
              <Issues issues={command.result.warnings} />
              {create && <p role="status">零件已登记，工艺资料待补齐。打开详情前会先刷新这条零件。</p>}
            </>
          ) : (
            <div ref={commandFeedbackRef}>
              <Feedback command={command} />
            </div>
          )}
        </div>
      </Modal>
    </div>
  );
}

export { ProcessCollectionActions };
export default ProcessCollectionActions;
