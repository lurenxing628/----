import React from './shared/runtime/react.js';
import C from './FieldContract.js';
import FieldAPI from './FieldAPI.js';
import { Button, ErrorBox, Issues, State } from './FieldControls.jsx';
import WorkbenchControls from './WorkbenchControls.jsx';
import GanttPresentation from './GanttPresentation.js';
import PointContract from './PointContract.js';
import PointGanttModel from './PointGanttModel.js';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import PointGantt from './PointGantt.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat, { currentReportValue } from './WorkbenchFormat.js';
import { useQuery } from './shared/session/query.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { isEntityNotFound } from './shared/session/subject-lifecycle.js';
import { EmptyState } from './ResourceControls.jsx';
import FieldVoidEditor from './FieldVoidEditor.jsx';
import FieldEditor from './FieldEditor.jsx';

function Timeline({ task }) {
  const [selected, setSelected] = React.useState(null), [tip, setTip] = React.useState(null);
  const axisHost = React.useRef(null), [width, setWidth] = React.useState(640);
  const printing = WorkbenchControls.usePrintLayout(), V = GanttPresentation;
  const { plan, rows, axis } = React.useMemo(() => {
    const parse = value => value ? PointGanttModel.instant(value) : null;
    const planRow = { ...task, start: task.planned_start, end: task.planned_end };
    const rawRows = [{ key: 'plan', label: '计划安排', detail: '所选计划', start: planRow.start, end: planRow.end, point: PointContract.isPoint(planRow) },
      ...task.execution.reports.map(row => ({ key: row.report_ref, label: '实际报工', detail: row.report_no, start: row.actual_start, end: row.actual_end,
        point: !!row.actual_start && (!row.actual_end || row.actual_start === row.actual_end) }))].map(row => ({
      ...row, startMs: parse(row.start), endMs: parse(row.end)
    }));
    const points = rawRows.flatMap(row => [row.startMs, row.endMs]).filter(Number.isFinite);
    const bounds = PointGanttModel.bounds(Math.min(...points), Math.max(...points), rawRows.some(row => row.point));
    const piece = C.pieceLabel(task), range = bounds.end - bounds.start;
    const position = ms => (ms - bounds.start) / range * 100;
    return {
      plan: planRow,
      axis: V.axis({ ...bounds, width, viewport: width }),
      rows: rawRows.map(row => {
        const title = (row.key === 'plan' ? row.point ? '零工时工序，无资源占用。' : '计划安排' : row.point ? '报工时刻' : '实际报工时段')
          + '\n' + task.operation_label + ' · ' + piece + '\n' + row.detail + '\n' + C.date(row.start) + ' 至 ' + (row.end ? C.date(row.end) : '结束未填写');
        const left = row.startMs !== null ? position(row.startMs) : 0;
        const span = row.end ? position(row.endMs) - left : 0;
        const lines = V.taskLines({ process: task.operation_label, batch: row.detail, piece }, 'machine', span / 100 * width);
        return { ...row, title, left, span, lines };
      })
    };
  }, [task, width]);
  React.useLayoutEffect(() => {
    const measure = () => setWidth(axisHost.current.clientWidth);
    measure(); const observer = new ResizeObserver(measure); observer.observe(axisHost.current);
    return () => observer.disconnect();
  }, []);
  function hover(title, event) {
    if (!event) { setTip(null); return; }
    const rect = event.currentTarget.getBoundingClientRect();
    setTip({ title, x: rect.left, y: rect.bottom });
  }
  return <div className="field-timeline" role="region" aria-label="作业时间线" data-field-timeline>
    <div className="field-timeline-legend"><span><i className="planned" />计划安排</span><span><i className="actual" />实际报工</span><span>菱形表示零工时工序或已记录的开工时刻</span></div>
    <div className="field-timeline-axis-row"><div className="field-timeline-corner">计划 / 实际</div><div ref={axisHost} className="field-timeline-axis">
      <GanttPresentationUI.Axis axis={axis} width={width} printing={printing} /></div></div>
    {rows.map(row => {
      const { title, left, span, lines } = row;
      return <div key={row.key} className="field-timeline-row" data-field-time-kind={row.key === 'plan' ? 'plan' : 'report'}>
        <div className="field-timeline-label"><strong>{row.label}</strong><small>{row.detail}{!row.end && ' · 结束待补'}</small></div><div className="field-timeline-track">
        {axis.ticks.map(tick => <i key={tick.at} className="field-timeline-grid" style={{ left: tick.x / width * 100 + '%' }} aria-hidden="true" />)}
        {!row.start ? <span className="field-timeline-missing">实际开工待补</span> : row.point ? <PointGantt.Marker
          task={row.key === 'plan' ? plan : { task_ref: row.key, start: row.start }} x={left + '%'} top={12} title={title}
          tone={row.key === 'plan' ? 'plan' : ''} selected={selected === row.key} data-field-point={row.key === 'plan' ? 'plan' : 'report'}
          data-task-ref={task.task_ref} data-report-ref={row.key === 'plan' ? undefined : row.key}
          onSelect={() => setSelected(row.key)} onHover={event => hover(title, event)} onFocus={event => hover(title, event)} onBlur={() => setTip(null)} />
          : <button type="button" className={'field-timeline-bar ' + (row.key === 'plan' ? 'planned' : 'actual')} style={{ left: left + '%', width: span + '%' }}
            aria-label={title} aria-pressed={selected === row.key} title={title} onClick={() => setSelected(row.key)}
            onMouseEnter={event => hover(title, event)} onMouseLeave={() => setTip(null)} onFocus={event => hover(title, event)} onBlur={() => setTip(null)}>
            {row.key !== 'plan' && lines.primary && <><strong>{lines.primary}</strong>{lines.secondary && <small>{lines.secondary}</small>}</>}</button>}
      </div></div>;
    })}
    {tip && <div className="field-point-tip" role="tooltip" style={{ left: Math.max(8, Math.min(tip.x, window.innerWidth - 336)), top: Math.max(8, Math.min(tip.y + 8, window.innerHeight - 170)) }}>{tip.title}</div>}
  </div>;
}
function History({ record }) {
  return <div className="field-history"><dl><dt>录入时间</dt><dd>{C.date(record.recorded_at)}</dd><dt>记录人</dt><dd>{C.display(record.local_operator)}</dd><dt>经办人</dt><dd>{C.display(record.declared_operator)}</dd><dt>录入来源</dt><dd>{WorkbenchTerms.report_sources[record.source]}</dd></dl>
      <WorkbenchReference entries={{ '报工编号': record.report_ref, '报工版本编号': record.revision_ref }} />
      {record.correction_history.map((item, index) => <div key={index}><strong>{C.reportActions[item.action]}</strong> {C.date(item.recorded_at)} · {item.reason}
        {item.before && <dl>{C.fields.filter(key => item.before[key] !== item.after[key]).map(key => <React.Fragment key={key}><dt>{({ completed_quantity: '数量', effective_processing_hours: '有效工时', actual_start: '实际开工', actual_end: '本次完工', actual_machine_ref: '实际设备', actual_operator_ref: '实际人员', remark: '备注' })[key]}</dt><dd>{key.endsWith('_ref') ? '资源已更正' : WorkbenchFormat.reportRevisionValue(key, item.before[key]) + ' → ' + WorkbenchFormat.reportRevisionValue(key, item.after[key])}</dd></React.Fragment>)}</dl>}</div>)}</div>;
}
const planRelationLabels = { current: '按本计划录入', earlier: '按旧计划录入', later: '按后续计划录入' };
function FieldDetail({ taskRef, scope, returnContext, snapshot, parentError, revision, command, editor, retained, guardOwner, taskOutOfScope, reportRetired, onTaskStatus, onDraft, onEdit, onCloseEditor, onDone, onNavigate, nextDraft, onContinueReady, onRefresh }) {
  const [historyRef, setHistoryRef] = React.useState(null);
  const [timeline, setTimeline] = React.useState(false);
  const detail = React.useRef(null);
  const request = useQuery(signal => FieldAPI.detail(taskRef, { ...scope, snapshot_ref: snapshot }, signal), [taskRef, scope, snapshot, revision], { enabled: Boolean(snapshot) });
  // 这道工序的写入依据只来自本详情读取：任务与每条报工的写票都随这次读取供给编辑器，能否发起新写入只问 basis。
  const basis = useWriteBasis(command.ledger, request.result);
  const waiting = (!snapshot && !parentError) || request.loading;
  const task = basis.current && basis.current.data.task, p = task && task.execution;
  const report = task && editor && p.reports.find(row => row.report_ref === editor.reportRef);
  const missingOriginal = Boolean(task && editor && editor.reportRef && !report);
  const isReportRetired = Boolean(editor && editor.reportRef && (missingOriginal || reportRetired));
  React.useLayoutEffect(() => {
    if (waiting) return;
    if (task) {
      onTaskStatus({ taskOutOfScope: false, reportRetired: Boolean(missingOriginal) });
      return;
    }
    if (!request.error || request.error.name === 'AbortError') return;
    if (isEntityNotFound(request.error)) onTaskStatus({ taskOutOfScope: true });
  }, [waiting, task, missingOriginal, request.error, onTaskStatus]);
  React.useEffect(() => {
    if (!nextDraft || waiting) return;
    if (task) onContinueReady(task);
    else if (request.error || parentError) onContinueReady(null);
  }, [nextDraft, waiting, task, request.error, parentError, onContinueReady]);
  React.useEffect(() => {
    if (!task || !detail.current || editor || nextDraft) return;
    // Only bring the detail into view when it is off screen; scrolling an already visible detail pushed the toolbar away.
    const box = detail.current.getBoundingClientRect();
    if (box.top < 0 || box.top > window.innerHeight - 120) detail.current.scrollIntoView({ block: 'start', inline: 'nearest' });
  }, [task, editor, nextDraft]);
  if (waiting) return editor
    ? <div className="field-note" role="status">正在读取逐次报工…<Button onClick={onCloseEditor} disabled={command.busy}>取消暂存编辑</Button></div>
    : <div className="field-note" role="status">正在读取逐次报工…</div>;
  if (!task) {
    const detailError = request.error || parentError;
    return <div className="field-error"><ErrorBox error={detailError} /><Button icon="refresh-cw" onClick={() => !snapshot || (detailError && detailError.code === 'snapshot_stale') ? onRefresh() : request.reload()} disabled={command.busy}>刷新详情</Button>
      {editor && <Button onClick={onCloseEditor} disabled={command.busy}>取消暂存编辑</Button>}</div>;
  }
  return <section ref={detail} className="field-detail" aria-label={'逐次报工 ' + task.batch_id}>
    <div className="field-detail-heading"><h3 className="field-detail-title">{task.batch_id} · {task.operation_label} · {C.pieceLabel(task)}</h3><State value={p.execution_state} />{p.closed_out_maintenance && <span className="field-note" data-field-closed-out-maintenance>已结案 · 仅可维护工时与备注</span>}<span className="field-note">计划应做 {C.quantity(task.quantity)} 件 · 批次 {C.quantity(task.batch_quantity)} 件{task.quantity_reason ? ' · ' + C.quantityReasons[task.quantity_reason] : ''}</span>
      <Button icon="clock-3" aria-expanded={timeline} onClick={() => setTimeline(value => !value)}>作业时间线</Button>
      <Button icon="plus" disabled={command.busy || !!editor || !!nextDraft || taskOutOfScope} reason={p.execution_state === 'complete' ? '工序已完工，请补齐原记录或做更正。' : C.blocked(p.write_context, 'create')} onClick={() => onEdit({ taskRef, action: 'create' })}>新增本次报工</Button>
      {/* 跳现场实际甘特直接按单任务（plan_ref + task_ref）下推定位，不带现场按排程行筛的条件，
        也避免整版报工超限时打不开目标任务；现场原筛选完整留在 return_to 里，返回时照原样恢复。 */}
      <Button icon="chart-gantt" disabled={command.busy || !!editor} onClick={() => onNavigate('fieldgantt', { plan_ref: task.plan_ref, task_ref: taskRef,
        operation_ref: task.operation_ref, scope: { plan_ref: task.plan_ref, task_ref: taskRef }, return_to: { view: 'field', context: returnContext } })}>现场实际甘特</Button></div>
    {timeline && <Timeline task={task} />}
    <Issues issues={p.data_gaps} />
    <div className="field-scroll wb-table-frame" data-sticky-head data-sticky-actions tabIndex="0" aria-label="逐次报工表格滚动区"><table className="field-table wb-table" aria-label="逐次报工记录"><caption className="wb-visually-hidden">本工序每次报工的数量、实际起止、有效工时、资源和更正操作</caption><colgroup>{['no', 'quantity', 'start', 'end', 'hours', 'resource', 'remark', 'actions'].map(key => <col key={key} className={'field-report-col-' + key} />)}</colgroup>
      <thead><tr>{['报工编号', '本次数量', '实际开工', '本次完工', '有效工时（小时）', '实际设备 / 人员', '备注', '操作'].map((name, index) => <th key={name} scope="col" className={index === 7 ? 'wb-col-actions' : undefined}>{name}</th>)}</tr></thead>
      <tbody>{p.reports.map(record => <React.Fragment key={record.report_ref}><tr><td>{record.report_no}<small>{planRelationLabels[record.recorded_plan_relation]}</small><Button icon="history" aria-label={'录入信息 ' + record.report_no} aria-expanded={historyRef === record.report_ref} onClick={() => setHistoryRef(historyRef === record.report_ref ? null : record.report_ref)} /></td>
        <td>{currentReportValue(record.completed_quantity)}</td><td>{currentReportValue(record.actual_start, C.date)}</td><td>{currentReportValue(record.actual_end, C.date)}</td><td>{currentReportValue(record.effective_processing_hours, C.hours)}</td>
        <td>{currentReportValue(record.actual_machine_label)}<small>{currentReportValue(record.actual_operator_label)}</small></td><td>{currentReportValue(record.remark)}</td><td className="wb-col-actions"><div className="field-report-actions">
          <Button icon="file-plus" aria-label={'补齐 ' + record.report_no} reasonDisplay="tooltip" reason={C.blocked(record.write_context, 'supplement')} disabled={command.busy || !!editor || taskOutOfScope} onClick={() => onEdit({ taskRef, reportRef: record.report_ref, action: 'supplement' })} />
          <Button icon="square-pen" aria-label={'更正 ' + record.report_no} reasonDisplay="tooltip" reason={C.blocked(record.write_context, 'correct')} disabled={command.busy || !!editor || taskOutOfScope} onClick={() => onEdit({ taskRef, reportRef: record.report_ref, action: 'correct' })} />
          <Button icon="rotate-ccw" aria-label={'撤销 ' + record.report_no} reasonDisplay="tooltip" reason={C.blocked(record.write_context, 'report_void')} disabled={command.busy || !!editor || taskOutOfScope} onClick={() => onEdit({ taskRef, reportRef: record.report_ref, action: 'report_void' })}>撤销</Button></div></td></tr>{historyRef === record.report_ref && <tr><td colSpan="8"><History record={record} /></td></tr>}</React.Fragment>)}
        {!p.reports.length && <tr><td colSpan="8"><EmptyState title="暂无逐次报工" hint="可新增本次报工。" /></td></tr>}</tbody></table></div>
    {taskOutOfScope && editor && <div className="field-note"><p role="alert">当前正在编辑的任务已不在当前筛选范围内，暂存编辑无法继续。</p><Button onClick={onCloseEditor} disabled={command.busy}>取消暂存编辑</Button></div>}
    {!taskOutOfScope && isReportRetired && <div className="field-note"><p role="alert">原记录已失效，暂存编辑无法保存。请刷新后重选。</p><Button onClick={onCloseEditor} disabled={command.busy}>取消暂存编辑</Button></div>}
    {editor && !taskOutOfScope && !isReportRetired && editor.action === 'report_void' && report && <FieldVoidEditor key={'void:' + editor.reportRef} record={report} command={command} retained={retained} guardOwner={guardOwner} onDraft={onDraft} onRefresh={onRefresh} onClose={onCloseEditor} onDone={onDone} />}
    {editor && editor.action !== 'report_void' && !taskOutOfScope && !isReportRetired && (editor.action === 'create' || report) && <FieldEditor key={editor.action + ':' + (editor.reportRef || taskRef)} task={task} record={report} action={editor.action} basis={basis} command={command} retained={retained} onDraft={onDraft} onRefresh={onRefresh} onClose={onCloseEditor} onDone={onDone} />}
    {p.voided_reports.length > 0 && <details className="field-note"><summary>已撤销报工 · {p.voided_reports.length} 条</summary>{p.voided_reports.map(item => <section key={item.void_fact.void_fact_ref}>
      <h4>{item.report.report_no} · 已撤销</h4><p>{C.date(item.void_fact.recorded_at)} · {item.void_fact.local_operator}{item.void_fact.declared_operator ? ' · 经办人 ' + item.void_fact.declared_operator : ''} · {item.void_fact.reason}</p>
      <p>原数量 {currentReportValue(item.report.completed_quantity, value => value + ' 件')} · 原有效工时 {currentReportValue(item.report.effective_processing_hours, value => C.hours(value) + ' 小时')}</p>
      <div className="field-history"><dl><dt>原实际起止</dt><dd>{currentReportValue(item.report.actual_start, C.date)} 至 {currentReportValue(item.report.actual_end, C.date)}</dd>
        <dt>原设备 / 人员</dt><dd>{currentReportValue(item.report.actual_machine_label)} / {currentReportValue(item.report.actual_operator_label)}</dd><dt>原备注</dt><dd>{currentReportValue(item.report.remark)}</dd></dl></div><History record={item.report} />
    </section>)}</details>}
  </section>;
}
export { FieldDetail };
export default FieldDetail;
