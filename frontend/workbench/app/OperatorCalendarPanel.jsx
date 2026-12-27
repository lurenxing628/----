import { isZeroSchedulableWorkday, sameWorkdaySchedule, zeroHoursNote } from './CalendarContract.js';
import O from './OperatorCalendarContract.js';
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
import APSResourceAPI from './resource-api.js';
import C from './resource-contract.js';
import {
  failure,
  monthRange,
  reconcileDraft,
  reconcileNotice,
  sameTrimText,
  thisMonth,
} from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { useQuery } from './shared/session/query.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { useWriteSettlement } from './shared/session/write-settlement.js';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkPeriodFields from './WorkPeriodFields.jsx';

function sameOperatorDraft(a, b) {
  if (a === b) return true;
  if (!a || !b) return false;
  return a.explicit === b.explicit && sameWorkdaySchedule(a, b) && sameTrimText(a.note, b.note);
}

function Segment({ label, value, options, disabled, onChange }) {
  return (
    <div className="rm-format">
      <span className="seclabel">{label}</span>
      <div className="seg" role="group" aria-label={label}>
        {options.map(([key, text]) => (
          <button
            key={key}
            type="button"
            disabled={disabled}
            aria-pressed={value === key}
            onClick={() => onChange(key)}
          >
            {text}
          </button>
        ))}
      </div>
    </div>
  );
}
const PATH = (ref) => 'entities/operator/' + ref + '/calendar';
// DayFields 就地显示错误的输入项：休息时只有备注；隐藏的工作时段、效率上的错误由底部的错误区显示。
const dayFieldPaths = (draft) =>
  draft.type === 'rest' ? ['fields.note'] : ['fields.periods', 'fields.eff', 'fields.note'];
