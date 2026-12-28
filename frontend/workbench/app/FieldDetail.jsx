import ArrangementExecutor from './ArrangementExecutor.js';
import FieldAPI from './FieldAPI.js';
import C from './FieldContract.js';
import { Button, ErrorBox, Issues, State } from './FieldControls.jsx';
import FieldEditor from './FieldEditor.jsx';
import FieldVoidEditor from './FieldVoidEditor.jsx';
import GanttPresentation from './GanttPresentation.js';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import PointContract from './PointContract.js';
import PointGantt from './PointGantt.jsx';
import PointGanttModel from './PointGanttModel.js';
import { EmptyState, Field, useFormErrorReveal } from './ResourceControls.jsx';
import { failure } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { useQuery } from './shared/session/query.js';
import { isEntityNotFound } from './shared/session/subject-lifecycle.js';
import WorkbenchControls from './WorkbenchControls.jsx';
import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import WorkbenchFormat, { currentReportValue } from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

function Timeline({ task }) {
  const [selected, setSelected] = React.useState(null),
    [tip, setTip] = React.useState(null);
  const axisHost = React.useRef(null),
    [width, setWidth] = React.useState(640);
  const printing = WorkbenchControls.usePrintLayout(),
    V = GanttPresentation;
  const { plan, rows, axis } = React.useMemo(() => {
    const parse = (value) => (value ? PointGanttModel.instant(value) : null);
    const planRow = { ...task, start: task.planned_start, end: task.planned_end };
    const rawRows = [
      {
        key: 'plan',
        label: '计划安排',
        detail: '所选计划',
        start: planRow.start,
        end: planRow.end,
        point: PointContract.isPoint(planRow),
      },
      ...task.execution.reports.map((row) => ({
        key: row.report_ref,
        label: '实际报工',
        detail: row.report_no,
        start: row.actual_start,
        end: row.actual_end,
        point: !!row.actual_start && (!row.actual_end || row.actual_start === row.actual_end),
      })),
    ].map((row) => ({
      ...row,
      startMs: parse(row.start),
      endMs: parse(row.end),
    }));
    const points = rawRows.flatMap((row) => [row.startMs, row.endMs]).filter(Number.isFinite);
    const bounds = PointGanttModel.bounds(
      Math.min(...points),
      Math.max(...points),
      rawRows.some((row) => row.point),
    );
    const range = bounds.end - bounds.start;
    const position = (ms) => ((ms - bounds.start) / range) * 100;
    return {
      plan: planRow,
      axis: V.axis({ ...bounds, width, viewport: width }),
      rows: rawRows.map((row) => {
        const title =
          (row.key === 'plan'
            ? row.point
              ? '零工时工序，无资源占用。'
              : '计划安排'
            : row.point
              ? '报工时刻'
              : '实际报工时段') +
          '\n' +
          task.operation_label +
          '\n' +
          row.detail +
          '\n' +
          C.date(row.start) +
          ' 至 ' +
          (row.end ? C.date(row.end) : '完工未填写');
        const left = row.startMs !== null ? position(row.startMs) : 0;
        const span = row.end ? position(row.endMs) - left : 0;
        const lines = V.taskLines(
          { process: task.operation_label, batch: row.detail },
          'machine',
          (span / 100) * width,
        );
        return { ...row, title, left, span, lines };
      }),
    };
  }, [task, width]);
  React.useLayoutEffect(() => {
    const measure = () => setWidth(axisHost.current.clientWidth);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(axisHost.current);
    return () => observer.disconnect();
  }, []);
  function hover(title, event) {
    if (!event) {
      setTip(null);
      return;
    }
    const rect = event.currentTarget.getBoundingClientRect();
    setTip({ title, x: rect.left, y: rect.bottom });
  }
  return (
    <div className="field-timeline" role="region" aria-label="作业时间线" data-field-timeline>
      <div className="field-timeline-legend">
        <span>
          <i className="planned" />
          计划安排
        </span>
        <span>
          <i className="actual" />
          实际报工
        </span>
        <span>菱形表示零工时工序或已记录的开工时刻</span>
      </div>
      <div className="field-timeline-axis-row">
        <div className="field-timeline-corner">计划 / 实际</div>
        <div ref={axisHost} className="field-timeline-axis">
          <GanttPresentationUI.Axis axis={axis} width={width} printing={printing} />
        </div>
      </div>
      {rows.map((row) => {
        const { title, left, span, lines } = row;
        return (
          <div
            key={row.key}
            className="field-timeline-row"
            data-field-time-kind={row.key === 'plan' ? 'plan' : 'report'}
          >
            <div className="field-timeline-label">
              <strong>{row.label}</strong>
              <small>
                {row.detail}
                {!row.end && ' · 完工待补'}
              </small>
            </div>
            <div className="field-timeline-track">
              {axis.ticks.map((tick) => (
                <i
                  key={tick.at}
                  className="field-timeline-grid"
                  style={{ left: (tick.x / width) * 100 + '%' }}
                  aria-hidden="true"
                />
              ))}
              {!row.start ? (
                <span className="field-timeline-missing">实际开工待补</span>
              ) : row.point ? (
                <PointGantt.Marker
                  task={row.key === 'plan' ? plan : { task_ref: row.key, start: row.start }}
                  x={left + '%'}
                  top={12}
                  title={title}
                  tone={row.key === 'plan' ? 'plan' : ''}
                  selected={selected === row.key}
                  data-field-point={row.key === 'plan' ? 'plan' : 'report'}
                  data-task-ref={task.task_ref}
                  data-report-ref={row.key === 'plan' ? undefined : row.key}
                  onSelect={() => setSelected(row.key)}
                  onHover={(event) => hover(title, event)}
                  onFocus={(event) => hover(title, event)}
                  onBlur={() => setTip(null)}
                />
              ) : (
                <button
                  type="button"
                  className={'field-timeline-bar ' + (row.key === 'plan' ? 'planned' : 'actual')}
                  style={{ left: left + '%', width: span + '%' }}
                  aria-label={title}
                  aria-pressed={selected === row.key}
                  title={title}
                  onClick={() => setSelected(row.key)}
                  onMouseEnter={(event) => hover(title, event)}
                  onMouseLeave={() => setTip(null)}
                  onFocus={(event) => hover(title, event)}
                  onBlur={() => setTip(null)}
                >
                  {row.key !== 'plan' && lines.primary && (
                    <>
                      <strong>{lines.primary}</strong>
                      {lines.secondary && <small>{lines.secondary}</small>}
                    </>
                  )}
                </button>
              )}
            </div>
          </div>
        );
      })}
      {tip && (
        <div
          className="field-point-tip"
          role="tooltip"
          style={{
            left: Math.max(8, Math.min(tip.x, window.innerWidth - 336)),
            top: Math.max(8, Math.min(tip.y + 8, window.innerHeight - 170)),
          }}
        >
          {tip.title}
        </div>
      )}
    </div>
  );
}
function History({ record }) {
  const history = record.correction_history;
  const { first, latest, correctionCount } = WorkbenchFormat.reportHistorySummary(history);
  const hoursApplicable = record.processing_hours_applicable;
  return (
    <div className="field-history">
      <dl>
        <dt>登记时间</dt>
        <dd>{C.date(first.recorded_at)}</dd>
        <dt>首次记录人</dt>
        <dd>{C.display(first.local_operator)}</dd>
        <dt>首次经办人</dt>
        <dd>{currentReportValue(first.declared_operator)}</dd>
        {correctionCount > 0 && (
          <>
            <dt>最近修改时间</dt>
            <dd>{C.date(latest.recorded_at)}</dd>
            <dt>最近记录人</dt>
            <dd>{C.display(latest.local_operator)}</dd>
            <dt>最近经办人</dt>
            <dd>{currentReportValue(latest.declared_operator)}</dd>
          </>
        )}
        <dt>更正次数</dt>
        <dd>补齐及更正 {correctionCount} 次</dd>
        <dt>报工来源</dt>
        <dd>{WorkbenchTerms.report_sources[record.source]}</dd>
      </dl>
      <WorkbenchReference entries={{ 记录编号: record.report_ref, 版本编号: record.revision_ref }} />
      {history.map((item, index) => {
        const cover = WorkbenchFormat.reportTemporaryCoverTransition(history, index, { applicable: hoursApplicable });
        return (
          <div key={item.revision_ref}>
            <strong>{C.reportActions[item.action]}</strong> {C.date(item.recorded_at)}
            {' · 记录人 ' + C.display(item.local_operator) + ' · 经办人 ' + currentReportValue(item.declared_operator)}
            {item.reason ? ' · ' + item.reason : ''}
            {index === 0 ? ' · 临时顶班：' + cover.text : ''}
            {item.before && (
              <dl>
                {C.fields
                  .filter((key) => item.before[key] !== item.after[key])
                  .map((key) => (
                    <React.Fragment key={key}>
                      <dt>
                        {
                          {
                            completed_quantity: '数量',
                            effective_processing_hours: '有效工时',
                            actual_start: '实际开工',
                            actual_end: '本次完工',
                            actual_machine_ref: '实际设备',
                            actual_operator_ref: '实际人员',
                            remark: '备注',
                          }[key]
                        }
                      </dt>
                      <dd>
                        {key.endsWith('_ref')
                          ? '资源已更正'
                          : WorkbenchFormat.reportRevisionValue(key, item.before[key], { hoursApplicable }) +
                            ' → ' +
                            WorkbenchFormat.reportRevisionValue(key, item.after[key], { hoursApplicable })}
                      </dd>
                    </React.Fragment>
                  ))}
                {cover.changed && (
                  <>
                    <dt>临时顶班</dt>
                    <dd>{cover.text}</dd>
                  </>
                )}
              </dl>
            )}
          </div>
        );
      })}
    </div>
  );
}
const planRelationLabels = { current: '按本计划录入', earlier: '按旧计划录入', later: '按后续计划录入' };
// 实际设备、人员：记了就照记录显示；没记时外协工序写“不适用”（不占本厂设备人员，经 ArrangementExecutor），自制写报工的未填说法。
const actualResource = (task, code, label) =>
  code || label
    ? currentReportValue(WorkbenchFormat.resourceLabel(code, label))
    : ArrangementExecutor.slot(task.source, currentReportValue(null));
