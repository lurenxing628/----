import React from './shared/runtime/react.js';
import M from './ActualGanttModel.js';
import PlanGanttModel from './PlanGanttModel.js';
import { Button } from './ResourceControls.jsx';
import ActualGanttWindow from './ActualGanttWindow.js';
import PointGantt from './PointGantt.jsx';
import PointContract from './PointContract.js';
import ActualGanttCanvas from './ActualGanttCanvas.jsx';
import GanttGraphLayer from './GanttGraphLayer.jsx';
import Hours from './shared/hours.js';
import { currentReportValue } from './WorkbenchFormat.js';

function emptyReports(row, mode) {
  const execution = row.item.execution;
  if (mode !== 'batch') {
    const resource = M.views[mode];
    if (execution.reports.length) {
      const field = 'actual_' + mode + '_ref',
        bound = execution.reports.some((report) => report[field]);
      const unbound = execution.reports.some((report) => !report[field]);
      return (
        '本' +
        resource +
        '暂无报工；报工在' +
        (bound ? '其他' + resource + (unbound ? '及' : '') : '') +
        (unbound ? '“' + resource + '未填写”分组' : '下')
      );
    }
    return '本' + resource + '暂无报工';
  }
  return '暂无实际报工';
}
function Bar({
  mark,
  row,
  visibleMarks,
  model,
  width,
  printing,
  selected,
  active,
  onSelect,
  onHover,
  onOverlap,
  onFocusMark,
  onStep,
  canvasPainted,
}) {
  const box = ActualGanttWindow.markBox(mark, model, width),
    { x, size } = box;
  const kind = { actual: 'act', plan: 'plan' }[mark.kind];
  const critical = active.critical.has(row.item.task.task_ref),
    related = active.related.has(row.item.task.task_ref);
  const title = M.markTitle(mark, row.item, model.labels, critical);
  const emphasis = {
    'data-gantt-critical': critical || undefined,
    'data-gantt-related': related || undefined,
    'data-gantt-muted': (active.target && !critical && !related) || undefined,
  };
  const focusKey = row.key + '::' + mark.key;
  function atPointer(event) {
    const track = event.currentTarget.closest('.fg-track').getBoundingClientRect();
    return ActualGanttWindow.hitMarks(
      visibleMarks,
      model,
      width,
      0,
      event.clientX - track.left,
      event.clientY - track.top,
    );
  }
  function hover(event) {
    if (!event) {
      onHover(null);
      return;
    }
    const rect = event.currentTarget.getBoundingClientRect();
    if (event.type === 'focus') {
      onHover({ item: row.item, report: mark.report, title, x: rect.right, y: rect.top });
      return;
    }
    const hits = atPointer(event);
    if (!hits.length) {
      onHover(null);
      return;
    }
    if (hits.length === 1) {
      onHover({
        item: row.item,
        report: hits[0].report,
        title: M.markTitle(hits[0], row.item, model.labels, critical),
        x: rect.right,
        y: rect.top,
      });
      return;
    }
    onHover({ item: row.item, report: null, row, marks: hits, x: event.clientX, y: event.clientY });
  }
  function handleClick(event) {
    if (event.detail === 0) {
      onFocusMark(row.key, mark.key);
      onSelect(row.item, mark.report);
      return;
    }
    const hits = atPointer(event);
    if (hits.length === 1) {
      onFocusMark(row.key, hits[0].key);
      onSelect(row.item, hits[0].report);
    } else if (hits.length >= 2) {
      onHover(null);
      onOverlap({ row, marks: hits, x: event.clientX, y: event.clientY, trigger: event.currentTarget });
    }
  }
  function handleFocus(event) {
    onFocusMark(row.key, mark.key);
    hover(event);
  }
  const keyDown = (event) => onStep(event, row, row.marks.indexOf(mark));
  const span = model.end - model.start;
  if (mark.kind === 'plan-point' || mark.kind === 'point')
    return (
      <PointGantt.Marker
        {...emphasis}
        task={mark.report ? { task_ref: mark.report.report_ref, start: mark.report.actual_start } : row.item.task}
        x={printing ? ((mark.start - model.start) / span) * 100 + '%' : x}
        top={mark.y}
        title={title}
        tone={(mark.kind === 'plan-point' ? 'plan' : '') + (canvasPainted ? ' fg-canvas-point' : '')}
        selected={selected}
        data-actual-mark={mark.kind}
        data-actual-focus-key={focusKey}
        data-report-ref={mark.report && mark.report.report_ref}
        data-task-ref={row.item.task.task_ref}
        onSelect={handleClick}
        onHover={hover}
        onFocus={handleFocus}
        onBlur={() => onHover(null)}
        onKeyDown={keyDown}
      />
    );
  const outerStyle = printing
    ? {
        left: (box.paintLeft / width) * 100 + '%',
        width: (box.paintWidth / width) * 100 + '%',
        top: mark.y,
        height: mark.height,
      }
    : { left: box.hitLeft, width: box.hitWidth, top: mark.y, height: mark.height };
  const faceStyle = printing ? { left: 0, width: '100%' } : { left: box.faceLeft, width: box.paintWidth };
  return (
    <button
      type="button"
      className={'fg-mark fg-' + kind}
      {...emphasis}
      data-actual-mark={mark.kind}
      data-actual-focus-key={focusKey}
      data-report-ref={mark.report && mark.report.report_ref}
      data-task-ref={row.item.task.task_ref}
      data-duration-ms={mark.end - mark.start}
      data-duration-width={size}
      style={outerStyle}
      title={title}
      aria-label={title}
      aria-pressed={selected}
      onClick={handleClick}
      onMouseEnter={hover}
      onMouseMove={hover}
      onMouseLeave={() => onHover(null)}
      onFocus={handleFocus}
      onBlur={() => onHover(null)}
      onKeyDown={keyDown}
    >
      <span className="fg-mark-face" style={faceStyle}>
        {size >= 55 && mark.kind !== 'plan' && (
          <>
            <span>{mark.report.report_no}</span>
            {size >= 150 && (
              <span>
                {currentReportValue(mark.report.completed_quantity, (value) => M.number(value) + ' 件') +
                  (M.processingHoursApply(row.item)
                    ? ' · ' + currentReportValue(mark.report.effective_processing_hours, M.hours)
                    : '')}
              </span>
            )}
          </>
        )}
      </span>
    </button>
  );
}
function Rows({
  model,
  view,
  width,
  viewport,
  left,
  top,
  height,
  labelWidth,
  dense,
  printing = false,
  printRowPaths = null,
  geometry = null,
  cursor = null,
  active,
  onSelect,
  onHover,
  onOverlap,
  onChainTarget,
  onFocusMark,
  onStep,
  patch,
}) {
  const scale = width / (model.end - model.start),
    nowX = (model.asOf - model.start) * scale;
  // 冻结列标识整道工序。逐次报工只高亮对应标记，未指定报工时才选中整道。
  const { selected, report = null } = view;
  const markSelected = React.useCallback(
    (row, mark) => row.item.task.task_ref === selected && (report === null || mark.report?.report_ref === report),
    [selected, report],
  );
  const visible = React.useMemo(() => {
    const rows = printing
      ? model.rows
      : PlanGanttModel.visibleRows(model.rows, Math.max(0, top - 100), top + height + 100);
    return rows.map((row) => ({
      row,
      visibleMarks:
        row.kind === 'group'
          ? []
          : printing
            ? row.marks
            : M.visibleMarks(row.marks, model.start, scale, left, viewport),
    }));
  }, [model, printing, top, height, width, left, viewport]);
  const ticks = React.useMemo(
    () => PlanGanttModel.ticks(model.start, model.end, width, left, viewport),
    [model.start, model.end, width, left, viewport],
  );
  return (
    <>
      {visible.map(({ row, visibleMarks }) => {
        // 打印态行在文档流里铺开，执行主体等说明折行时行随内容长高（minHeight），不裁掉同一标签里的其余说明；屏幕态按虚拟滚动定高定位。
        const style = printing
          ? { minHeight: row.height }
          : { top: row.top + 52, height: row.height, width: width + labelWidth };
        if (row.kind === 'group') {
          const isCollapsed = row.group.collapsed;
          return (
            <div key={row.key} className="fg-virtual-row fg-group-row" style={style} data-resource={row.group.id}>
              <div className="fg-frozen">
                <Button
                  className="fg-icon-button"
                  icon={isCollapsed ? 'chevron-right' : 'chevron-down'}
                  aria-label={(isCollapsed ? '展开 ' : '折叠 ') + row.group.label}
                  aria-expanded={!isCollapsed}
                  onClick={() => patch({ collapsed: { ...view.collapsed, [row.group.id]: !isCollapsed } })}
                />
                <strong className="fg-resource-label" title={row.group.label}>
                  {row.group.label}
                </strong>
              </div>
              <div className="fg-group-summary">
                {row.group.members.size} 道工序 · {row.group.reportCount} 次报工 ·{' '}
                {row.group.hours.known === null
                  ? row.group.hours.unknown
                    ? '本组报工未填写有效工时'
                    : '本组暂无逐次报工工时'
                  : '已知有效工时 ' + M.hours(Hours.hoursNumber(row.group.hours.known))}
                {row.group.hours.unknown ? ' · ' + row.group.hours.unknown + ' 条工时待补' : ''}
              </div>
              {printing && printRowPaths && geometry && (
                <GanttGraphLayer.Lines
                  geometry={geometry}
                  paths={printRowPaths.get(row.key)}
                  width={width}
                  height={row.height}
                  labelWidth={labelWidth}
                  rowTop={row.top}
                />
              )}
            </div>
          );
        }
        const { item } = row,
          e = item.execution,
          t = item.task,
          marks = row.marks;
        const emptyText = row.kind === 'actual' && !row.reports.length ? emptyReports(row, view.mode) : '';
        const missingStart = row.kind === 'actual' && row.reports.some((r) => !r.actual_start);
        const renderMark = (mark, canvasPainted = false) => (
          <Bar
            key={mark.key}
            {...{
              mark,
              row,
              visibleMarks,
              model,
              width,
              printing,
              active,
              onSelect,
              onHover,
              onOverlap,
              onFocusMark,
              onStep,
              canvasPainted,
            }}
            selected={markSelected(row, mark)}
          />
        );
        const point = PointContract.isPoint(t);
        const reportCaption =
          row.kind === 'remaining'
            ? point
              ? '零工时工序已安排 · 完成待确认'
              : ''
            : row.reports.length
              ? row.reports.length +
                ' 次报工' +
                (row.trackCount > 1 ? ' · 分行 ' + row.track + '/' + row.trackCount : '') +
                (missingStart ? ' · 本次开工待补' : '')
              : emptyText;
        const timing = row.kind !== 'remaining' ? M.deadlines(item) : null,
          deviation = row.kind !== 'remaining' ? M.finishDeviation(item) : '';
        return (
          <div
            key={row.key}
            className={'fg-virtual-row' + (view.selected === t.task_ref ? ' is-selected' : '')}
            data-task-row={t.task_ref}
            data-kind={row.kind}
            data-gantt-critical={active.critical.has(t.task_ref) || undefined}
            style={style}
          >
            <div className="fg-frozen">
              <button
                type="button"
                className="fg-task-select"
                aria-label={active.critical.has(t.task_ref) ? '关键工序 · ' + M.taskLabel(t) : undefined}
                title={row.executor === undefined ? M.taskLabel(t) : M.taskLabel(t) + '\n' + row.executor}
                onClick={() => onSelect(item, row.reports[0])}
                onMouseEnter={() => onChainTarget([t.task_ref])}
                onMouseLeave={() => onChainTarget(null)}
                onFocus={() => onChainTarget([t.task_ref])}
                onBlur={() => onChainTarget(null)}
              >
                {M.taskLabel(t)}
              </button>
              <span
                className="fg-row-caption"
                title={'计划应做 ' + M.number(t.quantity) + ' 件 · 批次 ' + M.number(t.batch_quantity) + ' 件'}
              >
                {row.kind === 'remaining'
                  ? '剩余数量 ' + M.number(e.remaining_quantity) + ' 件'
                  : M.states[e.execution_state] +
                    ' · 已知 ' +
                    M.number(e.known_completed_quantity) +
                    ' / 计划 ' +
                    M.number(t.quantity)}
              </span>
              {reportCaption && (
                <span className="fg-row-caption" title={emptyText || missingStart ? reportCaption : undefined}>
                  {reportCaption}
                </span>
              )}
              {row.kind !== 'remaining' && (deviation || timing.unclosed) && (
                <span
                  className="fg-row-caption"
                  title={deviation || undefined}
                  data-finish-deviation={deviation || undefined}
                >
                  {timing.unclosed ? '未完工 · 到期未确认完成' : deviation}
                </span>
              )}
              {printing && row.executor !== undefined && (
                <span className="fg-row-caption" data-actual-print-executor>
                  {row.executor}
                </span>
              )}
            </div>
            <div className="fg-track" style={{ width }}>
              {ticks.map((tick) => (
                <i
                  className="fg-gridline"
                  key={tick.at}
                  style={{ left: printing ? (tick.x / width) * 100 + '%' : tick.x }}
                />
              ))}
              {nowX >= 0 && nowX <= width && (
                <i
                  className="fg-now"
                  style={{ left: printing ? (nowX / width) * 100 + '%' : nowX }}
                  aria-hidden="true"
                />
              )}
              {row.kind === 'actual' && !point && (row.baseline || row.reports.length > 0) && (
                <i
                  className="fg-baseline-end"
                  data-plan-end={t.end}
                  style={{
                    left: printing
                      ? ((row.planEnd - model.start) / (model.end - model.start)) * 100 + '%'
                      : (row.planEnd - model.start) * scale,
                  }}
                  title={'计划完工 ' + M.time(t.end)}
                  aria-hidden="true"
                />
              )}
              {marks.length > 0 &&
                (dense || marks.length > 50 ? (
                  <ActualGanttCanvas.DenseRow
                    {...{
                      row,
                      marks,
                      visibleMarks,
                      model,
                      width,
                      viewport,
                      left,
                      printing,
                      onSelect,
                      onHover,
                      onOverlap,
                      onFocusMark,
                      onStep,
                      renderMark,
                    }}
                    cursorMarkKey={cursor && cursor.rowKey === row.key ? cursor.markKey : null}
                    graphActive={active}
                    markSelected={markSelected}
                  />
                ) : (
                  visibleMarks.map((mark) => renderMark(mark))
                ))}
            </div>
            {printing && printRowPaths && geometry && (
              <GanttGraphLayer.Lines
                geometry={geometry}
                paths={printRowPaths.get(row.key)}
                width={width}
                height={row.height}
                labelWidth={labelWidth}
                rowTop={row.top}
              />
            )}
          </div>
        );
      })}
    </>
  );
}
const ActualGanttRows = Rows;
export { ActualGanttRows };
export default ActualGanttRows;
