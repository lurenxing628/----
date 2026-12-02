import React from './shared/runtime/react.js';
import C from './resource-contract.js';
import { sameWorkdaySchedule } from './CalendarContract.js';
import O from './OperatorCalendarContract.js';
import { useQuery } from './shared/session/query.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { useSubjectLifecycle, isEntityNotFound } from './shared/session/subject-lifecycle.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import APSResourceAPI from './resource-api.js';
import { Button, ErrorBox, Issues, Modal, Field, EmptyState } from './ResourceControls.jsx';
import WorkPeriodFields from './WorkPeriodFields.jsx';
import APSWorkPeriods from './WorkPeriods.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { failure, dateRange, monthRange, thisMonth, sameTrimText, reconcileDraft, reconcileNotice } from './shared/contract/kit.js';

function sameOperatorDraft(a, b) {
  if (a === b) return true;
  if (!a || !b) return false;
  return a.explicit === b.explicit && sameWorkdaySchedule(a, b) && sameTrimText(a.note, b.note);
}

function Segment({ label, value, options, disabled, onChange }) {
  return <div className="rm-format"><span className="seclabel">{label}</span>
    <div className="seg" role="group" aria-label={label}>{options.map(([key, text]) =>
      <button key={key} type="button" disabled={disabled} className={value === key ? 'on' : ''}
        aria-pressed={value === key} onClick={() => onChange(key)}>{text}</button>)}</div></div>;
}
function RefreshResult({ state, onRefresh }) {
  if (state && state.error) return <><ErrorBox error={state.error} />
    <Button icon="refresh-cw" onClick={onRefresh}>刷新保存结果</Button></>;
  return <p role="status">{state && state.done ? '已刷新，显示最新个人日历。'
    : state && state.loading ? '正在刷新…' : '请刷新保存结果，核对个人日历。'}</p>;
}
const PATH = ref => 'entities/operator/' + ref + '/calendar';
function DayEditor({ day, draft, setDraft, disabled, actionDisabled, unconfirmed, error, onSave, onClear, saveReason, clearReason, clearing, onClearing }) {
  const rest = draft.type === 'rest';
  // 上班但工作时段全部移除：能保存，但排产按 0 工时不排这个人，与全局日历同一句提醒。
  const zeroHours = !rest && Array.isArray(draft.periods) && !draft.periods.length;
  // 清除单独设置与全局日历同一套两步：先点「清除单独设置」，再点「确认清除，恢复默认」才真正提交。
  if (clearing) return <div className="iopane on">
    <div className="chead"><h3 style={{ margin: 0 }}>{day.date} · 清除单独设置</h3></div>
    <p>将清除 <b>{day.date}</b> 的单独设置，这一天恢复按班次轮换或全局工作日历排产。</p>
    <div className="wb-actions" style={{ marginTop: 12 }}>
      <Button disabled={disabled} onClick={() => onClearing(false)}>返回编辑</Button>
      <Button icon="trash-2" className="btn danger" disabled={unconfirmed ? actionDisabled : disabled} reason={unconfirmed ? '' : clearReason} onClick={onClear}>确认清除，恢复默认</Button>
    </div>
  </div>;
  return <div className="iopane on">
    <div className="chead"><h3 style={{ margin: 0 }}>{day.date} · {day.explicit ? '已单独设置' : '未单独设置'}</h3></div>
    <Segment label="这一天" value={draft.type} disabled={disabled} options={[['work', '上班'], ['rest', '休息']]}
      onChange={type => setDraft(O.switchType(day, draft, type))} />
    {!rest && <WorkPeriodFields value={draft.periods} path="fields.periods" error={error} disabled={disabled}
      onChange={periods => setDraft({ ...draft, periods })} />}
    <Issues issues={zeroHours ? [APSWorkPeriods.zeroHoursNote] : []} />
    <div className="fgrid">
      <Field label="效率（%）" path="fields.eff" error={error} required={!rest}>
        <input type="number" min="0" max="200" step="any" data-wb-step="5" value={draft.eff} disabled={disabled || rest}
          onChange={event => setDraft({ ...draft, eff: event.target.value })} /></Field>
      <Field label="备注" path="fields.note" error={error}>
        <input type="text" value={draft.note} disabled={disabled}
          onChange={event => setDraft({ ...draft, note: event.target.value })} /></Field>
    </div>
    {!rest && <div className="fgrid">
      <Segment label="允许普通件" value={draft.allowNormal} disabled={disabled} options={[['yes', '可以'], ['no', '不可以']]}
        onChange={allowNormal => setDraft({ ...draft, allowNormal })} />
      <Segment label="允许急件" value={draft.allowUrgent} disabled={disabled} options={[['yes', '可以'], ['no', '不可以']]}
        onChange={allowUrgent => setDraft({ ...draft, allowUrgent })} />
    </div>}
    {rest && <p className="iohint">休息日不排产，工时按 0 计。</p>}
    <div className="wb-actions" style={{ marginTop: 12 }}>
      <Button icon="check" className="btn primary" disabled={unconfirmed ? actionDisabled : disabled} reason={unconfirmed ? '' : saveReason} onClick={onSave}>保存这一天</Button>
      {day.explicit && <Button icon="minus" disabled={disabled} reason={clearReason} reasonDisplay={clearReason === saveReason ? 'tooltip' : 'inline'} onClick={() => onClearing(true)}>清除单独设置</Button>}
    </div>
  </div>;
}
function RangeClear({ range, setRange, disabled, previewDisabled, actionDisabled, unconfirmed, error, preview, onPreview, onConfirm, reason, busy }) {
  return <div className="iopane on">
    <div className="chead"><h3 style={{ margin: 0 }}>按日期范围清除</h3></div>
    <p className="iohint">清除后这些日期恢复成按班次轮换或全局工作日历排产。文件导入不会删除任何日期，
      导错了就从这里批量清掉。</p>
    <div className="fgrid">
      <Field label="开始日期" path="start_date" error={error} required>
        <input type="date" value={range.start_date} disabled={disabled}
          onChange={event => setRange({ ...range, start_date: event.target.value })} /></Field>
      <Field label="结束日期" path="end_date" error={error} required>
        <input type="date" value={range.end_date} disabled={disabled}
          onChange={event => setRange({ ...range, end_date: event.target.value })} /></Field>
    </div>
    <div className="wb-actions" style={{ marginTop: 12 }}>
      <Button icon="list-checks" disabled={previewDisabled} busy={busy} onClick={onPreview}>预检要清除的日期</Button>
      {(preview || unconfirmed) && <Button icon="trash-2" className="btn danger" disabled={unconfirmed ? actionDisabled : disabled} reason={unconfirmed ? '' : reason}
        onClick={onConfirm}>{preview ? '确认清除 ' + preview.data.count + ' 天' : '重试核对范围清除结果'}</Button>}
    </div>
    {preview && <p role="status">{preview.data.count ? '这段时间里单独设置过的日期：'
      + preview.data.days.map(day => day.date).join('、') : '这段时间里没有单独设置过的日期，不需要清除。'}</p>}
  </div>;
}
function OperatorCalendarPanel({ entity, command, onClose, refreshState, onRefresh, Feedback, externalRevision = 0 }) {
  const api = APSResourceAPI.forNamespace('resources');
  const ref = entity.ref;
  const lifecycle = useSubjectLifecycle(ref);
  const [month, setMonth] = React.useState(thisMonth);
  const [editBase, setEditBase] = React.useState(null);
  const [selected, setSelected] = React.useState(null), [draft, setDraft] = React.useState(null);
  const [mode, setMode] = React.useState('day');
  const [range, setRange] = React.useState(() => monthRange(month));
  const [error, setError] = React.useState(null), [clearing, setClearing] = React.useState(false);
  const lastResult = React.useRef(null), lastSubmitScopeRef = React.useRef('month');
  const guardId = 'operator-calendar-' + React.useId();
  // 范围清除凭范围预检签的确认票；单日保存、清除凭月票。同一命令会话里，只有确认送出的正是这份范围预检的票被拒才撤下它；
  // 重检被服务端明确否决（含人员 404、带字段的 422）也撤下（规则见 preview-session.js）。
  const rangePreviewSession = usePublishedPreview({
    intent: command,
    guardOwner: guardId,
    getSubject: () => (mode === 'range' ? ref : null),
    tokenOf: value => value.data.write_context.write_token
  });
  const preview = rangePreviewSession.value, busy = rangePreviewSession.loading;
  const done = command.phase === 'done', completedReceipt = done ? command.result.receipt_ref : null;
  // 刷新本月时保留上一次读到的月历，不把整块清空闪烁；写入仍只认最新读到的 data。
  // 翻月时标题已经指向新月，旧月网格不能继续显示在新标题下：展示保留键是年月。
  const request = useQuery(signal => api.query(PATH(ref) + '/month', month, signal),
    [ref, month.year, month.month, externalRevision, completedReceipt], { keep: month.year + '-' + month.month });
  // 个人日历每次开窗自己读月，写入依据持有者留在窗内：单日保存与清除凭当前月读的月票，月票被判过期后要读到新的月读才恢复。
  const basis = useWriteBasis(command.ledger, request.result);
  const result = basis.current, data = result && result.data;
  React.useLayoutEffect(() => {
    if (!done && isEntityNotFound(request.error)) lifecycle.retire();
  }, [done, request.error, lifecycle.retire]);
  if (result) lastResult.current = result;
  const previous = lastResult.current && lastResult.current.data;
  const baseline = data || (previous && previous.year === month.year && previous.month === month.month ? previous : null);
  const shown = request.shown && request.shown.data;
  const editorData = data || (done ? baseline : null);
  const disabled = command.busy || done || request.loading || busy, editLocked = disabled || Boolean(command.unconfirmed) || lifecycle.inactive;
  const combinedRefresh = { done: Boolean(refreshState && refreshState.done && result), loading: Boolean(refreshState && refreshState.loading || request.loading), error: refreshState && refreshState.error || request.error };
  // 刷新开始或失败时 data 会暂时为空，但不能因此把尚未保存的草稿判成 clean。
  // baseline 保留草稿身份、dirty guard 和完成态展示；保存仍只使用最新的 data。
  const current = baseline && selected ? baseline.days.find(day => day.date === selected) : null;
  const currentDraft = React.useMemo(() => current ? O.draftOf(current) : null, [current]);
  const baseSource = editBase || current;
  const baseDraft = React.useMemo(() => !done && baseSource ? (baseSource === current ? currentDraft : O.draftOf(baseSource)) : null, [done, baseSource, current, currentDraft]);
  const staleDraft = Boolean(baseDraft && editBase && editBase !== current && (current.calendar_ref !== editBase.calendar_ref
    || Boolean(current.explicit) !== Boolean(editBase.explicit)
    || !sameOperatorDraft(currentDraft, baseDraft)));
  const dayDirty = !!baseDraft && mode === 'day' && !!draft && draft.date === current.date
    && (clearing || !sameOperatorDraft(draft, baseDraft));
  const defaultRange = monthRange(month);
  const draftDirty = dayDirty || (mode === 'range' && (range.start_date !== defaultRange.start_date || range.end_date !== defaultRange.end_date || Boolean(preview)));
  const dirty = lifecycle.guardDirty(draftDirty, { done, busy: busy || command.busy, unconfirmed: command.unconfirmed });
  const owner = WorkbenchGuards.useDirtyGuard({ owner: guardId, dirty, message: WorkbenchTerms.personal_calendar + '有尚未保存的修改或待核对提交。' });
  const monthStale = Boolean(data && !basis.usable(data.write_context.write_token));
  // 每读到一次新的月读：上一笔单日提交被判过期的反馈随之撤下（新月读自带可用的月票）；这一天的草稿已过时则保留反馈，等用户采用。
  // 只随月读身份触发，提交被拒的那一拍不会把刚收到的反馈清掉。
  React.useLayoutEffect(() => {
    if (result && !staleDraft && command.stale && lastSubmitScopeRef.current === 'month') command.clearRejection({ includeStale: true });
  }, [result]);
  async function close(detail) {
    if (command.busy) return;
    if (!(detail && detail.guardConfirmed === true && detail.guardOwner === owner) && !await WorkbenchGuards.confirmLeave({ owner })) return;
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
    if (!await confirmDraftTransition()) return;
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    setError(null); setMode('day'); setClearing(false); setSelected(day.date); setEditBase(day); setDraft({ ...O.draftOf(day), date: day.date });
  }
  async function changeMonth(next) {
    if (!next || !await confirmDraftTransition()) return;
    rangePreviewSession.clear();
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    setError(null); setClearing(false); setSelected(null); setEditBase(null); setDraft(null);
    setMonth(next); setRange(monthRange(next));
  }
  function updateDraft(next) {
    setDraft(next); setError(null);
    command.clearRejection();
  }
  function updateRange(next) {
    setRange(next); rangePreviewSession.clear(); setError(null);
    command.clearRejection();
  }
  async function toggleMode() {
    const abandonDraft = dirty;
    if (!await confirmDraftTransition()) return;
    rangePreviewSession.clear();
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    // Only a confirmed dirty transition abandons the day draft. Keep the established clean-mode round trip, but clear
    // a discarded draft's identity as well as its fields so returning from range mode cannot register it dirty again.
    setMode(value => value === 'range' ? 'day' : 'range');
    if (abandonDraft) { setSelected(null); setEditBase(null); setDraft(null); }
    setClearing(false); setError(null);
  }
  // 单日保存与清除凭月读签的写入上下文；按范围清除只凭范围预检签的写入上下文，月读不签这项能力。
  const missingMonth = !data ? '请先读取这个月的个人日历。' : '';
  function replayCommand() {
    if (disabled || !command.unconfirmed) return;
    setError(null);
    rangePreviewSession.clearError();
    return command.replay();
  }
  function save() {
    if (command.unconfirmed && !disabled) { replayCommand(); return; }
    if (disabled || lifecycle.inactive || !data || !current || staleDraft || monthStale) return;
    try {
      const fields = O.input(draft, editBase || current);
      setError(null);
      rangePreviewSession.clearError();
      lastSubmitScopeRef.current = 'month';
      command.submit('operator', 'calendar_upsert', ref, data.write_context,
        { date: current.date, fields });
    } catch (problem) { setError(problem); }
  }
  function clearDay() {
    if (command.unconfirmed && !disabled) { replayCommand(); return; }
    if (disabled || lifecycle.inactive || !data || !current || !current.explicit || !clearing || staleDraft || monthStale) return;
    setError(null);
    rangePreviewSession.clearError();
    lastSubmitScopeRef.current = 'month';
    command.submit('operator', 'calendar_delete', ref, data.write_context, { date: current.date });
  }
  async function previewRange() {
    if (disabled || lifecycle.inactive) return;
    let input;
    try {
      input = dateRange(range);
    } catch (problem) {
      setError(problem);
      return;
    }
    await rangePreviewSession.run(
      signal => {
        setError(null);
        return api.preview(PATH(ref) + '/range-preview', { input }, signal);
      },
      {
        // 人员 404 是服务端明确拒绝：预检会话已撤下旧范围预检并保留这次错误，这里只退役人员。
        onError: problem => {
          if (isEntityNotFound(problem)) lifecycle.retire();
        }
      }
    );
  }
  function confirmRange() {
    if (command.unconfirmed && !disabled) { replayCommand(); return; }
    if (disabled || lifecycle.inactive || !preview || !preview.data.count) return;
    setError(null);
    rangePreviewSession.clearError();
    lastSubmitScopeRef.current = 'range';
    command.submit('operator', 'calendar_range_clear', ref, preview.data.write_context, preview.data.range);
  }
  async function acceptStaleDraft() {
    if (command.busy || request.loading || lifecycle.inactive) return;
    if (command.unconfirmed) {
      if (!await WorkbenchGuards.confirmLeave({ owner })) return;
      command.abandon();
    } else if (lastSubmitScopeRef.current === 'month') {
      command.reset();
    } else {
      command.clearRejection();
    }
    const previous = baseDraft || O.draftOf(baseSource), fresh = currentDraft;
    if (clearing) {
      setClearing(false);
      setDraft({ ...fresh, date: current.date });
      setEditBase(current);
      if (!current.explicit) {
        setError(failure('该日单独设置已在最新资料中清除，已对齐最新状态。'));
      } else if (!sameOperatorDraft(fresh, previous)) {
        setError(failure('清除单独设置与最新单日配置存在并发冲突，已先按最新配置对齐，请核对后再操作。'));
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
            same: sameOperatorDraft
          }
        ]
      : typeChanged
        ? [
            {
              keys: ['type', 'periods', 'eff', 'allowNormal', 'allowUrgent'],
              label: '工作日安排与默认时段',
              same: sameWorkdaySchedule
            },
            { key: 'note', label: '备注', kind: 'trim' }
          ]
        : [
            ...(fresh.type === 'work' ? [
              { key: 'periods', label: '工作时段', kind: 'periods' },
              { key: 'eff', label: '效率', kind: 'number' },
              { key: 'allowNormal', label: '允许普通件', kind: 'exact' },
              { key: 'allowUrgent', label: '允许急件', kind: 'exact' }
            ] : []),
            { key: 'note', label: '备注', kind: 'trim' }
          ];
    const merged = reconcileDraft(draft, previous, fresh, specs);
    const notice = reconcileNotice(merged);
    setClearing(false);
    setDraft({ ...merged.draft, date: current.date });
    setEditBase(current);
    setError(notice ? failure(notice) : null);
  }
  const retiredReason = lifecycle.retired ? '当前人员已删除或不存在，请关闭窗口。' : '';
  const saveReason = done ? '' : retiredReason || (staleDraft ? '这一天的配置已变化，请先采用最新配置后重新填写。' : monthStale ? '本月个人日历已变化，请先刷新本月后再保存。' : missingMonth);
  const clearReason = done ? '' : retiredReason || (staleDraft ? '这一天的配置已变化，请先采用最新配置后再清除。' : monthStale ? '本月个人日历已变化，请先刷新本月后再清除。' : missingMonth);
  const rangeReason = done ? '' : retiredReason || (!preview ? '请先预检要清除的日期。' : !preview.data.count ? '这段时间没有要清除的日期。' : '');
  const localError = error || rangePreviewSession.error;
  const shownError = localError || command.error;
  const activePaths = mode === 'range' ? ['start_date', 'end_date']
    : !editorData ? []
    : current && draft && !(clearing && (current.explicit || done))
      ? (draft.type === 'rest' ? ['fields.eff', 'fields.note'] : ['fields.periods', 'fields.eff', 'fields.note']) : [];
  return <div className="plana resource-calendar wb-operator-calendar">
    <Modal title={entity.business_code + ' · ' + WorkbenchTerms.personal_calendar} icon="calendar-days" onClose={close} guardOwner={owner} locked={command.busy}
      footer={<Button onClick={close} reason={command.busy ? '正在提交，请稍候。' : ''}>{done ? '完成' : '关闭'}</Button>}>
      <div className="modal-b scroll">
        <p className="iohint">{WorkbenchTerms.personal_calendar}只管这一个人。某一天设了{WorkbenchTerms.personal_calendar}，这一天就整天按这里的安排排产，
          不再套用他的班次轮换，也不看全局工作日历。没有单独设置的日期显示「按班次」。</p>
        <div className="cal-top" style={{ flexWrap: 'wrap' }}>
          <Button className="cal-nav" icon="chevron-left" aria-label="上一月" disabled={disabled || lifecycle.inactive || !data || !data.previous_month}
            onClick={() => changeMonth(data.previous_month)} />
          <span className="cal-title">{month.year} 年 {month.month} 月</span>
          <Button className="cal-nav" icon="chevron-right" aria-label="下一月" disabled={disabled || lifecycle.inactive || !data || !data.next_month}
            onClick={() => changeMonth(data.next_month)} />
          <Button icon="refresh-cw" aria-label="刷新本月" busy={request.loading} disabled={editLocked} onClick={request.reload} />
          <span className="tb-spacer" style={{ flex: 1 }} />
          <Button icon={mode === 'range' ? 'calendar-days' : 'trash-2'} disabled={disabled || lifecycle.inactive} onClick={toggleMode}>
            {mode === 'range' ? '返回按天维护' : '按日期范围清除'}</Button>
        </div>
        {shown && <p className="muted" role="status">本月单独设置了 <b>{shown.stats.configured}</b> 天，
          其中上班 {shown.stats.work_days} 天。</p>}
        <ErrorBox error={request.error} /><Issues issues={result && result.warnings || []} />
        {request.loading && !shown && <EmptyState kind="loading" title={'正在读取' + WorkbenchTerms.personal_calendar + '…'} />}
        {request.loading && shown && <p role="status" className="muted">正在刷新本月…</p>}
        {shown && mode === 'day' && <div className="cal-grid" aria-busy={request.loading || undefined}>
          {['一', '二', '三', '四', '五', '六', '日'].map(name => <div className="cal-wd" key={name}>{name}</div>)}
          {C.monthGrid(shown.days).map((cell, index) => {
            if (!cell) return <div key={'empty-' + index} className="cal-cell empty" />;
            const meta = O.tag(cell);
            return <button key={cell.date} type="button" disabled={disabled || lifecycle.inactive}
              className={'cal-cell ' + meta.tone + (cell.is_today ? ' today' : '') + (cell.date === selected ? ' sel' : '')}
              style={{ minWidth: 0, textAlign: 'left', color: 'inherit', fontFamily: 'inherit' }}
              data-operator-calendar-date={cell.date}
              aria-label={cell.date + ' ' + (cell.explicit ? '已单独设置' : '未单独设置') + ' ' + meta.text}
              onClick={() => openDay(cell)}><span className="d">{cell.day}</span>
              <span className="tag" style={{ whiteSpace: 'normal', overflowWrap: 'anywhere' }}>{meta.text}</span></button>;
          })}</div>}
        {editorData && mode === 'day' && current && draft && <DayEditor day={current} draft={draft} setDraft={updateDraft}
          disabled={editLocked} actionDisabled={disabled} unconfirmed={command.unconfirmed} error={shownError} onSave={save} onClear={clearDay} saveReason={saveReason} clearReason={clearReason}
          clearing={clearing && (current.explicit || done)} onClearing={value => { setClearing(value); setError(null); command.clearRejection(); }} />}
        {editorData && mode === 'day' && !current && <p role="status">点一天开始维护。</p>}
        {mode === 'range' && <RangeClear range={range} setRange={updateRange} disabled={editLocked} previewDisabled={disabled || lifecycle.inactive} actionDisabled={disabled} unconfirmed={command.unconfirmed} error={shownError}
          preview={preview} onPreview={previewRange} onConfirm={confirmRange} reason={rangeReason} busy={busy} />}
        <ErrorBox error={localError} excludePaths={activePaths} /><Feedback command={command} onReplay={replayCommand} excludePaths={localError ? [] : activePaths} />
        {staleDraft && !lifecycle.retired && <div role="status"><p>这一天已被修改，旧草稿不会覆盖最新配置。{clearing ? '采用最新配置会取消本次清除并返回编辑。' : '采用后将按项合并您的草稿并核对最新配置。'}</p><Button disabled={command.busy || request.loading || lifecycle.inactive} onClick={acceptStaleDraft}>{clearing ? '采用最新配置并重新填写' : '采用最新配置并合并草稿'}</Button></div>}
        {done && <RefreshResult state={combinedRefresh} onRefresh={() => {
          if (refreshState && refreshState.error) onRefresh();
          if (request.error) request.reload();
        }} />}
      </div></Modal></div>;
}

export { OperatorCalendarPanel };
export default OperatorCalendarPanel;
