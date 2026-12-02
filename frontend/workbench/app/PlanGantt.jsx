import React from './shared/runtime/react.js';
import M from './PlanGanttModel.js';
import F from './WorkbenchFormat.js';
import T from './WorkbenchTerms.js';
import V from './GanttPresentation.js';
import { Button, ErrorBox, Icon, Issues, TimelineZoom, timelineZoomKey } from './ResourceControls.jsx';
import { DenseRow, Overview } from './PlanGanttCanvas.jsx';
import PointContract from './PointContract.js';
import PointGantt from './PointGantt.jsx';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import WorkbenchControls from './WorkbenchControls.jsx';
import GanttGraph from './GanttGraph.js';
import PointGanttModel from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import GanttGraphLayer from './GanttGraphLayer.jsx';

const ZOOM_MAX = 1024;
function Segment({ value, options, onChange, label, disabled = false }) {
  return <div className="plan-segment" role="group" aria-label={label} onKeyDown={event => {
    if (disabled || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault(); const index = options.findIndex(([id]) => id === value);
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? options.length - 1 : (index + (event.key === 'ArrowLeft' ? -1 : 1) + options.length) % options.length;
    onChange(options[next][0]); event.currentTarget.querySelectorAll('button')[next].focus();
  }}>{options.map(([id, text]) => <Button key={id} className="plan-segment-button" disabled={disabled} aria-pressed={value === id} tabIndex={value === id ? 0 : -1} onClick={() => onChange(id)}>{text}</Button>)}</div>;
}
// 打印明细一道工序一行、一个图中编号；跨资源多段实占的工序在合并段单元格内按段成对写出段号、起止与设备人员，
// 确保长资源名折行时各段起止与设备人员仍同行对应；单段或没有实占段的写整道工序。
function PrintTasks({ items, labels, baselineLabels = labels }) {
  return <section className="plan-print-tasks" aria-label="打印任务明细"><h3>任务明细（图中编号）</h3>
    {Array.from({ length: Math.ceil(items.length / 10) }, (_, chunk) => <table key={chunk} className="plan-print-table plan-print-chunk">
      <colgroup><col style={{ width: '8%' }} /><col style={{ width: '27%' }} /><col style={{ width: '22%' }} /><col style={{ width: '25%' }} /><col style={{ width: '18%' }} /></colgroup>
      <thead><tr>{['编号', '批次 / 分件', '工序', '开始 / 结束', '设备 / 人员'].map(label => <th key={label}>{label}</th>)}</tr></thead>
      <tbody>{items.slice(chunk * 10, (chunk + 1) * 10).map(({ task, baseline }, index) => {
        const segments = task.occupied_segments.length > 1 ? task.occupied_segments : null, rowLabels = baseline ? baselineLabels : labels;
        return <tr key={SegmentLaneModel.barKey(task.task_ref, null, baseline)} data-plan-print-task={task.task_ref} data-before={baseline || undefined}>
          <td>{chunk * 10 + index + 1}{baseline && <small>原</small>}</td>
          <td>{task.batch_id}<small>{M.pieceLabel(task)}</small></td>
          <td>{task.sequence} {task.process_label}{PointContract.isPoint(task) && <small>零工时工序</small>}</td>
          {segments ? <td colSpan={2} className="plan-print-segments">{segments.map((seg, segIndex) => <div key={segIndex} className="plan-print-segment" data-plan-print-segment={segIndex}>
            <div data-plan-print-segment-time>{segIndex + 1}. {F.compactDateTime(seg.start)}<small>{F.compactDateTime(seg.end)}</small></div>
            <div data-plan-print-segment-resource>{segIndex + 1}. {M.barLabel({ task, seg, baseline }, 'machine', rowLabels)}<small>{M.barLabel({ task, seg, baseline }, 'operator', rowLabels)}</small></div>
          </div>)}</td> : <>
            <td>{F.compactDateTime(task.start)}<small>{F.compactDateTime(task.end)}</small></td>
            <td>{M.barLabel({ task, baseline }, 'machine', rowLabels)}<small>{M.barLabel({ task, baseline }, 'operator', rowLabels)}</small></td>
          </>}
        </tr>;
      })}</tbody></table>)}
  </section>;
}
function Bar({ item, model, width, selectedRef, selectedBefore, selectedSegment, active, deliveryRisks, onSelect, onHover }) {
  const task = item.task, scale = width / (model.end - model.start);
  const geom = V.barGeometry(item.start, item.end, model.start, scale, true), size = geom.rawWidth;
  const deliveryRow = item.baseline ? null : deliveryRisks.get(task.batch_id);
  const conflict = !item.baseline && M.hasConflict(model, task.task_ref, item.segIndex);
  const itemLabels = item.baseline ? model.baselineLabels : model.labels;
  const title = (item.baseline ? '原安排\n' : '') + M.taskTitle(task, item.segIndex, itemLabels, conflict, item.baseline);
  const lines = V.taskLines({ sequence: task.sequence, process: task.process_label, batch: task.batch_id, piece: M.pieceLabel(task),
    resource: V.laneResource(model.mode, kind => M.barLabel(item, kind, itemLabels)) }, model.mode, size);
  const chosen = selectedRef === task.task_ref && !!item.baseline === !!selectedBefore && SegmentLaneModel.segmentPicked(selectedSegment, item.segIndex);
  const critical = !item.baseline && active.critical.has(task.task_ref), related = !item.baseline && active.related.has(task.task_ref);
  if (PointContract.isPoint(task)) return <PointGantt.Marker task={task} data-plan-task={task.task_ref} data-before={item.baseline || undefined}
    data-gantt-critical={critical || undefined} data-gantt-related={related || undefined} data-gantt-muted={!item.baseline && active.target && !related && !critical || undefined}
    title={title} x={geom.rawX} top={item.baseline ? 1 : 15}
    selected={chosen} tone={item.baseline ? 'before' : M.tone(deliveryRow)}
    onSelect={() => onSelect(task, item.baseline, item.segIndex)} onHover={event => onHover(event ? { task, before: item.baseline, segIndex: item.segIndex, x: event.clientX, y: event.clientY } : null)} />;
  return <button type="button" data-plan-task={task.task_ref} data-before={item.baseline || undefined}
    data-gantt-critical={critical || undefined} data-gantt-related={related || undefined} data-gantt-muted={!item.baseline && active.target && !related && !critical || undefined}
    className={'plan-bar ' + (item.baseline ? 'before' : M.tone(deliveryRow)) + (conflict ? ' conflict' : '')}
    aria-label={title} aria-pressed={chosen} title={title}
    style={{ left: geom.x, width: geom.width }}
    onClick={() => onSelect(task, item.baseline, item.segIndex)}
    onMouseEnter={event => onHover({ task, before: item.baseline, segIndex: item.segIndex, x: event.clientX, y: event.clientY })} onMouseLeave={() => onHover(null)}>
    <span className="plan-bar-face" style={{ padding: !item.baseline && size >= 28 ? 2 : 0, borderWidth: size < 4 ? 0 : 1 }}>{!item.baseline && size >= 28 && <><strong>{lines.primary}</strong>
      {lines.secondary && <small>{lines.secondary}</small>}{deliveryRow && deliveryRow.risk === 'on_time' && <i className="wb-gantt-on-time" title={T.delivery_risk_label('on_time', deliveryRow.delivery_source)} />}</>}</span>
  </button>;
}
function PrintLane({ row, layout, model, ticks, active, deliveryRisks, geometry, bandPaths, width, meta, summary }) {
  const renderGrid = height => ticks.map(tick => <line key={tick.at} className="plan-print-gridline" x1={tick.x} y1={0} x2={tick.x} y2={height} />);
  const renderLabel = badge => <g key={SegmentLaneModel.barKey(badge.item.task.task_ref, badge.item.segIndex, badge.item.baseline) + ':lbl'}
    className="plan-print-label" data-plan-print-label={badge.item.task.task_ref} data-before={badge.item.baseline || undefined}
    data-tier={badge.tier} data-print-left={badge.left || undefined}>
    <rect className="plan-print-label-bg" x={badge.x} y={badge.y} width={badge.labelWidth} height={badge.height} rx={2} />
    <text className="plan-print-label-text" x={badge.x + 2} y={badge.textY} textAnchor="start">{badge.text}</text>
  </g>;
  const continuationLabel = layout.continuationLabel;
  const rowKind = row.before ? 'original' : row.point ? 'point' : row.trackCount > 1 ? 'overlap' : 'current';
  const laneDividerClass = 'plan-print-lane-divider' + (rowKind === 'overlap' ? ' overlap' : '');
  return <div className={'plan-lane plan-print-lane' + (row.before ? ' baseline' : '')}
    data-gantt-row-kind={rowKind}
    data-gantt-subrow={row.subrow}>
    <div className="plan-print-band plan-print-main-band" data-print-band={0}>
      <div className="plan-resource" title={[row.label, meta, summary, row.overlap ? '同一组存在同时进行的安排，已上下分行' : null].filter(Boolean).join(' · ')}>{row.before
        ? <small className="plan-resource-meta">{row.label + ' · 原安排'}</small>
        : <><strong>{row.label}{!row.point && row.trackCount > 1 && <em className="wb-gantt-subrow-badge">{row.subrow}/{row.trackCount}</em>}</strong><small className="plan-resource-meta">{meta}</small>{summary && <small className="plan-resource-summary">{summary}</small>}</>}</div>
      <div className="plan-track"><div className="plan-print-canvas">
        <svg className="plan-print-svg" viewBox={'0 0 ' + width + ' ' + layout.baseHeight} role="img" aria-label={row.label + '，' + row.taskCount + ' 道' + (row.before ? '原安排' : '安排')}>
          {renderGrid(layout.baseHeight)}
          {layout.marks.map(mark => {
            const task = mark.item.task, baseline = mark.item.baseline;
            const deliveryRow = baseline ? null : deliveryRisks.get(task.batch_id);
            const tone = baseline ? 'before' : M.tone(deliveryRow);
            const critical = !baseline && active.critical.has(task.task_ref), related = !baseline && active.related.has(task.task_ref);
            const muted = !baseline && !!active.target && !related && !critical;
            const key = SegmentLaneModel.barKey(task.task_ref, mark.item.segIndex, baseline);
            if (mark.point) {
              const pts = mark.cx + ',' + (mark.cy - 7) + ' ' + (mark.cx + 7) + ',' + mark.cy + ' ' + mark.cx + ',' + (mark.cy + 7) + ' ' + (mark.cx - 7) + ',' + mark.cy;
              return <g key={key} data-plan-task={task.task_ref} data-before={baseline || undefined} data-point-ref={task.task_ref} data-point-at={task.start}
                data-gantt-critical={critical || undefined} data-gantt-related={related || undefined} data-gantt-muted={muted || undefined}>
                <polygon className={'plan-print-point ' + tone} points={pts} />
              </g>;
            }
            const conflict = !baseline && M.hasConflict(model, task.task_ref, mark.item.segIndex);
            const onTime = !baseline && deliveryRow && deliveryRow.risk === 'on_time' && mark.w >= 28;
            return <g key={key} data-plan-task={task.task_ref} data-before={baseline || undefined}
              data-gantt-critical={critical || undefined} data-gantt-related={related || undefined} data-gantt-muted={muted || undefined}>
              <rect className={'plan-print-bar ' + tone + (conflict ? ' conflict' : '')} x={mark.x} y={mark.y} width={mark.w} height={mark.h} rx={Math.min(3, mark.w / 2, mark.h / 2)} />
              {critical && <rect className="plan-print-critical-bar" x={mark.x} y={mark.y} width={mark.w} height={3} />}
              {mark.inline && <text className={'plan-print-inline-label ' + tone} x={mark.inline.x} y={mark.inline.textY} textAnchor="start">{mark.inline.text}</text>}
              {onTime && <circle className="plan-print-on-time" cx={mark.x + mark.w - 6} cy={mark.y + mark.h - 5} r={2} />}
            </g>;
          })}
          {layout.baseLabels.map(renderLabel)}
          {layout.overflowBands.length === 0 && <line className={laneDividerClass} x1={0} y1={layout.baseHeight - 0.5} x2={width} y2={layout.baseHeight - 0.5} />}
        </svg>
        <GanttGraphLayer.Lines geometry={geometry} paths={bandPaths.main} width={width} height={layout.baseHeight} labelWidth={0} rowTop={row.top} />
      </div></div>
    </div>
    {layout.overflowBands.map((band, bandIndex) => <div key={band.index} className="plan-print-band plan-print-overflow-band" data-print-band={band.index + 1}>
      <div className="plan-resource plan-print-continuation"><small className="plan-resource-meta">{continuationLabel}</small></div>
      <div className="plan-track"><div className="plan-print-canvas">
        <svg className="plan-print-svg" viewBox={'0 0 ' + width + ' ' + band.height} aria-label={continuationLabel}>
          <line className="plan-print-band-divider" x1={0} y1={0.5} x2={width} y2={0.5} />
          {renderGrid(band.height)}
          {band.labels.map(renderLabel)}
          {bandIndex === layout.overflowBands.length - 1 && <line className={laneDividerClass} x1={0} y1={band.height - 0.5} x2={width} y2={band.height - 0.5} />}
        </svg>
        <GanttGraphLayer.Lines geometry={geometry} paths={bandPaths.overflow[bandIndex]} width={width} height={band.height} labelWidth={0} rowTop={row.top + band.y} />
      </div></div>
    </div>)}
  </div>;
}
function Source({ data }) {
  const p = data.provenance, baseline = data.projections.baseline;
  const algorithm = p.algorithm, captured = p.baseline;
  const identity = plan => '正式计划 · ' + plan.display_name + ' · v' + plan.version;
  return <div className="wb-gantt-comparison-source" data-gantt-comparison-source>
    <div><strong>当前安排：{identity(data.plan)}</strong>{p.source_kind === 'candidate_adoption'
      ? <>，采用算法生成的候选「{p.source_label}」；算法：{algorithm.mode_label} · {algorithm.strategy_label}。</>
      : <>，采用保存的试调方案「{p.source_label}」。</>}</div>
    {baseline.state === 'available'
      ? <div><strong>原安排：{identity(baseline.baseline_plan)}</strong>，{captured.kind === 'admission_official' ? '提交该次试排时' : '创建该次试调时'}自动保存。</div>
      : <div>原安排：{baseline.reason}</div>}
  </div>;
}
// graph 是当前展示用的工序衔接图索引；baselineSlice / graphSlice 是计划页按需子读取（useResultSlice）的加载、错误与重试，与 TaskDetail 同一口径。
// mode 是甘特分组轴（设备、人员或批次），由计划页持有并记进页面状态（gantt_mode），onModeChange 切换它。
function PlanGantt({ data, prepared: facts, graph, asOf, selected, onSelect, query, onQuery, toolbarActions, mode, onModeChange, initialBaseline, baselineSlice, graphSlice }) {
  const [baseline, setBaseline] = React.useState(initialBaseline), [zoom, setZoom] = React.useState(1);
  const [changedOnly, setChangedOnly] = React.useState(false), { expanded, toggle } = GanttPresentationUI.useExpanded();
  const [position, setPosition] = React.useState({ left: 0, top: 0, width: 1000, height: 440 }), [hover, setHover] = React.useState(null);
  const [chainEnabled, setChainEnabled] = React.useState(false);
  const printing = WorkbenchControls.usePrintLayout();
  const board = React.useRef(null), search = React.useRef(null), pending = React.useRef(null), frame = React.useRef(null), overviewCache = React.useRef(null);
  const printState = React.useRef(false), printPosition = React.useRef(null), restorePosition = React.useRef(null);
  if (printing && !printState.current) printPosition.current = position;
  if (!printing && printState.current) restorePosition.current = printPosition.current;
  printState.current = printing;
  const labelWidth = position.width < 550 ? 125 : 170, viewport = Math.max(100, position.width - labelWidth);
  const before = data.projections.baseline, showBaseline = before.state === 'available';
  React.useEffect(() => { if (selected && selected.before && showBaseline) setBaseline(true); }, [selected, showBaseline]);
  const displayBaseline = showBaseline && baseline, displayChangedOnly = showBaseline && changedOnly;
  const effectiveBaseline = displayBaseline && facts.baselineLoaded, effectiveChangedOnly = displayChangedOnly && facts.baselineLoaded;
  // 打印态统一使用固定 640 逻辑轨宽与等比缩放 SVG，绝不依赖 beforeprint 测量 clientWidth。
  const width = printing ? V.PRINT_WIDTH : viewport * zoom, selectedRef = selected && selected.task.task_ref;
  // 选中是一道安排（selected.segIndex 为 null）或它的一段实占段；定位、高亮与“定位选中任务”都按这条的身份（SegmentLaneModel.barKey）。
  const selectedKey = selected && SegmentLaneModel.barKey(selectedRef, selected.segIndex, selected.before);
  const renderLeft = printing ? 0 : position.left, renderViewport = printing ? width : viewport;
  // 当前安排泳道用到的名称都在工作区资源目录里；读到原安排对照只给 facts.labels 补对照专有的名称、不改已有条目（prepareBaseline），
  // 所以当前泳道的分组不随对照读取重算，对照叠层与条的说明经 groupBaseline、selectPrepared 读补全后的目录。
  const grouped = React.useMemo(() => M.groupPrepared(facts, mode), [facts.items, facts.occupancy, facts.directory, facts.start, facts.end, facts.scope, mode]);
  const baselineGrouped = React.useMemo(
    () => facts.baselineLoaded ? M.groupBaseline(facts, mode) : null,
    [facts.baselineLoaded, facts.before, facts.labels, facts.baselineLabels, facts.directory, facts.start, facts.end, facts.items, mode]
  );
  const prepared = React.useMemo(() => M.selectPrepared(grouped, query, effectiveChangedOnly, effectiveBaseline, facts, baselineGrouped), [grouped, baselineGrouped, facts.changed, facts.baselineLoaded, facts.before, facts.labels, facts.baselineLabels, query, effectiveChangedOnly, effectiveBaseline]);
  const model = React.useMemo(() => M.layoutPrepared(prepared, width), [prepared, width]);
  // 打印明细一道安排一行：现行安排与原安排按整道条身份（SegmentLaneModel.barKey）各自编号，多段实占的各段条共用该安排编号。
  const printItems = React.useMemo(() => printing ? Array.from(new Map(model.rows.flatMap(row => row.items).map(item => [SegmentLaneModel.barKey(item.task.task_ref, null, item.baseline), item])).values()) : [], [printing, model]);
  const printNumbers = React.useMemo(() => new Map(printItems.map((item, index) => [SegmentLaneModel.barKey(item.task.task_ref, null, item.baseline), index + 1])), [printItems]);
  // 打印态预计算每条泳道的 [0, 640] 逻辑几何与动态溢出增高，并累加更新各行 top 与总 height，使连线切片与 as-of 时间线精确对齐。
  const effectiveModel = React.useMemo(() => {
    if (!printing) return model;
    let top = 0;
    const rows = model.rows.map(row => {
      const printLayout = V.layoutPrintLane(row, row.items, model, width, item => printNumbers.get(SegmentLaneModel.barKey(item.task.task_ref, null, item.baseline)), labelWidth);
      const placed = { ...row, top, height: printLayout.height, printLayout };
      top += printLayout.height;
      return placed;
    });
    return { ...model, rows, height: top };
  }, [printing, model, width, printNumbers, labelWidth]);
  const targetRef = hover && !hover.before ? hover.task.task_ref : selected && !selected.before ? selectedRef : null;
  const active = React.useMemo(() => GanttGraph.selection(graph, { enabled: chainEnabled && data.gantt_graph.nodes_complete !== false, targetRef }), [graph, chainEnabled, data.gantt_graph.nodes_complete, targetRef]);
  const graphLocations = React.useMemo(() => GanttGraph.locations(effectiveModel), [effectiveModel]);
  const locationIndex = React.useMemo(() => GanttGraph.locationIndex(graphLocations), [graphLocations]);
  const geometry = React.useMemo(() => GanttGraph.paths(active, effectiveModel, width, {
    left: renderLeft, top: printing ? 0 : position.top, width: renderViewport, height: printing ? effectiveModel.height : position.height - 52
  }, { locationIndex, withInset: !printing }), [active, effectiveModel, width, renderLeft, renderViewport, position.top, position.height, printing, locationIndex]);
  // 打印态按所有主带与续带的纵向区间一次性二分分桶连线路径，避免每个条带重复扫描全量 geometry.paths。
  const printBandPaths = React.useMemo(() => {
    if (!printing || !effectiveModel.rows.length) return null;
    const bands = [];
    for (const row of effectiveModel.rows) {
      const layout = row.printLayout;
      bands.push({ top: row.top, bottom: row.top + layout.baseHeight });
      for (const band of layout.overflowBands) bands.push({ top: row.top + band.y, bottom: row.top + band.y + band.height });
    }
    const buckets = GanttGraphLayer.bucketPaths(geometry.paths, bands), byRow = new Map();
    let cursor = 0;
    for (const row of effectiveModel.rows) {
      const main = buckets[cursor++];
      const overflow = row.printLayout.overflowBands.map(() => buckets[cursor++]);
      byRow.set(row.key, { main, overflow });
    }
    return byRow;
  }, [printing, effectiveModel, geometry]);
  const axis = React.useMemo(() => V.axis({ start: effectiveModel.start, end: effectiveModel.end, width, left: renderLeft, viewport: renderViewport }), [effectiveModel.start, effectiveModel.end, width, renderLeft, renderViewport]), ticks = axis.ticks;
  const refreshedAt = React.useMemo(() => PointGanttModel.instant(asOf), [asOf]);
  const timeX = at => (at - effectiveModel.start) / (effectiveModel.end - effectiveModel.start) * width;
  const axisLeft = at => printing ? timeX(at) / width * 100 + '%' : timeX(at);
  const visibleRows = React.useMemo(() => printing ? effectiveModel.rows : M.visibleRows(effectiveModel.rows, Math.max(0, position.top - 90), position.top + position.height + 90), [effectiveModel, printing, position.top, position.height]);
  const scale = width / (effectiveModel.end - effectiveModel.start);
  const rangeStart = effectiveModel.start + renderLeft / scale;
  const rangeEnd = effectiveModel.start + (renderLeft + renderViewport) / scale;
  const visible = React.useMemo(() => visibleRows.map(row => ({ row, items: printing ? row.items : row.point
    ? PointGanttModel.visible(row.items, rangeStart, rangeEnd, scale)
    : V.visiblePaintedItems(row.items, renderLeft, renderLeft + renderViewport, effectiveModel.start, scale, true) })), [visibleRows, printing, rangeStart, rangeEnd, renderLeft, renderViewport, scale, effectiveModel.start]);
  const measure = () => {
    const el = board.current;
    if (printState.current || window.matchMedia('print').matches) return;
    if (el && restorePosition.current) {
      el.scrollLeft = restorePosition.current.left; el.scrollTop = restorePosition.current.top; restorePosition.current = null;
    }
    if (el) setPosition({ left: el.scrollLeft, top: el.scrollTop, width: el.clientWidth, height: el.clientHeight });
  };
  React.useLayoutEffect(() => { measure(); const resize = new ResizeObserver(measure); resize.observe(board.current); return () => { resize.disconnect(); cancelAnimationFrame(frame.current); }; }, []);
  React.useLayoutEffect(() => {
    if (printing) return;
    if (pending.current !== null) { board.current.scrollLeft = pending.current * width - viewport / 2; pending.current = null; }
    measure();
    if (restorePosition.current) frame.current = requestAnimationFrame(measure);
  }, [width, model, printing]);
  React.useEffect(() => { setHover(null); }, [query, mode, baseline, changedOnly, expanded]);
  React.useEffect(() => {
    if (!showBaseline) { setBaseline(false); setChangedOnly(false); }
  }, [showBaseline]);
  React.useEffect(() => {
    setHover(current => {
      if (!current) return null;
      const node = document.elementFromPoint(current.x, current.y), task = node && node.closest('[data-plan-task]');
      return task && task.dataset.planTask === current.task.task_ref && task.hasAttribute('data-before') === !!current.before ? current : null;
    });
  }, [position.top, position.left]);
  React.useEffect(() => { if (expanded) board.current.focus(); }, [expanded]);
  function changeZoom(next) {
    pending.current = (position.left + viewport / 2) / width; setZoom(Math.max(1, Math.min(ZOOM_MAX, next)));
  }
  function fit() { pending.current = 0.5; setZoom(1); board.current.scrollLeft = 0; measure(); }
  function locate(key = selectedKey) {
    const location = model.barLocations.get(key);
    if (!location) return;
    const { item, top } = location, el = board.current;
    el.scrollTop = Math.max(0, top - el.clientHeight / 3);
    el.scrollLeft = (item.start + item.end - 2 * model.start) / 2 / (model.end - model.start) * width - viewport / 2;
    measure();
  }
  const located = React.useRef(null);
  React.useEffect(() => {
    if (!selected || !selected.locate || located.current === selected) return;
    if (!model.barLocations.has(selectedKey)) { if (effectiveChangedOnly) setChangedOnly(false); return; }
    located.current = selected; locate(selectedKey);
  }, [selected, model]);
  React.useEffect(() => {
    if ((displayBaseline || displayChangedOnly) && !facts.baselineLoaded) baselineSlice.request();
  }, [displayBaseline, displayChangedOnly, facts.baselineLoaded, baselineSlice.request]);
  function select(task, beforeTask, segIndex) { setHover(null); onSelect(task, beforeTask, false, segIndex); }
  const currentIndex = model.taskOrder.has(selectedRef) ? model.taskOrder.get(selectedRef) : -1;
  function move(direction) {
    const tasks = model.tasks, index = currentIndex;
    const next = tasks[Math.max(0, Math.min(tasks.length - 1, index < 0 ? 0 : index + direction))];
    if (next) { onSelect(next, false); locate(SegmentLaneModel.barKey(next.task_ref, null)); }
  }
  return <div className={'plan-gantt' + (expanded ? ' plan-expanded' : '')} data-plan-gantt data-printing={printing || undefined} onKeyDown={event => {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey || event.target.closest('input,textarea,select,[role=dialog]')) return;
    if (event.key === '/') { event.preventDefault(); search.current.focus(); }
    const zoomAction = timelineZoomKey(event);
    if (zoomAction === 'in') { event.preventDefault(); changeZoom(zoom * 2); }
    if (zoomAction === 'out') { event.preventDefault(); changeZoom(zoom / 2); }
    if (zoomAction === 'fit') { event.preventDefault(); fit(); }
    if (event.key.toLowerCase() === 'l') { event.preventDefault(); locate(); }
  }}>
    <div className="plan-toolbar">
      <Segment value={mode} options={Object.entries(M.kindLabels)} onChange={onModeChange} label="甘特分组" />
      {showBaseline && <label className="plan-check" title="显示保存的原安排"><input type="checkbox" aria-label="显示原安排" checked={displayBaseline}
        onChange={event => { const next = event.target.checked; setBaseline(next); if (next && !facts.baselineLoaded) baselineSlice.request(); }} />显示原安排</label>}
      {showBaseline && <label className="plan-check" title="筛选起止时间、设备或人员发生变化，以及新增、移除的工序"><input type="checkbox" aria-label="只看有变化的工序" checked={displayChangedOnly}
        onChange={event => { const next = event.target.checked; setChangedOnly(next); if (next && !facts.baselineLoaded) baselineSlice.request(); }} />只看有变化的工序</label>}
      <label className="search plan-search"><span className="ic"><Icon name="search" /></span><input ref={search} type="search" aria-label="搜索批次、工序、设备、人员" placeholder="批次、工序、资源" value={query}
        onChange={event => onQuery(event.target.value)} onKeyDown={event => { if (event.key === 'Enter') { event.preventDefault(); move(event.shiftKey ? -1 : 1); } if (event.key === 'Escape') onQuery(''); }} /></label>
      <div className="plan-actions">
        <TimelineZoom zoom={zoom} max={ZOOM_MAX} onZoom={changeZoom} onFit={fit} className="btn plan-icon" />
        <Button icon="search" className="btn plan-icon" aria-label="定位选中任务" title="定位选中任务 (L)" disabled={!model.barLocations.has(selectedKey)} onClick={() => locate()} />
        <Button icon={expanded ? 'x' : 'chart-gantt'} className="btn" aria-label={expanded ? '收起甘特' : '展开甘特'} title={expanded ? '返回完整工作区' : '展开甘特工作区'}
          aria-expanded={expanded} onClick={toggle}>{expanded ? '收起' : '展开'}</Button>
        {toolbarActions}
      </div>
    </div>
    {/* 负荷投影不可用或只部分可用时写出后端给的具体原因（如要读的报工超过上限、保留实绩工序的报工残缺——此时实占段也回退为
      整道工序，或班表读取超限）；没有原因时不占位。 */}
    {data.projections.occupancy.state !== 'available' && <Issues issues={data.projections.occupancy.issues} />}
    {(displayBaseline || displayChangedOnly) && !facts.baselineLoaded && (baselineSlice.error || baselineSlice.loading) && <div className="wb-surface-body plan-read-state" data-plan-baseline-state={baselineSlice.error ? 'error' : 'loading'}>
      {baselineSlice.error
        ? <><ErrorBox error={baselineSlice.error} /><Button icon="refresh-cw" onClick={baselineSlice.request}>重试加载原安排</Button></>
        : <p className="plan-muted">正在加载原安排对照…</p>}
    </div>}
    {data.gantt_graph.state === 'available' && data.gantt_graph.nodes_complete === false && (graphSlice.error || graphSlice.loading) && <div className="wb-surface-body plan-read-state" data-plan-graph-state={graphSlice.error ? 'error' : 'loading'}>
      {graphSlice.error
        ? <><ErrorBox error={graphSlice.error} /><Button icon="refresh-cw" onClick={graphSlice.request}>重试加载工序关联</Button></>
        : <p className="plan-muted">正在加载关键链与工序关联…</p>}
    </div>}
    <GanttGraphLayer.Controls graph={data.gantt_graph} enabled={chainEnabled} onChange={setChainEnabled} active={active} geometry={geometry} loading={graphSlice.loading} error={graphSlice.error} onClear={() => { setHover(null); onSelect(null); }} />
    <div className="plan-board-frame">
      {!printing && width > viewport && <Overview model={model} tasks={data.tasks} prepared={facts} cache={overviewCache} width={width} viewport={renderViewport} left={renderLeft} onPan={left => { board.current.scrollLeft = Math.max(0, left); measure(); }} />}
      <div ref={board} className="plan-board" data-plan-scroll data-wb-scroll-key="plan-board" tabIndex={0} aria-label={M.kindLabels[mode] + '甘特时间轴'} onScroll={() => {
        if (frame.current) cancelAnimationFrame(frame.current); frame.current = requestAnimationFrame(measure);
      }} style={{ '--plan-label': labelWidth + 'px' }}>
        <div className="plan-board-inner" style={{ width: labelWidth + width, height: effectiveModel.height + 52 }}>
          <div className="plan-axis"><div className="plan-corner">{M.kindLabels[mode]} / 工序<small className="plan-muted plan-corner-count">{effectiveModel.groupCount} 组</small></div>
            <div className="plan-ticks" style={{ width }}><GanttPresentationUI.Axis axis={axis} width={width} printing={printing} /></div></div>
          {visible.map(({ row, items }) => {
            const meta = row.before ? '原安排' : [row.code, row.groupTaskCount + ' 道工序', row.point ? '零工时节点 · 不占资源' : row.trackCount > 1 ? '重叠子行 ' + row.subrow + '/' + row.trackCount : null].filter(Boolean).join(' · ');
            const summary = row.occupancy ? '全时段已占 ' + F.hours(row.occupancy.occupied_hours, { digits: 1, trim: true })
              + (row.occupancy.utilization === null ? '' : ' · 班内占用 ' + F.percent(row.occupancy.utilization, { digits: 0 })) : '';
            if (printing) return <PrintLane key={row.key} row={row} layout={row.printLayout} model={effectiveModel} ticks={ticks} active={active} deliveryRisks={facts.deliveryRisks} geometry={geometry} bandPaths={printBandPaths.get(row.key)} width={width} meta={meta} summary={summary} />;
            return <div key={row.key} className={'plan-lane' + (row.before ? ' baseline' : '')} data-gantt-row-kind={row.before ? 'original' : row.point ? 'point' : row.trackCount > 1 ? 'overlap' : 'current'} data-gantt-subrow={row.subrow} style={{ top: row.top + 52, height: row.height, width: labelWidth + width }}>
              <div className="plan-resource" title={[row.label, meta, summary, row.overlap ? '同一组存在同时进行的安排，已上下分行' : null].filter(Boolean).join(' · ')}>{row.before
                ? <small className="plan-resource-meta">{row.groupTaskCount ? '原安排' : row.label + ' · 原安排'}</small>
                : <><strong>{row.label}{!row.point && row.trackCount > 1 && <em className="wb-gantt-subrow-badge">{row.subrow}/{row.trackCount}</em>}</strong><small className="plan-resource-meta">{meta}</small>{summary && <small className="plan-resource-summary">{summary}</small>}</>}</div>
              <div className="plan-track" style={{ width }}>{ticks.map(tick => <i key={tick.at} className="plan-gridline" style={{ left: tick.x }} />)}
                {items.length > 70 ? <DenseRow row={row} items={items} model={effectiveModel} width={width} viewport={renderViewport} left={renderLeft} selectedRef={selectedRef} selectedBefore={selected && selected.before} selectedSegment={selected && selected.segIndex} active={active} deliveryRisks={facts.deliveryRisks} onSelect={select} onHover={setHover} /> :
                  items.map(item => <Bar key={SegmentLaneModel.barKey(item.task.task_ref, item.segIndex, item.baseline)} item={item} model={effectiveModel} width={width} selectedRef={selectedRef} selectedBefore={selected && selected.before} selectedSegment={selected && selected.segIndex} active={active} deliveryRisks={facts.deliveryRisks} onSelect={select} onHover={setHover} />)}
              </div>
            </div>;
          })}
          {!printing && <GanttGraphLayer.Lines geometry={geometry} width={width} height={effectiveModel.height} labelWidth={labelWidth} top={52} />}
          {refreshedAt >= effectiveModel.start && refreshedAt <= effectiveModel.end && <i className="plan-time-line as-of" data-plan-time-line="as-of" data-time-value={asOf} role="img" tabIndex={0}
            aria-label={'本次刷新时间 ' + F.compactDateTime(asOf)} title={'本次刷新时间 ' + F.compactDateTime(asOf)}
            style={{ left: printing ? 'calc(' + labelWidth * (1 - timeX(refreshedAt) / width) + 'px + ' + axisLeft(refreshedAt) + ')' : labelWidth + timeX(refreshedAt), top: 52, height: effectiveModel.height }} />}
          {!effectiveModel.rows.length && <div style={{ position: 'sticky', left: 0, width: position.width }}><WorkbenchControls.EmptyState kind={query || effectiveChangedOnly ? 'filtered' : 'empty'} title={effectiveChangedOnly ? '当前范围没有匹配的变更安排。' : query ? '没有匹配安排，完整计划的时间范围保持不变。' : '该读取范围没有安排。'}
            action={query || effectiveChangedOnly ? <Button onClick={() => { onQuery(''); setChangedOnly(false); }}>清除筛选</Button> : undefined} /></div>}
        </div>
      </div>
      <div className="plan-footer">{(query.trim() || effectiveChangedOnly) && <span data-plan-search-count>匹配 {model.tasks.length} / {data.task_count} 道安排</span>}
        <span className="plan-legend"><i className="plan-swatch" />计划安排</span>
        <span className="plan-legend"><svg className="wb-gantt-status-dot" viewBox="0 0 6 6" width={6} height={6} aria-hidden="true"><circle cx={3} cy={3} r={2.5} /></svg>{T.has_actual_delivery(data.projections.delivery_risks.summary) ? '按期（含实绩）' : '预计按期'}</span>
        <span className="plan-legend"><i className="plan-swatch critical" />{T.has_actual_delivery(data.projections.delivery_risks.summary) ? '超期（含实绩）' : '预计超期'}</span><span className="plan-legend"><i className="plan-swatch conflict" />资源冲突</span>
        {effectiveBaseline && <span className="plan-legend"><i className="plan-swatch before" />原安排</span>}<span className="plan-legend"><i className="plan-swatch point" />零工时工序</span>
        <span className="plan-legend" title={'本次刷新时间 ' + F.compactDateTime(asOf)}><i className="plan-swatch as-of" />本次刷新时间</span>
        <span className="plan-actions"><Button className="btn plan-icon" icon="chevron-left" aria-label="上一匹配任务" disabled={currentIndex <= 0} onClick={() => move(-1)} />
          <span>{currentIndex < 0 ? '未选任务' : '第 ' + (currentIndex + 1) + ' 道匹配'}</span><Button className="btn plan-icon" icon="chevron-right" aria-label="下一匹配任务" disabled={!model.tasks.length || currentIndex >= model.tasks.length - 1} onClick={() => move(1)} /></span>
      </div>
    </div>
    {printing && printItems.length > 0 && <PrintTasks items={printItems} labels={model.labels} baselineLabels={model.baselineLabels} />}
    {hover && <div role="tooltip" className="plan-tooltip" style={{ left: Math.max(8, Math.min(hover.x + 12, window.innerWidth - 335)), top: Math.max(8, Math.min(hover.y + 16, window.innerHeight - 300)), maxHeight: 'calc(100vh - 16px)', overflow: 'auto', overflowWrap: 'anywhere' }}>
      {(hover.before ? '原安排\n' : '') + M.taskTitle(hover.task, hover.segIndex, hover.before ? model.baselineLabels : model.labels, !hover.before && M.hasConflict(model, hover.task.task_ref, hover.segIndex), hover.before)}</div>}
  </div>;
}
const PlanGanttSource = Source;
const PlanSegmentUI = Segment;
export { PlanGantt, PlanGanttSource, PlanSegmentUI };
export default PlanGantt;
