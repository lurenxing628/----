import K from './CalendarContract.js';
import { Fields, fieldPaths, Policy, Segment } from './CalendarFields.jsx';
import {
  Button,
  CommandAction,
  EmptyState,
  ErrorBox,
  Field,
  Issues,
  Modal,
  Pager,
  useFormErrorReveal,
} from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import APSResourceAPI from './resource-api.js';
import { dateRange, monthRange } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';

function RangePreview({ result, page, setPage, onBack, disabled }) {
  const data = result.data,
    size = 10,
    pages = Math.max(1, Math.ceil(data.days.length / size));
  return (
    <>
      <div className="match-note is-block">
        <b>全部命中 {data.counts.selected} 天</b> · 变更 {data.counts.changed} 天 · 不变 {data.counts.unchanged} 天
        <div>
          {data.request.start_date} 至 {data.request.end_date} ·{' '}
          {{ all: '范围内每天', weekday: '仅周一至周五', weekend: '仅周六、周日' }[data.request.scope]}
        </div>
        <div>确认作用于全部 {data.counts.selected} 天，包含其他分页日期。</div>
        <div className="muted">预检变更有效至 {WorkbenchFormat.dateTime(data.expires_at)}</div>
      </div>
      <Pager
        page={{ number: page, pages, total: data.days.length, size }}
        sizes={[size]}
        unit="天"
        label="预检变更"
        onPage={setPage}
        showPageSelect
      />
      {!data.days.length && (
        <EmptyState
          kind="filtered"
          title="当前范围没有命中日期"
          hint="返回修改日期范围或「应用到」后，再预检变更。"
          action={
            <Button disabled={disabled} onClick={onBack}>
              修改日期范围
            </Button>
          }
        />
      )}
      <div className="card-scroll wb-table-shell wb-table-frame cal-preview-scroll" data-sticky-head>
        <table className="tbl wb-table cal-preview-table">
          <caption className="wb-visually-hidden">
            工作日历批量维护预检变更：第 {page} 页，确认将作用于全部 {data.counts.selected} 天
          </caption>
          <thead>
            <tr>
              <th scope="col" className="wb-col-key" style={{ width: 105 }}>
                日期
              </th>
              <th scope="col">变更前</th>
              <th scope="col">变更后</th>
            </tr>
          </thead>
          <tbody>
            {data.days.slice((page - 1) * size, page * size).map((row) => (
              <tr key={row.date}>
                <td className="wb-col-key">
                  <b>{row.date}</b>
                  <div className="muted">{row.changed ? '将变更' : '不变'}</div>
                </td>
                <td>
                  <Policy value={row.before} />
                </td>
                <td>
                  <Policy value={row.after} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}
// settlement 是宿主对这次回执的写后读结算：重读进行中锁住全部关闭入口，读回本月宿主就关窗，读不回窗口留着给「刷新保存结果」。
function CalendarRangeDialog({ month, defaultPeriods, command, onClose, settlement }) {
  const fullMonth = monthRange(month);
  const [range, setRange] = React.useState({ ...fullMonth, scope: 'all', operation: 'upsert' });
  const [value, setValue] = React.useState(() => K.draft(defaultPeriods));
  const [replaceNote, setReplaceNote] = React.useState(false);
  const [error, setError] = React.useState(null),
    [page, setPage] = React.useState(1);
  const dialogIdentity = React.useRef({}),
    formRef = React.useRef(null),
    previewErrorRef = React.useRef(null),
    commandFeedbackRef = React.useRef(null),
    formId = React.useId();
  const guardId = 'calendar-range-' + formId;
  const leaseRef = React.useRef(null),
    busyRef = React.useRef(false),
    unconfirmedRef = React.useRef(false),
    mounted = React.useRef(true);
  function releaseBestEffort(ref) {
    if (!ref) return;
    APSResourceAPI.forNamespace('calendar')
      .preview(K.path + '/range/release', { input: { preview_ref: ref } })
      .then(
        () => {
          if (leaseRef.current === ref) leaseRef.current = null;
        },
        () => {},
      );
  }
  function releaseActiveLease() {
    if (!leaseRef.current) return;
    const ref = leaseRef.current;
    leaseRef.current = null;
    releaseBestEffort(ref);
  }
  function releaseLiveLease(ref) {
    if (!ref) return;
    APSResourceAPI.forNamespace('calendar')
      .preview(K.path + '/range/release', { input: { preview_ref: ref } })
      .then(
        () => {
          if (leaseRef.current === ref) leaseRef.current = null;
        },
        (problem) => {
          if (mounted.current && leaseRef.current === ref) setError(problem);
        },
      );
  }
  // 预览能不能确认由预检会话回答（规则见 preview-session.js）：确认被拒、重检被服务端明确否决都撤下预览；
  // 预览名额已满（preview_capacity）是 503，不撤。服务端租约的登记、替换与释放由本窗处理（见 preview() 与 back()）。
  const previewSession = usePublishedPreview({
    intent: command,
    guardOwner: guardId,
    getSubject: () => dialogIdentity.current,
    onStale: (next) => releaseBestEffort(next.data.preview_ref),
    tokenOf: (next) => next.data.write_context.write_token,
  });
  const result = previewSession.value,
    loading = previewSession.loading;
  const shownError = error || previewSession.error;
  const done = command.phase === 'done',
    readingOrWriting = command.busy || command.refreshing || loading,
    closeLocked = readingOrWriting || settlement.loading,
    disabled = readingOrWriting || done,
    editLocked = disabled || command.unconfirmed;
  busyRef.current = Boolean(command.busy);
  unconfirmedRef.current = Boolean(command.unconfirmed);
  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      if (leaseRef.current && !busyRef.current && !unconfirmedRef.current) releaseActiveLease();
    };
  }, []);
  const original = React.useRef({ range, value, replaceNote });
  const rangeChanged =
    range.start_date !== original.current.range.start_date ||
    range.end_date !== original.current.range.end_date ||
    range.scope !== original.current.range.scope ||
    range.operation !== original.current.range.operation;
  const draftDirty =
    rangeChanged ||
    replaceNote !== original.current.replaceNote ||
    (range.operation === 'upsert' && !K.sameDraft(value, original.current.value));
  // 离开提醒只看用户填写的范围与设置、在途和未决的提交；只读的预览变更不算草稿，关窗时照样释放它的租约。
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: !done && (command.busy || Boolean(command.unconfirmed) || draftDirty),
    message: '批量日历维护有尚未保存的范围设置或待核对提交。',
  });
  async function close(detail) {
    if (closeLocked) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    mounted.current = false;
    previewSession.cancel();
    if (!done) releaseActiveLease();
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  useFormErrorReveal({ error: [error, previewSession.error], scopeRef: formRef, feedbackRef: previewErrorRef });
  useFormErrorReveal({ error: command.error, scopeRef: formRef, feedbackRef: commandFeedbackRef });
  React.useEffect(() => {
    if (done) leaseRef.current = null;
  }, [done]);
  // 租约规则：确认收到明确未提交（含字段 422）时服务端已释放这份预览的租约（calendar_range_confirm），它不能再确认。
  // 预检会话只按票撤下明确终拒的那份；字段错误、约束冲突不算终拒，但租约同样结束了，所以这里对明确未提交一律撤下。
  const leaseEnded = command.phase === 'rejected' && command.error.confirmedUncommitted;
  React.useEffect(() => {
    if (leaseEnded) {
      leaseRef.current = null;
      previewSession.clear();
    }
  }, [leaseEnded, previewSession.clear]);
  const reason = !result
    ? '请先点「预检变更」查看全部命中日期。'
    : !result.data.counts.selected
      ? '当前范围没有命中日期。'
      : '';
  async function preview(event) {
    if (event) event.preventDefault();
    if (disabled) return;
    let fields;
    try {
      dateRange(range);
      fields = range.operation === 'delete' ? {} : K.input(value);
      if (!replaceNote) delete fields.note;
    } catch (problem) {
      setError(problem);
      return;
    }
    let sentPreviewRef = null;
    await previewSession.run(
      () => {
        setError(null);
        const previousPreviewRef = leaseRef.current;
        sentPreviewRef = previousPreviewRef;
        const body = {
          input: { ...range, fields },
          ...(previousPreviewRef ? { replace_preview_ref: previousPreviewRef } : {}),
        };
        return APSResourceAPI.forNamespace('calendar').preview(K.path + '/range/preview', body);
      },
      {
        // 读取期间，「返回修改范围」释放旧租约失败（releaseLiveLease）仍会写本地错误；这份预览已凭旧租约替换原槽，那条错误作废，发布时再清。
        onCommit: (next) => {
          leaseRef.current = next.data.preview_ref;
          setError(null);
          setPage(1);
        },
        // 带着旧租约重检却没拿到结果（超时、500 等）：服务端可能已替换并释放旧租约，旧预览不能再确认；有未决提交时留着它供重放。
        // 服务端明确拒绝（预检会话已撤下预览）或名额已满（503，已显示的预览不撤）都发生在替换之前，旧租约仍有效：
        // 留着租约编号，下次预览凭它替换原槽，关窗时释放。
        onError: (problem) => {
          if (problem.confirmedUncommitted || problem.code === 'preview_capacity') return;
          if (!sentPreviewRef) return;
          if (leaseRef.current === sentPreviewRef) leaseRef.current = null;
          if (!command.isUnconfirmed()) {
            previewSession.clear();
            setError(problem);
          }
        },
      },
    );
  }
  // 显式「返回修改范围」：有未决提交时先确认离开再放弃原键，然后撤下预览并释放它的服务端租约。
  async function back() {
    if (disabled) return;
    if (command.unconfirmed && !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return;
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    const activeRef = leaseRef.current;
    previewSession.clear();
    setError(null);
    releaseLiveLease(activeRef);
  }
  // 开始日期、结束日期与「当前整月」都是改日期：改完就结束本次表单错误和上一次预检的错误。
  function changeDates(patch) {
    setRange({ ...range, ...patch });
    setError(null);
    previewSession.clearError();
  }
  function replayRange() {
    if (disabled) return;
    setError(null);
    previewSession.clearError();
    return command.replay();
  }
  function confirmRange() {
    if (command.unconfirmed || disabled || Boolean(reason)) return;
    setError(null);
    previewSession.clearError();
    return command.submit('calendar', 'confirm', result.data.preview_ref, result.data.write_context, {
      preview_ref: result.data.preview_ref,
    });
  }
  return (
    <div className={'calendar-range-dialog' + (result ? ' is-preview' : '')}>
      <Modal
        title="批量维护工作日历"
        icon="calendar-days"
        onClose={close}
        guardOwner={guardOwner}
        locked={closeLocked}
        footer={
          <>
            <Button disabled={closeLocked} onClick={close}>
              {done ? '关闭' : '取消'}
            </Button>
            {!done && result && (
              <Button disabled={disabled} onClick={back}>
                返回修改范围
              </Button>
            )}
            {!done && result && (
              <Button icon="refresh-cw" disabled={disabled} busy={loading} onClick={preview}>
                重新预检
              </Button>
            )}
            {!done && (
              <CommandAction pending={command.unconfirmed} busy={command.busy} locked={disabled} onReplay={replayRange}>
                {result ? (
                  <Button
                    icon="check"
                    className="btn primary"
                    busy={command.busy}
                    disabled={disabled}
                    reason={reason}
                    onClick={confirmRange}
                  >
                    确认全部 {result.data.counts.selected} 天
                  </Button>
                ) : (
                  <Button
                    type="submit"
                    form={formId}
                    icon="list-checks"
                    className="btn primary"
                    busy={loading}
                    disabled={disabled}
                  >
                    {command.revoked ? '重新预检' : '预检变更'}
                  </Button>
                )}
              </CommandAction>
            )}
          </>
        }
      >
        <form
          id={formId}
          ref={formRef}
          className="modal-b form scroll"
          onSubmit={(event) => {
            event.preventDefault();
            if (command.unconfirmed) return;
            preview();
          }}
          noValidate
        >
          {!result && (
            <>
              <div className="fgrid">
                <Field label="开始日期" path="start_date" error={shownError} required>
                  <input
                    id={formId + '-from'}
                    type="date"
                    value={range.start_date}
                    disabled={editLocked}
                    onChange={(event) => changeDates({ start_date: event.target.value })}
                  />
                </Field>
                <Field label="结束日期" path="end_date" error={shownError} required>
                  <input
                    id={formId + '-to'}
                    type="date"
                    value={range.end_date}
                    disabled={editLocked}
                    onChange={(event) => changeDates({ end_date: event.target.value })}
                  />
                </Field>
              </div>
              <Button disabled={editLocked} icon="calendar-days" onClick={() => changeDates(fullMonth)}>
                当前整月
              </Button>
              <Segment
                label="应用到"
                value={range.scope}
                disabled={editLocked}
                options={[
                  ['all', '范围内每天'],
                  ['weekday', '仅周一至周五'],
                  ['weekend', '仅周六、周日'],
                ]}
                onChange={(scope) => setRange({ ...range, scope })}
              />
              <Segment
                label="维护方式"
                value={range.operation}
                disabled={editLocked}
                options={[
                  ['upsert', '设置日历'],
                  ['delete', '清除单独设置，恢复默认'],
                ]}
                onChange={(operation) => {
                  setRange({ ...range, operation });
                  setError(null);
                  previewSession.clearError();
                  command.clearRejection();
                }}
              />
              {range.operation === 'upsert' ? (
                <>
                  <label style={{ display: 'flex', alignItems: 'center', gap: 8, margin: '12px 0' }}>
                    <input
                      type="checkbox"
                      checked={replaceNote}
                      disabled={editLocked}
                      onChange={(event) => setReplaceNote(event.target.checked)}
                    />
                    同时替换备注（留空即清除）
                  </label>
                  <Fields
                    value={value}
                    error={shownError || command.error}
                    onChange={(next) => {
                      setValue(next);
                      setError(null);
                      previewSession.clearError();
                      command.clearRejection();
                    }}
                    disabled={editLocked}
                    noteEnabled={replaceNote}
                    restNote="所选日期将清除工作时段，普通件和急件都不可排。"
                  />
                </>
              ) : (
                <p>清除范围内命中日期的单独设置，恢复默认规则。{WorkbenchTerms.personal_calendar}和班次不变。</p>
              )}
            </>
          )}
          {loading && <p role="status">正在读取全部命中日期并计算变更前后配置…</p>}
          {result && <RangePreview result={result} page={page} setPage={setPage} onBack={back} disabled={disabled} />}
          <ErrorBox
            ref={previewErrorRef}
            error={shownError}
            excludePaths={
              result ? [] : ['start_date', 'end_date'].concat(range.operation === 'upsert' ? fieldPaths(value) : [])
            }
          />
          <Issues issues={result ? result.warnings : undefined} />
          <div ref={commandFeedbackRef}>
            <Feedback
              command={command}
              excludePaths={result || shownError ? [] : range.operation === 'upsert' ? fieldPaths(value) : []}
              settlement={settlement}
            />
          </div>
          {done && <SavedResult settlement={settlement} subject="工作日历" />}
        </form>
      </Modal>
    </div>
  );
}

export { CalendarRangeDialog };
export default CalendarRangeDialog;