// 单日编辑与范围设置共用的一组日历项：上班 / 休息、工作时段、效率、备注与两项许可；切换上班 / 休息保留工作时段草稿。
// 休息时工作时段、效率、两项许可都不显示（休息不保存效率），切回上班再出现。
function DayFields({ label, draft, setDraft, disabled, error, noteDisabled = false }) {
  const rest = draft.type === 'rest';
  // 上班但没有工作时段或两类许可都不允许：能保存，但排产按 0 工时不排这个人，与全局日历同一句提醒。
  const zeroHours = isZeroSchedulableWorkday(draft);
  return (
    <>
      <Segment
        label={label}
        value={draft.type}
        disabled={disabled}
        options={[
          ['work', '工作日'],
          ['rest', '休息日'],
        ]}
        onChange={(type) => setDraft({ ...draft, type })}
      />
      {!rest && (
        <WorkPeriodFields
          value={draft.periods}
          path="fields.periods"
          error={error}
          disabled={disabled}
          onChange={(periods) => setDraft({ ...draft, periods })}
        />
      )}
      <Issues issues={zeroHours ? [zeroHoursNote] : []} />
      <div className="fgrid">
        {!rest && (
          <Field label="效率（%）" path="fields.eff" error={error} required>
            <input
              type="number"
              min="0"
              max="200"
              step="any"
              data-wb-step="5"
              value={draft.eff}
              disabled={disabled}
              onChange={(event) => setDraft({ ...draft, eff: event.target.value })}
            />
          </Field>
        )}
        <Field label="备注" path="fields.note" error={error}>
          <input
            type="text"
            value={draft.note}
            disabled={disabled || noteDisabled}
            onChange={(event) => setDraft({ ...draft, note: event.target.value })}
          />
        </Field>
      </div>
      {!rest && (
        <div className="fgrid">
          <Segment
            label="允许普通件排产"
            value={draft.allowNormal}
            disabled={disabled}
            options={[
              ['yes', '是'],
              ['no', '否'],
            ]}
            onChange={(allowNormal) => setDraft({ ...draft, allowNormal })}
          />
          <Segment
            label="允许急件排产"
            value={draft.allowUrgent}
            disabled={disabled}
            options={[
              ['yes', '是'],
              ['no', '否'],
            ]}
            onChange={(allowUrgent) => setDraft({ ...draft, allowUrgent })}
          />
        </div>
      )}
      {rest && <p className="iohint">休息日不排产，工时按 0 计。</p>}
    </>
  );
}
function DayEditor({
  day,
  draft,
  setDraft,
  disabled,
  actionDisabled,
  commandBusy,
  unconfirmed,
  onReplay,
  error,
  onSave,
  onClear,
  saveReason,
  clearReason,
  clearing,
  onClearing,
}) {
  // 清除单独设置与全局日历同一套两步：先点「清除单独设置」，再点「确认清除，恢复默认」才真正提交。
  if (clearing)
    return (
      <div className="iopane on">
        <div className="chead">
          <h3 style={{ margin: 0 }}>{day.date} · 清除单独设置</h3>
        </div>
        <p>
          将清除 <b>{day.date}</b> 的单独设置，这一天恢复按班次轮换或全局工作日历排产。
        </p>
        <div className="wb-actions" style={{ marginTop: 12 }}>
          <Button disabled={disabled} onClick={() => onClearing(false)}>
            返回编辑
          </Button>
          <CommandAction pending={unconfirmed} busy={commandBusy} locked={actionDisabled} onReplay={onReplay}>
            <Button
              busy={commandBusy}
              icon="trash-2"
              className="btn danger"
              disabled={disabled}
              reason={clearReason}
              onClick={onClear}
            >
              确认清除，恢复默认
            </Button>
          </CommandAction>
        </div>
      </div>
    );
  return (
    <div className="iopane on">
      <div className="chead">
        <h3 style={{ margin: 0 }}>
          {day.date} · {day.explicit ? '已单独设置' : '未单独设置'}
        </h3>
      </div>
      <DayFields label="这一天" draft={draft} setDraft={setDraft} disabled={disabled} error={error} />
      <div className="wb-actions" style={{ marginTop: 12 }}>
        <CommandAction pending={unconfirmed} busy={commandBusy} locked={actionDisabled} onReplay={onReplay}>
          <Button
            busy={commandBusy}
            icon="save"
            className="btn primary"
            disabled={disabled}
            reason={saveReason}
            onClick={onSave}
          >
            保存这一天
          </Button>
        </CommandAction>
        {day.explicit && (
          <Button
            icon="minus"
            disabled={disabled}
            reason={clearReason}
            reasonDisplay={clearReason === saveReason ? 'tooltip' : 'inline'}
            onClick={() => onClearing(true)}
          >
            清除单独设置
          </Button>
        )}
      </div>
    </div>
  );
}
const SCOPES = [
  ['all', '范围内每天'],
  ['weekday', '仅周一至周五'],
  ['weekend', '仅周六、周日'],
];
const OPERATIONS = [
  ['upsert', '设置这些日期'],
  ['delete', '清除单独设置，恢复默认'],
];
const PAGE_SIZE = 10;
// 一次范围维护的表单：日期、应用到、维护方式与是否替换备注随时可填；draft 是“设置这些日期”用的一份日历项
// （默认上班、带默认工作时段、允许排普通件和急件），只能由目标月份一次成功的月读初始化，没读到时为 null，这时只能清除。
const rangeDraftOf = (monthData) => O.draftOf({ explicit: false, default_periods: monthData.days[0].default_periods });
function rangeFormOf(month, monthData) {
  return {
    range: { ...monthRange(month), scope: 'all', operation: 'upsert' },
    draft: monthData ? rangeDraftOf(monthData) : null,
    replaceNote: false,
  };
}
const sameRangeForm = (a, b) =>
  ['start_date', 'end_date', 'scope', 'operation'].every((key) => a.range[key] === b.range[key]) &&
  a.replaceNote === b.replaceNote &&
  sameOperatorDraft(a.draft, b.draft);
