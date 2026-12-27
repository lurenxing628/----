import React from './shared/runtime/react.js';
import B from './BatchContract.js';
import APSBatchAPI from './BatchAPI.js';
import { useQuery } from './shared/session/query.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { subjectGuardDirty } from './shared/session/subject-lifecycle.js';
import { Button, CommandAction, Field, Modal, ErrorBox, Issues, useFormErrorReveal } from './ResourceControls.jsx';
import { BaseFields, display, rawDateEntry } from './BatchControls.jsx';
import { SyncPreview } from './BatchSyncPreview.jsx';
import { BulkRows, GenerationRows, SplitPlan, UnsplitPlan, SPLIT_BLANK } from './BatchPreviewBodies.jsx';
import { useWriteExpiry } from './shared/session/write-basis.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { Feedback } from './ResourceForms.jsx';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { failure, reconcileDraft, reconcileNotice } from './shared/contract/kit.js';
import { findBadNativeInputs } from './shared/dom/native-input-validity.js';

// basis 是本弹窗依据的写入依据持有者：新增用列表读取的持有者（取 create_context），编辑用打开批次的详情持有者。
// 草稿建在开窗时的现值 base 上；刷新成功就把读到的资料发布给持有者，现值与 base 不是同一份时显示核对、等用户采用。
// 刷新失败交给宿主的 onReadFailure 判定（编辑时整批 404 由宿主退役批次）；subjectRetired 是宿主对打开批次的退役结论，新增时恒为 false。
// settlement：宿主对本窗这次回执的写后读结算（「刷新保存结果」只重读）：重读进行中锁住全部关闭入口，读到后宿主就关窗。
// partRef 是新增时预选的零件：草稿和未改动基线都从它开始，所以预选本身不算未保存修改。
function BaseEditor({ creating, partRef = '', basis, onReadFailure, subjectRetired, command, onClose, settlement }) {
  const [base, setBase] = React.useState(() => basis.current);
  const entity = creating ? null : base.data,
    context = creating ? base.data.create_context : entity.write_context;
  const baseDraft = React.useMemo(() => (entity ? B.draft(entity) : { ...B.draft(null), part_ref: partRef }), [entity]);
  const [value, setValue] = React.useState(baseDraft);
  const [error, setError] = React.useState(null);
  const form = React.useId(),
    guardId = React.useId(),
    action = entity ? 'update' : 'create';
  const formElement = React.useRef(null),
    errorRef = React.useRef(null),
    feedbackRef = React.useRef(null);
  const paths = ['business_code', 'plan_code', 'part_ref', ...B.fields.map((key) => 'fields.' + key)];
  const admitted = React.useMemo(() => B.admitDraft(value, entity), [value, entity]);
  const currentError = error || command.error;
  const formDirty = React.useMemo(
    () =>
      entity
        ? admitted.errors.length > 0 || Object.keys(admitted.body.fields).length > 0
        : value.business_code !== baseDraft.business_code ||
          value.plan_code !== baseDraft.plan_code ||
          value.part_ref !== baseDraft.part_ref ||
          B.fields.some((key) =>
            key === 'quantity' ? value.quantity.trim() !== '' : !B.sameField(key, value[key], baseDraft[key]),
          ),
    [entity, admitted, value, baseDraft],
  );
  const done = command.phase === 'done';
  const reread = useGuardedRun({
    intent: command,
    guardOwner: guardId,
    getSubject: () => (entity ? entity.ref : null),
  });
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: subjectGuardDirty(subjectRetired, formDirty, { done, busy: command.busy, unconfirmed: command.unconfirmed }),
    message: '批次资料尚未保存或存在待核对提交，离开会丢失本次填写。',
  });
  useFormErrorReveal({ error, scopeRef: formElement, feedbackRef: errorRef });
  useFormErrorReveal({ error: command.error, scopeRef: formElement, feedbackRef });
  async function close(detail) {
    if (command.busy || command.refreshing || reread.loading || settlement.loading) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  const choices = useQuery((signal) => APSBatchAPI.choices(signal), [], { enabled: !entity });
  const locked = command.busy || command.refreshing || done || reread.loading;
  const editLocked = locked || command.unconfirmed || subjectRetired || Boolean(entity && basis.loadFailed);
  const latest = !done && basis.current !== null && basis.current !== base ? basis.current : null;
  const review = latest && !reread.loading && !basis.loadFailed && !subjectRetired ? latest : null;
  const refreshFailed = basis.loadFailed || Boolean(!entity && choices.error);
  const reviewToken = review ? (creating ? review.data.create_context : review.data.write_context).write_token : null;
  const showRefresh =
    !done &&
    !subjectRetired &&
    (reread.loading ||
      refreshFailed ||
      (review ? !basis.usable(reviewToken) : !basis.usable(context.write_token) || command.stale));
  const submitReason = subjectRetired
    ? '该批次已不存在，请关闭后返回批次列表。'
    : review
      ? '请先核对最新资料。'
      : refreshFailed
        ? '最新资料尚未刷新成功，请再次刷新或取消关闭。'
        : !basis.usable(context.write_token)
          ? entity
            ? '原批次资料已变化，请先点「刷新最新资料」，核对后点「已核对，继续编辑」再保存。'
            : '批次列表已变化，请先刷新最新资料后再新增。'
          : '';
  const submitBlocked = locked || Boolean(submitReason) || (!entity && !choices.result);
  function reload() {
    if (locked || subjectRetired) return;
    // 新增依据要后台另读第 1 页（不改用户正在看的列表页）并重读图号候选，两者都成功才算刷新成功。
    let choicesProblem = null;
    const load = entity
      ? (signal) => {
          setError(null);
          return APSBatchAPI.detail(entity.ref, signal);
        }
      : async (signal) => {
          setError(null);
          const [listRes, choicesRes] = await Promise.allSettled([
            APSBatchAPI.list({ page: 1, size: 20, sort: 'business_code', direction: 'asc' }, signal),
            choices.reloadAndWait(),
          ]);
          if (listRes.status === 'rejected') throw listRes.reason;
          if (choicesRes.status === 'rejected') {
            choicesProblem = choicesRes.reason;
            throw choicesProblem;
          }
          return listRes.value;
        };
    return reread.run(load, {
      onCommit: (read) => basis.publish(read),
      onError: (problem) => {
        onReadFailure(problem);
        // 图号候选读取失败由候选自己的错误框显示。
        if (problem !== choicesProblem) setError(problem);
      },
    });
  }
  function acceptReview() {
    let notice = '';
    if (entity) {
      const next = review.data,
        fresh = B.draft(next);
      const specs = B.fields.map((key) => ({
        key,
        label: B.fieldNames[key],
        kind: B.fieldKinds[key],
        writable: B.fieldWritable(next, key),
      }));
      const merged = reconcileDraft(value, baseDraft, fresh, specs);
      notice = reconcileNotice(merged);
      setValue(merged.draft);
    } else if (value.part_ref && !choices.result.data.parts.some((row) => row.ref === value.part_ref)) {
      setValue((current) => ({ ...current, part_ref: '' }));
    }
    setBase(review);
    command.reset();
    setError(notice ? failure(notice) : null);
  }
  async function submit(event) {
    event.preventDefault();
    if (command.unconfirmed || submitBlocked) return;
    const badInput = findBadNativeInputs(formElement.current);
    if (badInput) {
      setError(badInput);
      return;
    }
    if (admitted.errors.length) {
      setError(failure('请核对标红的项。', { fields: admitted.errors }));
      return;
    }
    if (!Object.keys(admitted.body.fields).length) {
      setError(failure('没有需要保存的变更。'));
      return;
    }
    setError(null);
    try {
      await command.submit('batch', action, entity ? entity.ref : null, context, admitted.body);
    } catch (error) {
      setError(error);
    }
  }
  return (
    <Modal
      title={entity ? '编辑批次基础信息' : '新增批次'}
      icon="box"
      guardOwner={guardOwner}
      locked={command.busy || command.refreshing || reread.loading || settlement.loading}
      onClose={close}
      footer={
        <>
          <Button onClick={close} disabled={command.busy || command.refreshing || reread.loading || settlement.loading}>
            {done || subjectRetired ? '关闭' : '取消'}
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
                type="submit"
                form={form}
                icon="check"
                className="btn primary"
                disabled={submitBlocked}
                reason={submitReason}
              >
                {entity ? '保存基础信息' : '确认新增'}
              </Button>
            </CommandAction>
          )}
        </>
      }
    >
      <form id={form} ref={formElement} className="modal-b form" onSubmit={submit} noValidate>
        <BaseFields
          value={value}
          setValue={(next) => {
            setValue(next);
            setError(null);
            command.clearRejection();
          }}
          entity={entity}
          disabled={editLocked}
          choices={choices.result && choices.result.data}
          error={currentError}
        />
        <ErrorBox ref={errorRef} error={error} excludePaths={paths} />
        <ErrorBox error={choices.error} />
        <div ref={feedbackRef}>
          <Feedback command={command} excludePaths={error ? [] : paths} settlement={settlement} />
        </div>
        {done && <SavedResult settlement={settlement} />}
        {showRefresh && (
          <Button icon="refresh-cw" disabled={locked || subjectRetired} onClick={reload}>
            {WorkbenchTerms.refresh_latest}
          </Button>
        )}
        {review && (
          <div className="batch-band">
            <Issues issues={[{ message: '已读到最新资料，已填写的内容没有被覆盖。' }]} />
            {entity && (
              <dl>
                {B.fields.map((key) => {
                  const raw = review.data.fields[key],
                    rawEntry = rawDateEntry(key, raw);
                  return (
                    <React.Fragment key={key}>
                      <dt>{B.fieldNames[key]}</dt>
                      <dd>
                        {display(key, raw)}
                        {rawEntry && <WorkbenchReference label="原值" entries={rawEntry} />}
                      </dd>
                    </React.Fragment>
                  );
                })}
              </dl>
            )}
            <Button onClick={acceptReview} disabled={locked}>
              {WorkbenchTerms.accept_latest}
            </Button>
          </div>
        )}
      </form>
    </Modal>
  );
}
const CONFIRM_LABELS = { sync_confirm: '确认更新工序', split_confirm: '确认拆批', unsplit_confirm: '确认撤销拆批' };
const BULK_LABELS = { update: '确认变更', copy: '确认变更', delete: '确认删除', generate_operations: '确认生成工序' };
function previewTitle(action, preview, single) {
  if (action === 'sync_confirm') return '确认更新批次工序';
  if (action === 'split_confirm') return '拆批';
  if (action === 'unsplit_confirm') return '撤销拆批 · ' + preview.child_code;
  if (single) return '确认删除批次 ' + single;
  return preview.action === 'generate_operations'
    ? '批量生成工序'
    : '确认批量' + { update: '修改', delete: '删除', copy: '复制' }[preview.action];
}
// action 是这个窗要确认的动作（工序更新、拆批、撤销拆批或批量确认）；preview 是宿主发布、本窗展示的这份预检，拆批窗刚打开或改了数量时为 null。
// confirmable 是宿主给出的这次发布能否确认（确认被明确拒绝、改选待重检或重新预检失败后为 false）；loading 是宿主正在重新预检。
// 窗内能重新预检的只有工序更新（逐道选择、用料去处，由宿主统一持有 syncDraft 与 submittedSync，onRepreview 交完整选择）和拆批（数量，onRepreview 交数量，onEdit 是改了数量）。
// 整批不能提交（can_confirm 为假，后端不签写票）时：不出现核对勾选与“确认后将……”的说明，确认按钮禁用并写明原因，逐行结果与问题照常显示。
// settlement：宿主对本窗这次回执的写后读结算（「刷新保存结果」只重读）：重读进行中锁住全部关闭入口，读到后宿主就关窗。
// 草稿与基础信息、逐道补充、物料编辑、撤出窗同一套判断（subjectGuardDirty）：这次确认过程里任一人工输入都算草稿，离开前提醒。
// 窗内的输入是拆批数量；宿主持有的输入是批量修改填的条件（drafted）与工序更新草稿（syncDraft）。删除的核对勾选只是确认，不算草稿。
function Preview({
  action,
  preview,
  session,
  drafted,
  syncDraft,
  submittedSync,
  subjectRetired,
  command,
  onRepreview,
  onEdit,
  onClose,
  settlement,
}) {
  const { loading, error } = session;
  const confirmable = session.value !== null && session.value === preview;
  const [acknowledged, setAcknowledged] = React.useState(false),
    [splitText, setSplitText] = React.useState('');
  const bodyRef = React.useRef(null),
    errorRef = React.useRef(null),
    feedbackRef = React.useRef(null);
  useFormErrorReveal({ error, scopeRef: bodyRef, feedbackRef: errorRef });
  useFormErrorReveal({ error: command.error, scopeRef: bodyRef, feedbackRef });
  const sync = action === 'sync_confirm';
  const syncStale = sync && syncDraft !== submittedSync;
  const writable = preview !== null && preview.can_confirm;
  const { expired, checkExpired } = useWriteExpiry(writable ? preview.write_context.expires_at : null);
  const done = command.phase === 'done';
  const entered =
    drafted ||
    splitText.trim() !== '' ||
    (sync && (Object.keys(syncDraft.choices).length > 0 || Object.keys(syncDraft.materials).length > 0));
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    dirty: subjectGuardDirty(subjectRetired, entered, { done, busy: command.busy, unconfirmed: command.unconfirmed }),
    message: '批次变更确认尚未完成，离开会放弃本次填写和确认。',
  });
  async function close(detail) {
    if (command.busy || settlement.loading) return;
    if (
      !done &&
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  const bulk = action === 'bulk_confirm' ? preview.action : null,
    deleting = bulk === 'delete';
  // 只删一个批次时标题直接点名，危险色的「确认删除」就是确认；一次删多个批次要先核对明细并勾选。
  const single =
    deleting && preview.rows.length === 1 && preview.rows[0].before ? preview.rows[0].before.business_code : null;
  const needsAcknowledgement = deleting && !single;
  const retry =
    action === 'split_confirm'
      ? '请重新点「预检可开工数量」。'
      : sync
        ? '请点「重新预检」重新核对。'
        : '请关闭后重新核对再确认。';
  const reason = subjectRetired
    ? '该批次已不存在，请关闭后返回批次列表。'
    : preview === null
      ? '请先预检可开工数量。'
      : loading
        ? '正在重新预检，请稍候。'
        : !confirmable
          ? '当前预检已失效，' + retry
          : syncStale
            ? '当前预检与当前选择不一致，' + retry
            : !preview.can_confirm
              ? '这次预检没有通过，请按上面列出的问题或原因处理。'
              : expired
                ? '当前预检已过期，' + retry
                : needsAcknowledgement && !acknowledged
                  ? '请先核对明细并勾选确认删除。'
                  : '';
  const confirmBlocked = command.busy || Boolean(reason);
  const editLocked = Boolean(command.busy || command.unconfirmed || done || loading || subjectRetired);
  const syncInteractive = !done && !command.unconfirmed && !subjectRetired;
  function confirm() {
    if (command.unconfirmed || confirmBlocked) return;
    if (checkExpired()) return;
    session.clearError();
    command.submit(
      'batch',
      action,
      action === 'bulk_confirm' ? preview.preview_ref : preview.entity_ref,
      preview.write_context,
      { preview_ref: preview.preview_ref },
    );
  }
  const body =
    preview === null ? null : sync ? (
      <SyncPreview
        preview={preview}
        draft={syncDraft}
        active={syncInteractive}
        stale={!confirmable || syncStale}
        expired={expired}
        loading={loading}
        disabled={editLocked}
        onSelect={(next) => {
          if (!editLocked) onRepreview(next);
        }}
      />
    ) : action === 'split_confirm' ? (
      <SplitPlan preview={preview} />
    ) : action === 'unsplit_confirm' ? (
      <UnsplitPlan preview={preview} />
    ) : bulk === 'generate_operations' ? (
      <GenerationRows preview={preview} />
    ) : (
      <BulkRows preview={preview} />
    );
  return (
    <Modal
      title={previewTitle(action, preview, single)}
      icon={deleting ? 'trash-2' : 'check'}
      guardOwner={guardOwner}
      locked={command.busy || settlement.loading}
      onClose={close}
      footer={
        <>
          <Button onClick={close} disabled={command.busy || settlement.loading}>
            {done || subjectRetired ? '关闭' : '取消'}
          </Button>
          {!done && (
            <CommandAction
              pending={command.unconfirmed}
              busy={command.busy}
              locked={Boolean(command.refreshing)}
              onReplay={command.replay}
            >
              <Button
                busy={command.busy}
                icon={deleting ? 'trash-2' : 'check'}
                className={'btn ' + (deleting ? 'danger' : 'primary')}
                disabled={confirmBlocked}
                reason={reason}
                onClick={confirm}
              >
                {action === 'bulk_confirm' ? BULK_LABELS[bulk] : CONFIRM_LABELS[action]}
              </Button>
            </CommandAction>
          )}
        </>
      }
    >
      <div className="modal-b" ref={bodyRef}>
        {action === 'split_confirm' && (
          <div className="toolbar">
            <Field label="拆出数量" path="quantity" error={error} hint={SPLIT_BLANK + '。'}>
              <input
                inputMode="numeric"
                value={splitText}
                disabled={editLocked}
                onChange={(event) => {
                  setSplitText(event.target.value);
                  onEdit();
                }}
              />
            </Field>
            <Button
              icon="refresh-cw"
              busy={loading}
              disabled={editLocked}
              onClick={() => {
                if (!editLocked) onRepreview(splitText);
              }}
            >
              预检可开工数量
            </Button>
          </div>
        )}
        {body}
        {preview !== null && <Issues issues={preview.warnings} />}
        <ErrorBox ref={errorRef} error={error} excludePaths={['quantity']} />
        {sync && syncInteractive && (!confirmable || syncStale || expired) && (
          <div className="toolbar">
            <Button
              icon="refresh-cw"
              busy={loading}
              disabled={editLocked}
              onClick={() => {
                if (!editLocked) onRepreview(syncDraft);
              }}
            >
              重新预检
            </Button>
          </div>
        )}
        {needsAcknowledgement && writable && !done && (
          <label className="batch-check">
            <input
              type="checkbox"
              checked={acknowledged}
              disabled={editLocked || expired || !confirmable}
              onChange={(event) => setAcknowledged(event.target.checked)}
            />
            {'已核对全部明细，确认删除这 ' + WorkbenchFormat.number(preview.rows.length, { digits: 0 }) + ' 个批次。'}
          </label>
        )}
        <div ref={feedbackRef}>
          <Feedback command={command} action={bulk} settlement={settlement} />
        </div>
        {done && <SavedResult settlement={settlement} />}
      </div>
    </Modal>
  );
}
const BatchForms = { BaseEditor, Preview };

export { BatchForms, BaseEditor, Preview };
export default BatchForms;