const reportEdits = [
  ['supplement', C.reportActions.supplement],
  ['correct', C.reportActions.correct],
  ['report_void', '撤销'],
];
const ETA_FIELD_PATHS = ['estimated_finish_at', 'declared_operator'];
const PAUSE_FIELD_PATHS = ['reason', 'declared_operator'];
function ProgressPanel({ task, p, progress, disabled }) {
  const formRef = React.useRef(null);
  const formFeedbackRef = React.useRef(null);
  const cancelFeedbackRef = React.useRef(null);
  const draft = progress.draft;
  const mode = draft ? draft.mode : null;
  const formError = draft ? draft.formError : null;
  const openPauseRef = p.open_pause ? p.open_pause.pause_ref : null;
  const hasOpenPause = openPauseRef !== null;
  const activeAction =
    mode === 'eta'
      ? { operationRef: task.operation_ref, action: 'finish_estimate' }
      : mode === 'pause'
        ? { operationRef: task.operation_ref, action: 'register_pause' }
        : openPauseRef !== null
          ? { operationRef: task.operation_ref, action: 'cancel_pause', pauseRef: openPauseRef }
          : null;
  const ownRejection = progress.rejectionFor(activeAction);
  const etaError = mode === 'eta' ? formError || ownRejection : null;
  const pauseError = mode === 'pause' ? formError || ownRejection : null;
  const cancelError = mode === null && openPauseRef !== null ? ownRejection : null;
  const activeFormError = mode === 'eta' ? etaError : mode === 'pause' ? pauseError : null;
  React.useLayoutEffect(() => {
    progress.registerHost(activeAction);
    return () => progress.registerHost(null);
  }, [progress.registerHost, task.operation_ref, mode, openPauseRef]);
  useFormErrorReveal({
    error: activeFormError,
    scopeRef: formRef,
    feedbackRef: formFeedbackRef,
    active: mode === 'eta' || mode === 'pause',
  });
  useFormErrorReveal({
    error: cancelError,
    scopeRef: cancelFeedbackRef,
    feedbackRef: cancelFeedbackRef,
    active: mode === null && openPauseRef !== null,
  });
  function openEta() {
    const initialValue = p.finish_estimate ? p.finish_estimate.replace('T', ' ') : '';
    const initialOperator = progress.memory.open();
    return progress.openDraft({
      operationRef: task.operation_ref,
      taskRef: task.task_ref,
      executionState: p.execution_state,
      previousEstimatedFinishAt: p.finish_estimate,
      mode: 'eta',
      initialValue,
      value: initialValue,
      initialOperator,
      operator: initialOperator,
      formError: null,
    });
  }
  function openPause() {
    const initialOperator = progress.memory.open();
    return progress.openDraft({
      operationRef: task.operation_ref,
      taskRef: task.task_ref,
      executionState: p.execution_state,
      previousEstimatedFinishAt: p.finish_estimate,
      mode: 'pause',
      initialValue: '',
      value: '',
      initialOperator,
      operator: initialOperator,
      formError: null,
    });
  }
  function changeField(field, value, action) {
    progress.updateDraft({ [field]: value, formError: null });
    progress.clearRejection(task.operation_ref, action);
  }
  function cancelDraft(action) {
    progress.closeDraft();
    progress.clearRejection(task.operation_ref, action);
  }
  const locked = disabled || progress.locked;
  async function submitEta(event) {
    event.preventDefault();
    if (locked) return;
    let estimated = '';
    try {
      estimated = WorkbenchDatePickerModel.factoryTime(draft.value);
    } catch (_) {
      estimated = '';
    }
    if (!estimated) {
      const msg = '请填写有效的预计完工时间（例如 2026-12-05 18:00:00）。';
      progress.updateDraft({ formError: failure(msg, { fields: [{ path: 'estimated_finish_at', message: msg }] }) });
      return;
    }
    const handler = draft.operator.trim();
    if (!handler) {
      const msg = '请填写经办人。';
      progress.updateDraft({ formError: failure(msg, { fields: [{ path: 'declared_operator', message: msg }] }) });
      return;
    }
    await progress.submit(
      {
        action: 'finish_estimate',
        operationRef: task.operation_ref,
        input: {
          task_ref: draft.taskRef,
          execution_state: draft.executionState,
          previous_estimated_finish_at: draft.previousEstimatedFinishAt,
          estimated_finish_at: estimated,
          declared_operator: handler,
        },
      },
      { label: '保存预计完工', handler },
    );
  }
  async function submitPause(event) {
    event.preventDefault();
    if (locked) return;
    const reasonText = draft.value.trim();
    const handler = draft.operator.trim();
    if (!reasonText) {
      const msg = '请填写暂停原因。';
      progress.updateDraft({ formError: failure(msg, { fields: [{ path: 'reason', message: msg }] }) });
      return;
    }
    if (!handler) {
      const msg = '请填写经办人。';
      progress.updateDraft({ formError: failure(msg, { fields: [{ path: 'declared_operator', message: msg }] }) });
      return;
    }
    await progress.submit(
      {
        action: 'register_pause',
        operationRef: task.operation_ref,
        input: {
          task_ref: draft.taskRef,
          execution_state: draft.executionState,
          previous_estimated_finish_at: draft.previousEstimatedFinishAt,
          reason: reasonText,
          declared_operator: handler,
        },
      },
      { label: '登记暂停', handler },
    );
  }
  async function submitCancelPause(pauseRef) {
    if (locked) return;
    await progress.submit(
      { action: 'cancel_pause', operationRef: task.operation_ref, pauseRef },
      { label: '取消暂停', handler: null },
    );
  }
  const pauseReason = [
    task.batch_pinned ? '这批已钉死，请先解除钉死' : '',
    p.remaining_quantity === 0 ? '已完成全部计划件数，请补齐完工报工或核对数量' : '',
  ]
    .filter(Boolean)
    .join('；');
  return (
    <div className="field-progress" data-field-progress>
      <div className="field-progress-actions wb-action-row">
        <Button
          icon="clock-3"
          data-field-action="finish-estimate"
          disabled={locked || mode === 'eta'}
          reason={hasOpenPause ? '当前已登记暂停，请先取消暂停再填预计完工。' : ''}
          onClick={openEta}
        >
          填预计完工
        </Button>
        {openPauseRef !== null ? (
          <Button
            icon="rotate-ccw"
            data-field-action="cancel-pause"
            disabled={locked}
            busy={progress.busy && mode === null}
            onClick={() => submitCancelPause(openPauseRef)}
          >
            取消暂停
          </Button>
        ) : (
          <Button
            icon="minus"
            data-field-action="pause"
            disabled={locked || mode === 'pause'}
            reason={pauseReason}
            onClick={openPause}
          >
            登记暂停
          </Button>
        )}
      </div>
      {cancelError && (
        <div ref={cancelFeedbackRef} data-field-cancel-pause-error>
          <ErrorBox error={cancelError} />
        </div>
      )}
      {mode === 'eta' && (
        <form ref={formRef} className="field-progress-form" data-field-eta-form noValidate onSubmit={submitEta}>
          <Field label="预计完工时间" path="estimated_finish_at" error={etaError} required>
            <input
              type="text"
              data-picker-type="factory-local"
              aria-label="预计完工时间"
              placeholder="2026-12-05 18:00:00"
              value={draft.value}
              disabled={locked}
              onChange={(event) => changeField('value', event.target.value, 'finish_estimate')}
            />
          </Field>
          <Field label="经办人" path="declared_operator" error={etaError} required>
            <input
              type="text"
              aria-label="预计完工经办人"
              value={draft.operator}
              disabled={locked}
              onChange={(event) => changeField('operator', event.target.value, 'finish_estimate')}
            />
          </Field>
          <ErrorBox ref={formFeedbackRef} error={etaError} excludePaths={ETA_FIELD_PATHS} />
          <div className="wb-actions">
            <Button disabled={progress.locked} onClick={() => cancelDraft('finish_estimate')}>
              取消
            </Button>
            <Button icon="save" type="submit" className="btn primary" disabled={locked} busy={progress.busy}>
              保存预计完工
            </Button>
          </div>
        </form>
      )}
      {mode === 'pause' && (
        <form ref={formRef} className="field-progress-form" data-field-pause-form noValidate onSubmit={submitPause}>
          <Field label="暂停原因" path="reason" error={pauseError} required>
            <input
              type="text"
              aria-label="暂停原因"
              placeholder="如：等夹具、临时换急单"
              value={draft.value}
              disabled={locked}
              onChange={(event) => changeField('value', event.target.value, 'register_pause')}
            />
          </Field>
          <Field label="经办人" path="declared_operator" error={pauseError} required>
            <input
              type="text"
              aria-label="暂停登记经办人"
              value={draft.operator}
              disabled={locked}
              onChange={(event) => changeField('operator', event.target.value, 'register_pause')}
            />
          </Field>
          <ErrorBox ref={formFeedbackRef} error={pauseError} excludePaths={PAUSE_FIELD_PATHS} />
          <div className="wb-actions">
            <Button disabled={progress.locked} onClick={() => cancelDraft('register_pause')}>
              取消
            </Button>
            <Button icon="check" type="submit" className="btn primary" disabled={locked} busy={progress.busy}>
              确认登记暂停
            </Button>
          </div>
        </form>
      )}
    </div>
  );
}
// listReady / listReadSeq / listSourceStamp / scope 由宿主列表读取提供：详情读取按 taskRef + 父戳保留展示值，
// 仅接收与父列表同戳的结果（matchedResult / matchedShown），切戳或异戳时绝不同时显示两套进度或用旧写依据提交。
// 详情异戳或返回 409 task_filtered_out 时，先撤销可写性并由宿主执行任务级单次自动重读对齐；二次失配或网络失败显示手动重试。
function FieldDetail({
  taskRef,
  scope,
  returnContext,
  listReady,
  listReadSeq,
  listSourceStamp,
  listFailed,
  listError,
  command,
  editor,
  retained,
  taskFilteredOut,
  taskDeleted,
  reportRetired,
  onTaskStatus,
  onLocateFilteredTask,
  onDraft,
  onEdit,
  onCloseEditor,
  onNavigate,
  nextDraft,
  onContinueReady,
  onAutoSync,
  onRefresh,
  isCurrentOfficial,
  refreshing,
  progress,
}) {
  const [historyRef, setHistoryRef] = React.useState(null);
  const [timeline, setTimeline] = React.useState(false);
  const detail = React.useRef(null);
  const statusErrorRef = React.useRef(null);
  const progressLocked = progress.locked;
  const request = useQuery((signal) => FieldAPI.detail(taskRef, scope, signal), [taskRef, scope, listReadSeq], {
    enabled: listReady,
    keep: listSourceStamp ? taskRef + '|' + listSourceStamp : taskRef,
  });
  const resultStamp = request.result ? request.result.meta.source_stamp : null;
  const shownStamp = request.shown ? request.shown.meta.source_stamp : null;
  const stampMismatch = Boolean(request.result && listSourceStamp && resultStamp !== listSourceStamp);
  const matchedResult = request.result && listSourceStamp && resultStamp === listSourceStamp ? request.result : null;
  const matchedShown = request.shown && listSourceStamp && shownStamp === listSourceStamp ? request.shown : null;
  const filteredOutError = Boolean(request.error && request.error.code === 'task_filtered_out');
  const needsSync = Boolean(!refreshing && listReady && !request.loading && (stampMismatch || filteredOutError));
  const syncBlocked = command.busy || command.phase === 'done' || progressLocked;
  const [autoSyncAttempted, setAutoSyncAttempted] = React.useState(false);
  const autoSyncPending = Boolean(needsSync && !syncBlocked && !autoSyncAttempted);

  const [detailVersion, setDetailVersion] = React.useState(0);
  const seenDetailResultRef = React.useRef(matchedResult);
  React.useLayoutEffect(() => {
    if (!matchedResult) return;
    if (autoSyncAttempted) setAutoSyncAttempted(false);
    if (matchedResult === seenDetailResultRef.current) return;
    const hadPrevious = seenDetailResultRef.current !== null;
    seenDetailResultRef.current = matchedResult;
    if (hadPrevious) setDetailVersion((value) => value + 1);
  }, [matchedResult, autoSyncAttempted]);
  React.useEffect(() => {
    if (!autoSyncPending) return;
    setAutoSyncAttempted(true);
    onAutoSync(taskRef);
  }, [autoSyncPending, onAutoSync, taskRef]);
  function handleManualRefresh() {
    onRefresh(() => setAutoSyncAttempted(false));
  }
  const waiting = (!listReady && !listFailed) || refreshing || request.loading || autoSyncPending;
  const current = matchedResult?.data.task,
    reading = refreshing || !current;
  const task = matchedShown && matchedShown.data.task,
    p = task && task.execution;
  const report = task && editor && p.reports.find((row) => row.report_ref === editor.reportRef);
  const missingOriginal = Boolean(task && editor && editor.reportRef && !report);
  const isReportRetired = Boolean(editor && editor.reportRef && (missingOriginal || reportRetired));
  const syncError = stampMismatch
    ? failure('现场记录已更新，当前列表与详情数据不一致，请点「刷新详情」重新核对。', { code: 'snapshot_stale' })
    : null;
  const displayError = request.error || syncError || listError;
  React.useLayoutEffect(() => {
    if (waiting) return;
    if (current) {
      onTaskStatus({ taskFilteredOut: false, taskDeleted: false, reportRetired: Boolean(missingOriginal) });
      return;
    }
    if (!request.error || request.error.name === 'AbortError') return;
    if (request.error.code === 'task_filtered_out') {
      onTaskStatus({ taskFilteredOut: true, taskDeleted: false });
    } else if (isEntityNotFound(request.error)) {
      onTaskStatus({ taskFilteredOut: false, taskDeleted: true });
    }
  }, [waiting, current, missingOriginal, request.error, onTaskStatus]);
  React.useEffect(() => {
    if (!nextDraft || waiting || refreshing) return;
    if (current) onContinueReady(current);
    else if (request.error || stampMismatch || listFailed) onContinueReady(null);
  }, [nextDraft, waiting, refreshing, current, request.error, stampMismatch, listFailed, onContinueReady]);
  React.useEffect(() => {
    if (!current || !detail.current || editor || nextDraft) return;
    // Only bring the detail into view when it is off screen; scrolling an already visible detail pushed the toolbar away.
    const box = detail.current.getBoundingClientRect();
    const bounds = detail.current.closest('.page-content').getBoundingClientRect();
    if (box.top < bounds.top || box.top > bounds.bottom - 120)
      detail.current.scrollIntoView({ block: 'start', inline: 'nearest' });
  }, [current, editor, nextDraft]);
  const keepVoidEditor = Boolean(
    editor && editor.action === 'report_void' && !taskDeleted && !taskFilteredOut && !isReportRetired,
  );
  const loadingText =
    autoSyncPending || (refreshing && (stampMismatch || filteredOutError))
      ? '正在同步最新现场记录…'
      : '正在读取逐次报工…';
  const statusBox = task ? null : waiting ? (
    editor ? (
      <div className="field-note" role="status">
        {loadingText}
        <Button onClick={onCloseEditor} disabled={command.busy}>
          取消暂存编辑
        </Button>
      </div>
    ) : (
      <div className="field-note" role="status">
        {loadingText}
      </div>
    )
  ) : (
    <div ref={statusErrorRef} className="field-error">
      <ErrorBox error={displayError} />
      <Button icon="refresh-cw" onClick={handleManualRefresh} disabled={command.busy || progressLocked}>
        刷新详情
      </Button>
      {editor && filteredOutError && (
        <Button className="btn primary" onClick={onLocateFilteredTask} disabled={command.busy}>
          保留草稿并定位该任务
        </Button>
      )}
      {editor && (
        <Button onClick={onCloseEditor} disabled={command.busy}>
          {filteredOutError ? '放弃暂存草稿' : '取消暂存编辑'}
        </Button>
      )}
    </div>
  );
  useFormErrorReveal({
    error: displayError,
    scopeRef: statusErrorRef,
    feedbackRef: statusErrorRef,
    active: Boolean(statusBox && !waiting && displayError),
  });
  if (statusBox && !keepVoidEditor) return statusBox;
  return (
    <section
      ref={detail}
      className="field-detail"
      aria-label={task ? '逐次报工 ' + task.batch_id : '逐次报工'}
      aria-busy={statusBox ? waiting : reading}
    >
      {statusBox || (
        <>
          <div className="field-detail-heading">
            <h3 className="field-detail-title">
              {task.batch_id} · {task.operation_label}
            </h3>
            <State value={p.execution_state} />
            <div className="wb-actions wb-action-row">
              <Button icon="clock-3" aria-expanded={timeline} onClick={() => setTimeline((value) => !value)}>
                作业时间线
              </Button>
              <Button
                icon="plus"
                disabled={command.busy || !!editor || !!nextDraft || taskDeleted || progressLocked || reading}
                reason={C.blocked(p, 'create')}
                onClick={() => onEdit({ taskRef, action: 'create' })}
              >
                新增本次报工
              </Button>
              {/* 跳现场实际甘特直接按单任务（plan_ref + task_ref）下推定位，不带现场按排程行筛的条件，
            也避免整版报工超限时打不开目标任务；现场原筛选完整留在 return_to 里，返回时照原样恢复。 */}
              <Button
                icon="chart-gantt"
                disabled={command.busy || !!editor || progressLocked || reading}
                onClick={() =>
                  onNavigate(
                    'fieldgantt',
                    {
                      plan_ref: task.plan_ref,
                      task_ref: taskRef,
                      operation_ref: task.operation_ref,
                      scope: { plan_ref: task.plan_ref, task_ref: taskRef },
                      return_to: { view: 'field', context: returnContext },
                    },
                    { locateBoard: true },
                  )
                }
              >
                现场实际甘特
              </Button>
            </div>
            {p.open_pause && (
              <span className="field-note" data-field-pause-status>
                暂停中（{C.date(p.open_pause.paused_at)} · {p.open_pause.reason}）
              </span>
            )}
            {!p.open_pause && p.finish_estimate && (
              <span className="field-note" data-field-eta-status>
                预计完工：{C.date(p.finish_estimate)}
              </span>
            )}
            {p.closed_out_maintenance && (
              <span className="field-note" data-field-closed-out-maintenance>
                {task.processing_hours_applicable === false
                  ? '已结案 · 仅可维护备注'
                  : '已结案 · 仅可补齐空备注或更正工时与备注'}
              </span>
            )}
            <span className="field-note">
              计划应做 {C.quantity(task.quantity)} 件 · 批次 {C.quantity(task.batch_quantity)} 件
            </span>
            {ArrangementExecutor.isExternal(task.source) && (
              <span className="field-note">{ArrangementExecutor.supplierText(task.planned_supplier_label)}</span>
            )}
          </div>
          {isCurrentOfficial && task.source !== 'external' && ['started', 'partial'].includes(p.execution_state) && (
            <ProgressPanel
              task={task}
              p={p}
              progress={progress}
              disabled={command.busy || !!editor || !!nextDraft || taskDeleted || reading}
            />
          )}
          {timeline && <Timeline task={task} />}
          <Issues issues={p.data_gaps} />
          <div
            className="field-scroll wb-table-frame"
            data-sticky-head
            data-sticky-actions
            tabIndex="0"
            aria-label="逐次报工表格滚动区"
          >
            <table className="field-table wb-table" aria-label="逐次报工记录">
              <caption className="wb-visually-hidden">本工序每次报工的数量、实际起止、有效工时、资源和更正操作</caption>
              <colgroup>
                {['no', 'quantity', 'start', 'end', 'hours', 'resource', 'remark', 'actions'].map((key) => (
                  <col key={key} className={'field-report-col-' + key} />
                ))}
              </colgroup>
              <thead>
                <tr>
                  {[
                    '报工单号',
                    '本次数量',
                    '实际开工',
                    '本次完工',
                    '有效工时（小时）',
                    '实际设备 / 人员',
                    '备注',
                    '操作',
                  ].map((name, index) => (
                    <th key={name} scope="col" className={index === 7 ? 'wb-col-actions' : undefined}>
                      {name}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {p.reports.map((record) => (
                  <React.Fragment key={record.report_ref}>
                    <tr data-selected={report === record || historyRef === record.report_ref}>
                      <td>
                        <Button
                          className="btn link"
                          data-wb-print-value
                          title={'录入信息 ' + record.report_no}
                          aria-label={'录入信息 ' + record.report_no}
                          aria-expanded={historyRef === record.report_ref}
                          onClick={() => setHistoryRef(historyRef === record.report_ref ? null : record.report_ref)}
                        >
                          {record.report_no}
                        </Button>
                        <small>{planRelationLabels[record.recorded_plan_relation]}</small>
                      </td>
                      <td>{currentReportValue(record.completed_quantity)}</td>
                      <td>{currentReportValue(record.actual_start, C.date)}</td>
                      <td>{currentReportValue(record.actual_end, C.date)}</td>
                      <td
                        title={
                          record.processing_hours_applicable !== false && record.effective_processing_hours != null
                            ? String(record.effective_processing_hours) + ' 小时'
                            : undefined
                        }
                      >
                        {record.processing_hours_applicable === false
                          ? '不适用'
                          : currentReportValue(record.effective_processing_hours, C.hours)}
                      </td>
                      <td>
                        {actualResource(task, record.actual_machine_business_code, record.actual_machine_label)}
                        <small>
                          {actualResource(task, record.actual_operator_business_code, record.actual_operator_label)}
                        </small>
                        {record.temporary_cover && <small data-field-temporary-cover>临时顶班</small>}
                      </td>
                      <td>{currentReportValue(record.remark)}</td>
                      <td className="wb-col-actions">
                        <div className="field-report-actions">
                          {reportEdits.map(([action, label]) => (
                            <Button
                              key={action}
                              className={action === 'report_void' ? 'mini danger' : 'mini'}
                              aria-label={label + ' ' + record.report_no}
                              reasonDisplay="tooltip"
                              reason={C.blocked(record, action)}
                              disabled={command.busy || !!editor || taskDeleted || progressLocked || reading}
                              onClick={() => onEdit({ taskRef, reportRef: record.report_ref, action })}
                            >
                              {label}
                            </Button>
                          ))}
                        </div>
                      </td>
                    </tr>
                    {historyRef === record.report_ref && (
                      <tr>
                        <td colSpan="8">
                          <History record={record} />
                        </td>
                      </tr>
                    )}
                  </React.Fragment>
                ))}
                {!p.reports.length && (
                  <tr>
                    <td colSpan="8">
                      <EmptyState title="暂无逐次报工" hint="可新增本次报工。" />
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
          {taskFilteredOut && editor && (
            <div className="field-note">
              <p role="alert">正在编辑的任务状态已变化，已不在当前筛选范围内；您的暂存报工草稿已保留。</p>
              <Button className="btn primary" onClick={onLocateFilteredTask} disabled={command.busy}>
                保留草稿并定位该任务
              </Button>
              <Button onClick={onCloseEditor} disabled={command.busy}>
                放弃暂存草稿
              </Button>
            </div>
          )}
          {taskDeleted && editor && (
            <div className="field-note">
              <p role="alert">当前正在编辑的任务已不在当前计划中，暂存编辑无法继续。</p>
              <Button onClick={onCloseEditor} disabled={command.busy}>
                取消暂存编辑
              </Button>
            </div>
          )}
          {!taskFilteredOut && !taskDeleted && isReportRetired && (
            <div className="field-note">
              <p role="alert">原记录已失效，暂存编辑无法保存。请刷新后重选。</p>
              <Button onClick={onCloseEditor} disabled={command.busy}>
                取消暂存编辑
              </Button>
            </div>
          )}
        </>
      )}
      {keepVoidEditor && (
        <FieldVoidEditor
          key={'void:' + editor.reportRef}
          record={statusBox ? null : report}
          command={command}
          retained={retained}
          refreshing={reading}
          onDraft={onDraft}
          onRefresh={handleManualRefresh}
          onClose={onCloseEditor}
        />
      )}
      {!statusBox &&
        editor &&
        editor.action !== 'report_void' &&
        !taskFilteredOut &&
        !taskDeleted &&
        !isReportRetired &&
        (editor.action === 'create' || report) && (
          <FieldEditor
            key={editor.action + ':' + (editor.reportRef || taskRef)}
            task={task}
            record={report}
            action={editor.action}
            command={command}
            retained={retained}
            refreshing={reading}
            refreshVersion={detailVersion}
            onDraft={onDraft}
            onRefresh={handleManualRefresh}
            onClose={onCloseEditor}
          />
        )}
      {!statusBox && p.voided_reports.length > 0 && (
        <details className="field-note">
          <summary>已撤销报工 · {p.voided_reports.length} 条</summary>
          {p.voided_reports.map((item) => (
            <section key={item.void_fact.void_fact_ref}>
              <h4>{item.report.report_no} · 已撤销</h4>
              <p>
                {C.date(item.void_fact.recorded_at)} · {item.void_fact.local_operator}
                {item.void_fact.declared_operator ? ' · 经办人 ' + item.void_fact.declared_operator : ''} ·{' '}
                {item.void_fact.reason}
              </p>
              <p>
                原数量 {currentReportValue(item.report.completed_quantity, (value) => value + ' 件')} · 原有效工时{' '}
                {item.report.processing_hours_applicable === false
                  ? '不适用'
                  : currentReportValue(
                      item.report.effective_processing_hours,
                      (value) => WorkbenchFormat.number(value, { exact: true }) + ' 小时',
                    )}
              </p>
              <div className="field-history">
                <dl>
                  <dt>原实际起止</dt>
                  <dd>
                    {currentReportValue(item.report.actual_start, C.date)} 至{' '}
                    {currentReportValue(item.report.actual_end, C.date)}
                  </dd>
                  <dt>原设备 / 人员</dt>
                  <dd>
                    {actualResource(task, item.report.actual_machine_business_code, item.report.actual_machine_label)} /{' '}
                    {actualResource(task, item.report.actual_operator_business_code, item.report.actual_operator_label)}
                  </dd>
                  <dt>原备注</dt>
                  <dd>{currentReportValue(item.report.remark)}</dd>
                </dl>
              </div>
              <History record={item.report} />
            </section>
          ))}
        </details>
      )}
    </section>
  );
}
export { FieldDetail };
export default FieldDetail;