// 范围预检逐日列出命中的日期：原来怎样、确认后怎样；确认作用于全部命中日期，含其他分页。
function RangeDays({ data, page, setPage }) {
  const { selected, changed } = data.counts;
  if (!selected)
    return (
      <p role="status">
        {data.range.operation === 'delete'
          ? '这段时间里没有单独设置过的日期，不需要清除。'
          : '这段时间里没有符合「应用到」的日期。'}
      </p>
    );
  return (
    <>
      <p role="status">
        命中 {selected} 天，其中要改动 {changed} 天
        {changed < selected ? '，其余 ' + (selected - changed) + ' 天已经是这样设置' : ''}。
      </p>
      <Pager
        page={{ number: page, pages: Math.ceil(selected / PAGE_SIZE), total: selected, size: PAGE_SIZE }}
        sizes={[PAGE_SIZE]}
        unit="天"
        label="范围预检结果"
        onPage={setPage}
        showPageSelect
      />
      <div className="card-scroll wb-table-shell wb-table-frame">
        <table className="tbl wb-table">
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
            {data.days.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE).map((day) => (
              <tr key={day.date}>
                <td className="wb-col-key">
                  <b>{day.date}</b>
                  <div className="muted">{O.results[day.result]}</div>
                </td>
                <td>{O.dayText(day.before)}</td>
                <td>{day.after ? O.dayText(day.after) : O.defaultText}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}
function RangeEditor({
  form,
  setForm,
  disabled,
  previewDisabled,
  previewReason,
  actionDisabled,
  commandBusy,
  unconfirmed,
  onReplay,
  error,
  preview,
  page,
  setPage,
  onPreview,
  onConfirm,
  reason,
  busy,
}) {
  const { range } = form,
    upsert = range.operation === 'upsert',
    data = preview && preview.data;
  const setRange = (patch) => setForm({ ...form, range: { ...range, ...patch } });
  return (
    <div className="iopane on">
      <div className="chead">
        <h3 style={{ margin: 0 }}>按日期范围维护</h3>
      </div>
      <p className="iohint">
        设置：范围里选中的每一天都按下面的安排单独设置，原来没有单独设置的日期也一起新增。
        清除：只清掉范围里单独设置过的日期，这些日期恢复按班次轮换或全局工作日历排产。文件导入不会删除任何日期，导错了就从这里批量清掉。
      </p>
      <div className="fgrid">
        <Field label="开始日期" path="start_date" error={error} required>
          <input
            type="date"
            value={range.start_date}
            disabled={disabled}
            onChange={(event) => setRange({ start_date: event.target.value })}
          />
        </Field>
        <Field label="结束日期" path="end_date" error={error} required>
          <input
            type="date"
            value={range.end_date}
            disabled={disabled}
            onChange={(event) => setRange({ end_date: event.target.value })}
          />
        </Field>
      </div>
      <Segment
        label="应用到"
        value={range.scope}
        disabled={disabled}
        options={SCOPES}
        onChange={(scope) => setRange({ scope })}
      />
      <Segment
        label="维护方式"
        value={range.operation}
        disabled={disabled}
        options={OPERATIONS}
        onChange={(operation) => setRange({ operation })}
      />
      {upsert && form.draft && (
        <>
          <DayFields
            label="这些日期"
            draft={form.draft}
            setDraft={(draft) => setForm({ ...form, draft })}
            disabled={disabled}
            error={error}
            noteDisabled={!form.replaceNote}
          />
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, margin: '12px 0' }}>
            <input
              type="checkbox"
              checked={form.replaceNote}
              disabled={disabled}
              onChange={(event) => setForm({ ...form, replaceNote: event.target.checked })}
            />
            同时替换备注（留空即清除；不勾选时每天保留原来的备注）
          </label>
        </>
      )}
      <div className="wb-actions" style={{ marginTop: 12 }}>
        <Button icon="list-checks" disabled={previewDisabled} reason={previewReason} busy={busy} onClick={onPreview}>
          {upsert ? '预检变更' : '预检清除'}
        </Button>
        <CommandAction pending={unconfirmed} busy={commandBusy} locked={actionDisabled} onReplay={onReplay}>
          {data && (
            <Button
              busy={commandBusy}
              icon={data.range.operation === 'upsert' ? 'check' : 'trash-2'}
              className={data.range.operation === 'upsert' ? 'btn primary' : 'btn danger'}
              disabled={disabled}
              reason={reason}
              onClick={onConfirm}
            >
              {(data.range.operation === 'upsert' ? '确认设置 ' : '确认清除 ') + data.counts.changed + ' 天'}
            </Button>
          )}
        </CommandAction>
      </div>
      {data && <RangeDays data={data} page={page} setPage={setPage} />}
    </div>
  );
}
// reloadList：宿主重读人员列表的入口；这里按每次确收的回执重读本月和宿主列表（写后读结算），读到后复位命令解锁继续维护并保留轻量已结算提示。
function OperatorCalendarPanel({
  entity,
  command,
  onClose,
  reloadList,
  listError,
  summaryError,
  Feedback,
  externalRevision = 0,
}) {
  const api = APSResourceAPI.forNamespace('resources');
  const ref = entity.ref;
  const lifecycle = useSubjectLifecycle(ref);
  const [month, setMonth] = React.useState(thisMonth);
  const [editBase, setEditBase] = React.useState(null);
  const [selected, setSelected] = React.useState(null),
    [draft, setDraft] = React.useState(null);
  const [mode, setMode] = React.useState('day');
  // 范围表单与它重置时的样子：两者不同才算有未保存的范围修改；只读的范围预检不算。
  const [rangeEdit, setRangeEdit] = React.useState(() => {
    const form = rangeFormOf(month, null);
    return { form, base: form };
  });
  const [page, setPage] = React.useState(1);
  const [error, setError] = React.useState(null),
    [clearing, setClearing] = React.useState(false),
    [settledNotice, setSettledNotice] = React.useState(null);
  const lastResult = React.useRef(null),
    lastSubmitScopeRef = React.useRef('month'),
    bodyRef = React.useRef(null),
    localErrorRef = React.useRef(null),
    feedbackRef = React.useRef(null);
  const guardId = 'operator-calendar-' + React.useId();
  // 范围设置与清除凭范围预检签的确认票；单日保存、清除凭月票。同一命令会话里，只有确认送出的正是这份范围预检的票被拒才撤下它；
  // 重检被服务端明确否决（含人员 404、带字段的 422）也撤下（规则见 preview-session.js）。
  const rangePreviewSession = usePublishedPreview({
    intent: command,
    guardOwner: guardId,
    getSubject: () => (mode === 'range' ? ref : null),
    tokenOf: (value) => value.data.write_context.write_token,
  });
  const preview = rangePreviewSession.value,
    busy = rangePreviewSession.loading;
  const done = command.phase === 'done',
    completedReceipt = done ? command.result.receipt_ref : null;
  // 刷新本月时保留上一次读到的月历，不把整块清空闪烁；写入仍只认最新读到的 data。
  // 翻月时标题已经指向新月，旧月网格不能继续显示在新标题下：展示保留键是年月。
  const request = useQuery(
    (signal) => api.query(PATH(ref) + '/month', month, signal),
    [ref, month.year, month.month, externalRevision],
    { keep: month.year + '-' + month.month },
  );
  const settlement = useWriteSettlement(completedReceipt, {
    read: () => Promise.all([request.reloadAndWait(), reloadList()]),
    onSettled([monthResult]) {
      const freshMonth = monthResult.data;
      const action = command.intent.action;
      const receipt = command.result;
      const refreshedDay = selected ? freshMonth.days.find((day) => day.date === selected) : null;
      if (action === 'calendar_range') {
        rangePreviewSession.clear();
        resetRange(month, freshMonth);
      } else {
        setClearing(false);
      }
      if (refreshedDay) {
        setEditBase(refreshedDay);
        setDraft({ ...O.draftOf(refreshedDay), date: refreshedDay.date });
      }
      const message =
        receipt.result === 'unchanged'
          ? '内容没有变化，已确认。已刷新，显示最新' + WorkbenchTerms.personal_calendar + '。'
          : (action === 'calendar_delete' ? '已清除单独设置。' : '已保存。') +
            '已刷新，显示最新' +
            WorkbenchTerms.personal_calendar +
            '。';
      setSettledNotice({ message, warnings: receipt.warnings });
      setError(null);
      command.reset();
    },
  });
  // 个人日历每次开窗自己读月，写入依据持有者留在窗内：单日保存与清除凭当前月读的月票，月票被判过期后要读到新的月读才恢复。
  const basis = useWriteBasis(command.ledger, request.result);
  const result = basis.current,
    data = result && result.data;
  React.useLayoutEffect(() => {
    if (!done && isEntityNotFound(request.error)) lifecycle.retire();
  }, [done, request.error, lifecycle.retire]);
  // 范围表单还没有设置项时，等目标月份读到（首次读取、刷新本月或翻月后读到新月）再按这次月读初始化；已有的设置项不动。
  React.useLayoutEffect(() => {
    if (!data) return;
    setRangeEdit((edit) => {
      if (edit.form.draft) return edit;
      const draft = rangeDraftOf(data);
      return { form: { ...edit.form, draft }, base: { ...edit.base, draft } };
    });
  }, [data]);
  if (result) lastResult.current = result;
  const previous = lastResult.current && lastResult.current.data;
  const baseline =
    data || (previous && previous.year === month.year && previous.month === month.month ? previous : null);
  const shown = request.shown && request.shown.data;
  const editorData = data || (done ? baseline : null);
  const disabled = command.busy || done || request.loading || busy,
    editLocked = disabled || Boolean(command.unconfirmed) || lifecycle.inactive;
  // 刷新开始或失败时 data 会暂时为空，但不能因此把尚未保存的草稿判成 clean。
  // baseline 保留草稿身份、dirty guard 和完成态展示；保存仍只使用最新的 data。
  const current = baseline && selected ? baseline.days.find((day) => day.date === selected) : null;
  const currentDraft = React.useMemo(() => (current ? O.draftOf(current) : null), [current]);
  const baseSource = editBase || current;
  const baseDraft = React.useMemo(
    () => (!done && baseSource ? (baseSource === current ? currentDraft : O.draftOf(baseSource)) : null),
    [done, baseSource, current, currentDraft],
  );
  const staleDraft = Boolean(
    baseDraft &&
      editBase &&
      editBase !== current &&
      (current.calendar_ref !== editBase.calendar_ref ||
        Boolean(current.explicit) !== Boolean(editBase.explicit) ||
        !sameOperatorDraft(currentDraft, baseDraft)),
  );
  const dayDirty =
    !!baseDraft && mode === 'day' && !!draft && draft.date === current.date && !sameOperatorDraft(draft, baseDraft);
  // 范围草稿只看改过的范围表单：范围预检是只读的核对结果，不算草稿。
  const draftDirty = dayDirty || (mode === 'range' && !sameRangeForm(rangeEdit.form, rangeEdit.base));
  const dirty = lifecycle.guardDirty(draftDirty, { done, busy: command.busy, unconfirmed: command.unconfirmed });
  const owner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty,
    message: WorkbenchTerms.personal_calendar + '有尚未保存的修改或待核对提交。',
  });
  const monthStale = Boolean(data && !basis.usable(data.write_context.write_token));
  // 每读到一次新的月读：上一笔单日提交被判过期的反馈随之撤下（新月读自带可用的月票）；这一天的草稿已过时则保留反馈，等用户采用。
  // 只随月读身份触发，提交被拒的那一拍不会把刚收到的反馈清掉。
  React.useLayoutEffect(() => {
    if (result && !staleDraft && command.stale && lastSubmitScopeRef.current === 'month')
      command.clearRejection({ includeStale: true });
  }, [result]);
  // 关窗入口在提交与写后重读进行中都锁住；重读读回失败或待刷新时可以关窗（整月连续维护，结算不向父页补交提示）。
  async function close(detail) {
    if (command.busy || settlement.loading) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === owner) &&
      !(await WorkbenchGuards.confirmLeave({ owner }))
    )
      return;
    rangePreviewSession.cancel();
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  async function confirmDraftTransition() {
    if (disabled || lifecycle.inactive) return false;
    return WorkbenchGuards.confirmLeave({ owner });
  }
  async function openDay(day) {
    if (disabled || lifecycle.inactive) return;
    if (mode === 'day' && day.date === selected) return;
    if (!(await confirmDraftTransition())) return;
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    setSettledNotice(null);
    setError(null);
    setMode('day');
    setClearing(false);
    setSelected(day.date);
    setEditBase(day);
    setDraft({ ...O.draftOf(day), date: day.date });
  }
  async function changeMonth(next) {
    if (!next || !(await confirmDraftTransition())) return;
    rangePreviewSession.clear();
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    setSettledNotice(null);
    setError(null);
    setClearing(false);
    setSelected(null);
    setEditBase(null);
    setDraft(null);
    setMonth(next);
    resetRange(next, null);
  }
  function updateDraft(next) {
    setSettledNotice(null);
    setDraft(next);
    setError(null);
    command.clearRejection();
  }
  function resetRange(target, monthData) {
    const form = rangeFormOf(target, monthData);
    setRangeEdit({ form, base: form });
  }
  function updateRange(form) {
    setSettledNotice(null);
    setRangeEdit((value) => ({ ...value, form }));
    rangePreviewSession.clear();
    setError(null);
    command.clearRejection();
  }
  async function toggleMode() {
    const abandonDraft = dirty;
    if (!(await confirmDraftTransition())) return;
    rangePreviewSession.clear();
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    // Only a confirmed dirty transition abandons the day draft. Keep the established clean-mode round trip, but clear
    // a discarded draft's identity as well as its fields so returning from range mode cannot register it dirty again.
    // Entering range mode starts a fresh range form on this month; its setting waits for this month's successful read.
    if (mode === 'day') resetRange(month, data);
    setSettledNotice(null);
    setMode((value) => (value === 'range' ? 'day' : 'range'));
    if (abandonDraft) {
      setSelected(null);
      setEditBase(null);
      setDraft(null);
    }
    setClearing(false);
    setError(null);
  }
  // 单日保存与清除凭月读签的写入上下文；按范围设置或清除只凭范围预检签的写入上下文，月读不签这项能力。
  const missingMonth = !data ? '请先读取这个月的个人日历。' : '';
  function replayCommand() {
    if (disabled || !command.unconfirmed) return;
    setSettledNotice(null);
    setError(null);
    rangePreviewSession.clearError();
    return command.replay();
  }
  function save() {
    if (command.unconfirmed || disabled || lifecycle.inactive || !data || !current || staleDraft || monthStale) return;
    setSettledNotice(null);
    try {
      const fields = O.input(draft, editBase || current);
      setError(null);
      rangePreviewSession.clearError();
      lastSubmitScopeRef.current = 'month';
      command.submit('operator', 'calendar_upsert', ref, data.write_context, { date: current.date, fields });
    } catch (problem) {
      setError(problem);
    }
  }
  function clearDay() {
    if (
      command.unconfirmed ||
      disabled ||
      lifecycle.inactive ||
      !data ||
      !current ||
      !current.explicit ||
      !clearing ||
      staleDraft ||
      monthStale
    )
      return;
    setSettledNotice(null);
    setError(null);
    rangePreviewSession.clearError();
    lastSubmitScopeRef.current = 'month';
    command.submit('operator', 'calendar_delete', ref, data.write_context, { date: current.date });
  }
  async function previewRange() {
    if (disabled || lifecycle.inactive || rangeSettingReason) return;
    setSettledNotice(null);
    let input;
    try {
      input = O.rangeInput(rangeEdit.form);
    } catch (problem) {
      setError(problem);
      return;
    }
    await rangePreviewSession.run(
      (signal) => {
        setError(null);
        return api.preview(PATH(ref) + '/range-preview', { input }, signal);
      },
      {
        onCommit: () => setPage(1),
        // 人员 404 是服务端明确拒绝：预检会话已撤下旧范围预检并保留这次错误，这里只退役人员。
        onError: (problem) => {
          if (isEntityNotFound(problem)) lifecycle.retire();
        },
      },
    );
  }
  // 确认送的是预检回显的这次范围操作，凭这份预检签的票；写锁内按同一份操作重算逐日结果并核对。
  function confirmRange() {
    if (command.unconfirmed || disabled || lifecycle.inactive || !preview || !preview.data.counts.changed) return;
    setSettledNotice(null);
    setError(null);
    rangePreviewSession.clearError();
    lastSubmitScopeRef.current = 'range';
    command.submit('operator', 'calendar_range', ref, preview.data.write_context, preview.data.range);
  }
  async function acceptStaleDraft() {
    if (command.busy || request.loading || lifecycle.inactive) return;
    if (command.unconfirmed) {
      if (!(await WorkbenchGuards.confirmLeave({ owner }))) return;
      command.abandon();
    } else if (lastSubmitScopeRef.current === 'month') {
      command.reset();
    } else {
      command.clearRejection();
    }
    setSettledNotice(null);
    const previous = baseDraft || O.draftOf(baseSource),
      fresh = currentDraft;
    if (clearing) {
      setClearing(false);
      setDraft({ ...fresh, date: current.date });
      setEditBase(current);
      if (!current.explicit) {
        setError(failure('该日单独设置已在最新资料中清除，已对齐最新状态。'));
      } else if (!sameOperatorDraft(fresh, previous)) {
        setError(failure('其他页面刚修改了这一天的配置，已先按最新配置对齐，请核对后再操作。'));
      } else {
        setError(null);
      }
      return;
    }
    const explicitChanged = fresh.explicit !== previous.explicit;
    const typeChanged = draft.type !== previous.type || fresh.type !== previous.type;
    const specs = explicitChanged
      ? [
          {
            keys: ['explicit', 'type', 'periods', 'eff', 'allowNormal', 'allowUrgent', 'note'],
            label: '个人单独设置与工作日安排',
            same: sameOperatorDraft,
          },
        ]
      : typeChanged
        ? [
            {
              keys: ['type', 'periods', 'eff', 'allowNormal', 'allowUrgent'],
              label: '工作日安排与默认时段',
              same: sameWorkdaySchedule,
            },
            { key: 'note', label: '备注', kind: 'trim' },
          ]
        : [
            ...(fresh.type === 'work'
              ? [
                  { key: 'periods', label: '工作时段', kind: 'periods' },
                  { key: 'eff', label: '效率', kind: 'number' },
                  { key: 'allowNormal', label: '允许普通件排产', kind: 'exact' },
                  { key: 'allowUrgent', label: '允许急件排产', kind: 'exact' },
                ]
              : []),
            { key: 'note', label: '备注', kind: 'trim' },
          ];
    const merged = reconcileDraft(draft, previous, fresh, specs);
    const notice = reconcileNotice(merged);
    setClearing(false);
    setDraft({ ...merged.draft, date: current.date });
    setEditBase(current);
    setError(notice ? failure(notice) : null);
  }
  const retiredReason = lifecycle.retired ? '当前人员已删除或不存在，请关闭弹窗。' : '';
  const saveReason = done
    ? ''
    : retiredReason ||
      (staleDraft
        ? '这一天的配置已变化，请先采用最新配置后重新填写。'
        : monthStale
          ? '本月个人日历已变化，请先刷新本月后再保存。'
          : missingMonth);
  const clearReason = done
    ? ''
    : retiredReason ||
      (staleDraft
        ? '这一天的配置已变化，请先采用最新配置后再清除。'
        : monthStale
          ? '本月个人日历已变化，请先刷新本月后再清除。'
          : missingMonth);
  const rangeReason = done
    ? ''
    : retiredReason ||
      (!preview ? '请先预检这段日期。' : !preview.data.counts.changed ? '这段时间没有要改动的日期。' : '');
  const rangeSettingReason =
    rangeEdit.form.range.operation === 'upsert' && !rangeEdit.form.draft
      ? '还没读到这个月的默认工作时段，请先刷新本月，读到后再设置这些日期。'
      : '';
  const localError = error || rangePreviewSession.error;
  const shownError = localError || command.error;
  useFormErrorReveal({ error: [error, rangePreviewSession.error], scopeRef: bodyRef, feedbackRef: localErrorRef });
  useFormErrorReveal({ error: command.error, scopeRef: bodyRef, feedbackRef });
  const activePaths =
    mode === 'range'
      ? ['start_date', 'end_date'].concat(
          rangeEdit.form.draft && rangeEdit.form.range.operation === 'upsert'
            ? dayFieldPaths(rangeEdit.form.draft)
            : [],
        )
      : !editorData
        ? []
        : current && draft && !(clearing && (current.explicit || done))
          ? dayFieldPaths(draft)
          : [];
  const dayEditorVisible = Boolean(editorData && mode === 'day' && current && draft);
  const childOwnsReplay = mode === 'range' || dayEditorVisible;
  return (
    <div className="plana resource-calendar wb-operator-calendar">
      <Modal
        title={entity.business_code + ' · ' + WorkbenchTerms.personal_calendar}
        icon="calendar-days"
        onClose={close}
        guardOwner={owner}
        locked={command.busy || settlement.loading}
        footer={
          <Button onClick={close} disabled={settlement.loading} reason={command.busy ? '正在提交，请稍候。' : ''}>
            {done ? '完成' : '关闭'}
          </Button>
        }
      >
        <div className="modal-b scroll" ref={bodyRef}>
          <p className="iohint">
            {WorkbenchTerms.personal_calendar}只管这一个人。某一天设了{WorkbenchTerms.personal_calendar}
            ，这一天就整天按这里的安排排产， 不再套用他的班次轮换，也不看全局工作日历。没有单独设置的日期显示「
            {O.defaultText}」：有班次的人按班次轮换，没选班次的人按全局工作日历。
          </p>
          <div className="cal-top">
            <Button
              className="cal-nav"
              icon="chevron-left"
              aria-label="上一月"
              disabled={disabled || lifecycle.inactive || !data || !data.previous_month}
              onClick={() => changeMonth(data.previous_month)}
            />
            <span className="cal-title">
              {month.year} 年 {month.month} 月
            </span>
            <Button
              className="cal-nav"
              icon="chevron-right"
              aria-label="下一月"
              disabled={disabled || lifecycle.inactive || !data || !data.next_month}
              onClick={() => changeMonth(data.next_month)}
            />
            <Button
              icon="refresh-cw"
              aria-label="刷新本月"
              busy={request.loading}
              disabled={editLocked}
              onClick={() => {
                setSettledNotice(null);
                request.reload();
              }}
            />
            <span className="tb-spacer" style={{ flex: 1 }} />
            <Button
              icon={mode === 'range' ? 'calendar-days' : 'list-checks'}
              disabled={disabled || lifecycle.inactive}
              onClick={toggleMode}
            >
              {mode === 'range' ? '返回按天维护' : '按日期范围维护'}
            </Button>
          </div>
          {shown && (
            <p className="muted" role="status">
              本月单独设置了 <b>{shown.stats.configured}</b> 天，其中工作日 {shown.stats.work_days} 天。
            </p>
          )}
          {!done && <ErrorBox error={request.error} />}
          <Issues issues={(result && result.warnings) || []} />
          {request.loading && !shown && (
            <EmptyState kind="loading" title={'正在读取' + WorkbenchTerms.personal_calendar + '…'} />
          )}
          {request.loading && shown && (
            <p role="status" className="muted">
              正在刷新本月…
            </p>
          )}
          {shown && mode === 'day' && (
            <div className="cal-grid-scroll">
              <div className="cal-grid" aria-busy={request.loading || undefined}>
                {['一', '二', '三', '四', '五', '六', '日'].map((name) => (
                  <div className="cal-wd" key={name}>
                    {name}
                  </div>
                ))}
                {C.monthGrid(shown.days).map((cell, index) => {
                  if (!cell) return <div key={'empty-' + index} className="cal-cell empty" />;
                  const meta = O.tag(cell);
                  return (
                    <button
                      key={cell.date}
                      type="button"
                      disabled={disabled || lifecycle.inactive}
                      className={
                        'cal-cell ' +
                        meta.tone +
                        (cell.is_today ? ' today' : '') +
                        (cell.date === selected ? ' sel' : '')
                      }
                      style={{ minWidth: 0, textAlign: 'left', color: 'inherit', fontFamily: 'inherit' }}
                      data-operator-calendar-date={cell.date}
                      aria-label={cell.date + ' ' + (cell.explicit ? '已单独设置' : '未单独设置') + ' ' + meta.text}
                      onClick={() => openDay(cell)}
                    >
                      <span className="d">{cell.day}</span>
                      <span className="tag" style={{ whiteSpace: 'normal', overflowWrap: 'anywhere' }}>
                        {meta.text}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          )}
          {dayEditorVisible && (
            <DayEditor
              day={current}
              draft={draft}
              setDraft={updateDraft}
              disabled={editLocked}
              actionDisabled={disabled}
              commandBusy={command.busy}
              unconfirmed={command.unconfirmed}
              onReplay={replayCommand}
              error={shownError}
              onSave={save}
              onClear={clearDay}
              saveReason={saveReason}
              clearReason={clearReason}
              clearing={clearing && (current.explicit || done)}
              onClearing={(value) => {
                setSettledNotice(null);
                setClearing(value);
                setError(null);
                command.clearRejection();
              }}
            />
          )}
          {editorData && mode === 'day' && !current && <p role="status">点一天开始维护。</p>}
          {mode === 'range' && (
            <RangeEditor
              form={rangeEdit.form}
              setForm={updateRange}
              disabled={editLocked}
              previewDisabled={disabled || lifecycle.inactive}
              previewReason={rangeSettingReason}
              actionDisabled={disabled}
              commandBusy={command.busy}
              unconfirmed={command.unconfirmed}
              onReplay={replayCommand}
              error={shownError}
              preview={preview}
              page={page}
              setPage={setPage}
              onPreview={previewRange}
              onConfirm={confirmRange}
              reason={rangeReason}
              busy={busy}
            />
          )}
          <ErrorBox ref={localErrorRef} error={localError} excludePaths={activePaths} />
          <div ref={feedbackRef}>
            <Feedback command={command} excludePaths={localError ? [] : activePaths} settlement={settlement} />
          </div>
          {!done && !childOwnsReplay && command.unconfirmed && (
            <div className="wb-actions" style={{ marginTop: 12 }}>
              <CommandAction
                pending={command.unconfirmed}
                busy={command.busy}
                locked={disabled}
                onReplay={replayCommand}
              />
            </div>
          )}
          {staleDraft && !lifecycle.retired && (
            <div role="status">
              <p>
                这一天的配置已更新。
                {clearing ? '采用最新配置会取消本次清除并返回编辑。' : '采用后将按项合并您的草稿并核对最新配置。'}
              </p>
              <Button disabled={command.busy || request.loading || lifecycle.inactive} onClick={acceptStaleDraft}>
                {clearing ? '采用最新配置并重新填写' : '采用最新配置并合并草稿'}
              </Button>
            </div>
          )}
          {settledNotice && (
            <>
              <p role="status">{settledNotice.message}</p>
              <Issues issues={settledNotice.warnings} />
            </>
          )}
          {done && (
            <SavedResult settlement={settlement} subject="个人日历和人员资料">
              {[
                [WorkbenchTerms.personal_calendar, request.error],
                ['人员列表', listError],
                ['资料汇总', summaryError],
              ].map(
                ([source, problem]) =>
                  problem && (
                    <div key={source}>
                      <strong>{source}</strong>
                      <ErrorBox error={problem} />
                    </div>
                  ),
              )}
            </SavedResult>
          )}
        </div>
      </Modal>
    </div>
  );
}

export { OperatorCalendarPanel };
export default OperatorCalendarPanel;
