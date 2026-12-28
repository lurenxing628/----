import K from './CalendarContract.js';
import { Fields, fieldPaths, Policy, Segment } from './CalendarFields.jsx';
import { Button, EmptyState, ErrorBox, Field, Modal, Pager, useFormErrorReveal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import APSResourceAPI from './resource-api.js';
import { dateRange, monthRange } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { SavedResult } from './shared/ui/SavedResult.jsx';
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
  const previewSession = usePublishedPreview({
    intent: command,
    getSubject: () => dialogIdentity.current,
    previewRefOf: (next) => next.data.preview_ref,
    withdrawOnAnyFailure: true,
  });
  const result = previewSession.value,
    loading = previewSession.loading;
  const shownError = error || previewSession.error;
  const done = command.phase === 'done',
    readingOrWriting = command.busy || command.refreshing || loading,
    closeLocked = readingOrWriting || settlement.loading,
    disabled = readingOrWriting || done,
    editLocked = disabled;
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
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: !done && (command.busy || draftDirty),
    message: '批量日历维护有尚未保存的范围设置。',
  });
  async function close(detail) {
    if (closeLocked) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    previewSession.cancel();
    onClose();
  }
  useFormErrorReveal({ error: [error, previewSession.error], scopeRef: formRef, feedbackRef: previewErrorRef });
  useFormErrorReveal({ error: command.error, scopeRef: formRef, feedbackRef: commandFeedbackRef });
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
    await previewSession.run(
      (signal) => {
        setError(null);
        return APSResourceAPI.forNamespace('calendar').preview(
          K.path + '/range/preview',
          { input: { ...range, fields } },
          signal,
        );
      },
      {
        onCommit: () => {
          setError(null);
          setPage(1);
        },
      },
    );
  }
  function back() {
    if (disabled) return;
    if (!command.reset()) return;
    previewSession.clear();
    setError(null);
  }
  // 开始日期、结束日期与「当前整月」都是改日期：改完就结束本次表单错误和上一次预检的错误。
  function changeDates(patch) {
    setRange({ ...range, ...patch });
    setError(null);
    previewSession.clearError();
  }
  function confirmRange() {
    if (disabled || Boolean(reason)) return;
    setError(null);
    previewSession.clearError();
    return command.submit('calendar', 'confirm', result.data.preview_ref, {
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
            {!done &&
              (result ? (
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
              ))}
          </>
        }
      >
        <form
          id={formId}
          ref={formRef}
          className="modal-b form scroll"
          onSubmit={(event) => {
            event.preventDefault();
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
