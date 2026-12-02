import React from './shared/runtime/react.js';
import M from './RunCandidateModel.js';
import B from './RunBaselineModel.js';
import BC from './RunBaselineControls.jsx';
import ResourceControls, { Button, EmptyState, TimelineZoom, timelineZoomKey, timelineZoomStep } from './ResourceControls.jsx';
import PointGantt from './PointGantt.jsx';
import GanttPresentation from './GanttPresentation.js';
import PointGanttModel from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchControls from './WorkbenchControls.jsx';
import PointContract from './PointContract.js';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import GanttGraph from './GanttGraph.js';
import { PlanSegmentUI } from './PlanGantt.jsx';
import GanttGraphLayer from './GanttGraphLayer.jsx';

const ZOOM_MAX = 128;
function PointLane({ row, items, model, risks, width, left, viewport, printing, pick, active, onSelect, onHover }) {
  const scale = width / (model.end - model.start);
  return <div data-candidate-point-lane style={{ position: 'absolute', left, width: viewport, height: row.height, overflow: 'hidden' }}>
    {items.map(item => <PointGantt.Marker key={item.task.row_ref} task={item.task} title={M.title(item.task)}
      data-gantt-critical={active.critical.has(item.task.row_ref) || undefined} data-gantt-related={active.related.has(item.task.row_ref) || undefined} data-gantt-muted={!!active.target && !active.related.has(item.task.row_ref) && !active.critical.has(item.task.row_ref) || undefined}
      x={printing ? (item.start - model.start) / (model.end - model.start) * 100 + '%' : (item.start - model.start) * scale - left} top={15}
      tone={risks.get(item.task.batch_ref) === 'overdue' ? 'critical' : ''} selected={M.picks(pick, item, false)}
      onSelect={() => onSelect(item.task, null)} onHover={event => onHover(event ? { taskRef: item.task.row_ref, text: M.title(item.task), x: event.clientX, y: event.clientY } : null)} />)}
  </div>;
}
// 候选条与原安排叠层条的高亮、键盘切段、悬停与读屏说明都读父层的同一份选中解析 pick（RunCandidateModel.picks），本条没有自己的光标。
function Lane({ row, items, model, mode, risks, width, left, viewport, printing, pick, active, onSelect, onBaselineSelect, onHover, reference }) {
  const ref = React.useRef(null), scale = width / (model.end - model.start), baseline = !!row.baseline;
  const P = GanttPresentation;
  P.useCanvasPaint(ref, (ctx, w, h, colors) => {
    const paintScale = (printing ? w : width) / (model.end - model.start);
    for (const item of items) {
      const chosen = M.picks(pick, item, baseline);
      if (baseline && row.baselinePoint) {
        PointGanttModel.paint(ctx, (item.start - model.start) * paintScale - left, 15, colors.plan.fill, chosen ? colors.gold : colors.plan.edge, chosen);
        continue;
      }
      const geom = P.barGeometry(item.start, item.end, model.start, paintScale, false);
      const x = geom.x - left;
      if (baseline) {
        P.paintBar(ctx, { x, y: 11, width: geom.width, height: 7, fill: 'transparent', edge: chosen ? colors.gold : colors.plan.edge,
          lineWidth: chosen ? 2 : 1, dashed: true, viewport: w });
        continue;
      }
      const external = item.task.source === 'external', risk = risks.get(item.task.batch_ref);
      const colorsForTask = colors[risk === 'overdue' ? 'critical' : 'primary'];
      const related = active.related.has(item.task.row_ref), critical = active.critical.has(item.task.row_ref);
      const source = item.seg || item.task;
      const lines = P.taskLines({ sequence: M.number(item.task.sequence), process: item.task.process_label,
        batch: item.task.batch_label, piece: M.pieceLabel(item.task),
        resource: P.laneResource(mode, kind => M.segmentResourceLabel(item.task, source, kind)) }, mode, geom.rawWidth);
      P.paintBar(ctx, { x, y: 7, width: geom.width, height: 40, fill: colorsForTask.fill,
        edge: chosen || related || critical ? colors.gold : colorsForTask.edge, lineWidth: chosen || critical ? 2 : related ? 1.5 : 1,
        dashed: external, texture: external ? 'external' : item.overlap ? 'overlap' : null, textureColor: external ? colors.plan.edge : colors.overlap.edge,
        textColor: colorsForTask.ink, font: colors.font, lines, viewport: w,
        critical, criticalColor: colors.gold, muted: !!active.target && !related && !critical,
        onTime: risk === 'on_time', locked: item.task.locked, statusColor: colors.success.edge });
    }
  }, P.palette, [items, model.start, model.end, mode, risks, width, left, viewport, printing, pick, active], printing);
  function hit(event) {
    const box = ref.current.getBoundingClientRect();
    return row.baselinePoint
      ? PointGanttModel.hit(items, event.clientX - box.left, event.clientY - box.top, model, width, left, 15)
      : P.hitPaintedBar(items, event.clientX - box.left + left, model.start, scale, false);
  }
  const choose = item => baseline ? onBaselineSelect(item) : onSelect(item.task, item.segIndex);
  const describe = (item, segIndex = item.segIndex) => baseline ? B.title(item, segIndex) : M.title(item.task, segIndex);
  const selectedIndex = row.items.findIndex(item => M.picks(pick, item, baseline));
  const selectedItem = selectedIndex >= 0 ? row.items[selectedIndex] : null;
  // 批次视图整道一条：读屏说明写出投影到这一条上的所选实占段。
  return <canvas ref={ref} data-candidate-lane={baseline ? undefined : true} data-baseline-lane={baseline ? true : undefined} data-item-count={row.items.length} role="button" tabIndex={0} aria-label={row.label + '，' + M.laneLabel(row, reference) + '，' + row.taskCount + ' 道安排' + (selectedItem ? '\n' + describe(selectedItem, selectedItem.segIndex === null ? pick.segIndex : selectedItem.segIndex) : '')}
    style={{ position: 'absolute', left, width: viewport, height: row.height }}
    onMouseMove={event => { const item = hit(event); onHover(item ? { taskRef: baseline ? null : item.task.row_ref, text: describe(item), x: event.clientX, y: event.clientY } : null); }} onMouseLeave={() => onHover(null)}
    onClick={event => { const item = hit(event); if (item) choose(item); }}
    onKeyDown={event => {
      if (!row.items.length || !['Enter', ' ', 'Home', 'End', 'ArrowLeft', 'ArrowRight'].includes(event.key)) return;
      event.preventDefault(); const index = selectedIndex;
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? row.items.length - 1 : ['Enter', ' '].includes(event.key) ? Math.max(0, index) : Math.max(0, Math.min(row.items.length - 1, index + (event.key === 'ArrowLeft' ? -1 : 1)));
      choose(row.items[next]);
    }} />;
}
function TaskCells({ task: t, planned, onDetails, print }) {
  const Cell = print ? 'td' : 'span';
  return <><Cell role="cell" title={t.batch_label + '\n' + t.part_label}>{t.batch_label}<small>{t.part_label}</small></Cell>
    <Cell role="cell" title={M.number(t.sequence) + ' ' + t.process_label + '\n' + M.pieceLabel(t)}>{M.pieceLabel(t)}<small>{M.number(t.sequence)} {t.process_label}</small></Cell>
    <Cell role="cell" title={planned ? M.title(t) : t.reason.message}>{planned ? <>{WorkbenchFormat.dateTime(t.start)}<small>{PointContract.isPoint(t) ? '零工时工序 · 不占设备人员' : WorkbenchFormat.dateTime(t.end)}</small></> : t.reason.message}</Cell>
    <Cell role="cell" title={planned ? (t.machine ? t.machine.label : '未记录') + '\n' + (t.operator ? t.operator.label : '未记录') : ''}>{planned ? <>{t.machine ? t.machine.label : '未记录'}<small>{t.operator ? t.operator.label : '未记录'}</small></> : t.execution_at_generation ? M.executionValue(t.execution_at_generation.execution_state) : '未记录'}</Cell>
    {!print && <Cell role="cell"><Button icon="search" className="mini" aria-label={'工序详情 ' + t.batch_label + ' ' + M.number(t.sequence) + ' ' + t.process_label + ' ' + M.pieceLabel(t)} onClick={() => onDetails(t)}>详情</Button></Cell>}</>;
}
function TaskList({ tasks, selected, onDetails, planned, subject }) {
  const printing = WorkbenchControls.usePrintLayout(), [top, setTop] = React.useState(0), height = 44;
  const first = printing ? 0 : Math.max(0, Math.floor(top / height) - 3), end = printing ? tasks.length : Math.min(tasks.length, first + 16);
  const head = React.useRef(null), labels = ['批次 / 零件', '工序', planned ? '开始 / 结束' : '状态 / 原因', planned ? '设备 / 人员' : '生成时执行'];
  if (printing) return <>
    <div className="rc-print-tables" data-candidate-task-list data-print-row-count={tasks.length}>
      {Array.from({ length: Math.ceil(tasks.length / 12) }, (_, chunk) => {
        const rows = tasks.slice(chunk * 12, (chunk + 1) * 12);
        return <table key={chunk} className="rc-print-table rc-print-chunk" data-print-chunk={chunk + 1}
          aria-label={subject + (planned ? '任务安排' : '未安排明细') + '，第 ' + (chunk + 1) + ' 组'} aria-rowcount={rows.length + 1} aria-colcount={4}>
          <thead><tr>{labels.map(label => <th key={label}>{label}</th>)}</tr></thead><tbody>{rows.map(t => <tr key={t.row_ref || t.operation_ref}
            data-row-ref={t.row_ref || undefined} data-operation-ref={t.operation_ref} aria-selected={selected && (t.row_ref ? selected.row_ref === t.row_ref : selected.operation_ref === t.operation_ref)}>
            <TaskCells task={t} planned={planned} print /></tr>)}</tbody>
        </table>;
      })}
    </div>
    {!tasks.length && <EmptyState title="当前范围没有匹配记录" />}</>;
  return <>
    <div className="rc-virtual-table" role="table" aria-label={subject + (planned ? '任务安排' : '未安排明细')} aria-rowcount={tasks.length + 1} aria-colcount={5}>
    <div className="rc-list-head" ref={head} role="rowgroup"><div className="rc-list-row rc-muted" role="row" aria-rowindex={1}>{labels.concat('详情').map(label => <span role="columnheader" key={label}>{label}</span>)}</div></div>
    <div className="rc-list" data-candidate-task-list role="rowgroup" tabIndex={0} aria-label={subject + (planned ? '任务安排滚动区' : '未安排明细滚动区')} onScroll={e => { setTop(e.currentTarget.scrollTop); if (head.current) head.current.scrollLeft = e.currentTarget.scrollLeft; }}>
      <div role="presentation" style={{ height: tasks.length * height, position: 'relative', minWidth: 720 }}>
        {tasks.slice(first, end).map((t, i) => <div key={t.row_ref || t.operation_ref} className="rc-list-row" data-row-ref={t.row_ref || undefined} data-operation-ref={t.operation_ref}
          role="row" aria-rowindex={first + i + 2} aria-selected={selected && (t.row_ref ? selected.row_ref === t.row_ref : selected.operation_ref === t.operation_ref)} style={{ position: 'absolute', top: (first + i) * height, left: 0, right: 0 }}>
          <TaskCells task={t} planned={planned} onDetails={onDetails} /></div>)}
      </div></div></div>{!tasks.length && <EmptyState title="当前范围没有匹配记录" />}</>;
}
// selected / selectedSegment：所选候选安排与其实占段序号（null 表示整道工序），onSelect(task, segIndex) 由父层保存这一对。
// subject：读屏名称与缩放提示里称呼这份安排的词（正式计划 / 候选），由工作区的 rangeSide.subject 传入，甘特与 TaskList 同源。
function RunCandidateGantt({ data, prepared: facts, comparison, query, onQuery, selected, selectedSegment, onSelect, resourceFocus, toolbarActions, subject }) {
  const [mode, setMode] = React.useState(resourceFocus && resourceFocus.kind === 'operator' ? 'operator' : 'machine'), [zoom, setZoom] = React.useState(1), [viewport, setViewport] = React.useState(600);
  const [scroll, setScroll] = React.useState({ left: 0, top: 0 }), [hover, setHover] = React.useState(null), host = React.useRef(null), owner = React.useRef(null);
  const [chainEnabled, setChainEnabled] = React.useState(false), [changedOnly, setChangedOnly] = React.useState(false);
  const [viewportHeight, setViewportHeight] = React.useState(310), expansion = GanttPresentationUI.useExpanded();
  const search = React.useRef(null);
  const printing = WorkbenchControls.usePrintLayout();
  const printState = React.useRef(false), savedScroll = React.useRef(null), restoreScroll = React.useRef(null);
  if (printing && !printState.current) savedScroll.current = scroll;
  if (!printing && printState.current) restoreScroll.current = savedScroll.current;
  printState.current = printing;
  const canCompare = !!comparison && comparison.baseline.comparison_available;
  const changed = React.useMemo(() => new Set(comparison ? comparison.operations.changed_operation_refs : []), [comparison]);
  const baseline = BC.useBaseline(data, canCompare), [selection, setSelection] = React.useState(null), result = baseline.result;
  const displayChangedOnly = canCompare && changedOnly;
  const operationRefs = displayChangedOnly ? changed : null;
  const candidateGroups = React.useMemo(() => M.groupPrepared(facts, mode), [facts, mode]);
  const candidate = React.useMemo(() => M.selectPrepared(candidateGroups, query, operationRefs, resourceFocus), [candidateGroups, query, operationRefs, resourceFocus && resourceFocus.ref, resourceFocus && resourceFocus.kind]);
  const baselineFacts = React.useMemo(() => B.prepare(baseline.retainedResult && baseline.retainedResult.data), [baseline.retainedResult]);
  const selectedItem = !selected && selection && selection.result === result ? selection.item : null;
  const baselineGroups = React.useMemo(() => B.groupPrepared(baselineFacts, mode, resourceFocus), [baselineFacts, mode, resourceFocus && resourceFocus.ref, resourceFocus && resourceFocus.kind]);
  const prepared = React.useMemo(() => B.selectPrepared(candidate, baselineGroups, query, operationRefs, !!result), [candidate, baselineGroups, query, operationRefs, !!result]);
  const chosen = selectedItem && prepared.comparisonRefs.has(selectedItem.comparison.operation_ref) ? selectedItem : null;
  // Draw the complete print range once; CSS maps this normalized axis onto the paper width.
  const labelWidth = 156, width = printing ? 640 : Math.max(1, viewport) * zoom;
  const model = React.useMemo(() => B.layoutPrepared(prepared, width), [prepared, width]);
  const risks = React.useMemo(() => new Map(data.delivery_risks.items.map(row => [row.batch_ref, row.risk])), [data]);
  const hasActualDelivery = WorkbenchTerms.has_actual_delivery(data.delivery_risks.summary);
  const graph = facts.graph;
  // 选中只解析这一次：父层传入候选选中时当帧令原安排选中不生效，否则是原安排叠层。高亮、键盘、定位、L 键与读屏都读它。
  // pick 只随选中本身变化，同一条内悬停（setHover）不换引用，各泳道画布不因此重绘。
  const pick = React.useMemo(() => chosen ? { baseline: true, owner: chosen.comparison.operation_ref, segIndex: chosen.segIndex }
    : selected && selected.row_ref !== null ? { baseline: false, owner: selected.row_ref, segIndex: selectedSegment } : null, [chosen, selected, selectedSegment]);
  const target = chosen ? chosen.segment && model.barLocations.get(SegmentLaneModel.barKey(chosen.segment.row_ref, chosen.segIndex, true))
    : pick && model.barLocations.get(SegmentLaneModel.barKey(pick.owner, pick.segIndex));
  const targetRef = hover && hover.taskRef || selected && selected.row_ref || null;
  const active = React.useMemo(() => GanttGraph.selection(graph, { enabled: chainEnabled, targetRef }), [graph, chainEnabled, targetRef]);
  const graphLocations = React.useMemo(() => GanttGraph.locations(model, { candidate: true }), [model]);
  const locationIndex = React.useMemo(() => GanttGraph.locationIndex(graphLocations), [graphLocations]);
  function selectBaseline(item) {
    setSelection(item ? { item, result } : null);
    if (item) onSelect(null, null);
    setHover(null);
  }
  function selectCandidate(task, segIndex) { setSelection(null); setHover(null); onSelect(task, segIndex); }
  function filterChanges(value) {
    setChangedOnly(value); setHover(null);
    if (value && selected && !changed.has(selected.operation_ref)) onSelect(null, null);
    if (value && chosen && !changed.has(chosen.comparison.operation_ref)) setSelection(null);
  }
  React.useEffect(() => {
    if (selected) setSelection(null);
  }, [selected]);
  React.useEffect(() => { if (comparison && !canCompare) setChangedOnly(false); }, [comparison, canCompare]);
  React.useEffect(() => {
    // Route and delivery links can select a task outside the current change filter.
    if (!comparison) return;
    if (selected && !changed.has(selected.operation_ref)) setChangedOnly(false);
  }, [comparison, selected, changed]);
  React.useEffect(() => { setHover(null); if (expansion.expanded) owner.current.focus(); }, [expansion.expanded]);
  React.useLayoutEffect(() => {
    const measure = () => {
      if (printState.current || window.matchMedia('print').matches) return;
      setViewport(Math.max(1, owner.current.clientWidth - labelWidth));
      setViewportHeight(owner.current.clientHeight);
    };
    const observe = new ResizeObserver(measure); observe.observe(host.current); observe.observe(owner.current);
    return () => observe.disconnect();
  }, []);
  React.useLayoutEffect(() => {
    if (printing || !restoreScroll.current) return;
    const position = restoreScroll.current;
    const restore = () => { owner.current.scrollLeft = position.left; owner.current.scrollTop = position.top; setScroll(position); };
    restore(); restoreScroll.current = null;
    const frame = requestAnimationFrame(restore); return () => cancelAnimationFrame(frame);
  }, [printing]);
  const syncScroll = node => setScroll(current => current.left === node.scrollLeft && current.top === node.scrollTop ? current : { left: node.scrollLeft, top: node.scrollTop });
  React.useLayoutEffect(() => { if (owner.current) { owner.current.scrollTop = 0; owner.current.scrollLeft = 0; } setScroll({ left: 0, top: 0 }); setHover(null); }, [mode, query, data, result, displayChangedOnly]);
  React.useLayoutEffect(() => {
    if (!resourceFocus || selected || chosen || printing) return;
    const row = model.rows.find(item => item.id === resourceFocus.ref), node = owner.current;
    if (row && node) { node.scrollTop = Math.max(0, row.top - node.clientHeight / 3); syncScroll(node); }
  }, [resourceFocus && resourceFocus.ref, model, selected, chosen, printing]);
  // 选中的条在视口外时滚到它（含缩放后横向在视口右侧的实占段）；条已在视口内时保持当前滚动。
  React.useLayoutEffect(() => {
    const node = owner.current;
    if (!node || !target || printing || restoreScroll.current) return;
    const row = model.rows[target.row], span = model.end - model.start;
    if (target.top < node.scrollTop || target.top + row.height > node.scrollTop + viewportHeight) node.scrollTop = target.top;
    const x = (target.item.start - model.start) / span * width;
    // 与画布绘条同一可见口径：区间条按实际绘制像素区间，零时长点按 ±12px 命中半径。
    const hidden = row.point || row.baselinePoint
      ? x + 12 < node.scrollLeft || x - 12 >= node.scrollLeft + viewport
      : !GanttPresentation.isBarPaintedInViewport(target.item.start, target.item.end, node.scrollLeft, node.scrollLeft + viewport, model.start, width / span);
    if (hidden) node.scrollLeft = Math.max(0, Math.min(width - viewport, x - viewport / 3));
    syncScroll(node);
  }, [target, model, width, viewport, viewportHeight, printing]);
  function pan(left) { const node = owner.current; if (node) { node.scrollLeft = Math.max(0, Math.min(width - viewport, left)); syncScroll(node); } }
  function fit() { setZoom(1); pan(0); }
  function locate(task) {
    const loc = task ? model.barLocations.get(SegmentLaneModel.barKey(task.row_ref, null)) : target, node = owner.current;
    if (!node || !loc) return;
    node.scrollTop = Math.max(0, loc.top - node.clientHeight / 3);
    pan((loc.item.start + loc.item.end - 2 * model.start) / 2 / (model.end - model.start) * width - viewport / 2);
  }
  const currentIndex = selected && candidate.taskOrder.has(selected.row_ref) ? candidate.taskOrder.get(selected.row_ref) : -1;
  function move(direction) {
    const index = currentIndex;
    const task = model.tasks[Math.max(0, Math.min(model.tasks.length - 1, index < 0 ? 0 : index + direction))];
    if (task) { selectCandidate(task, null); locate(task); }
  }
  function zoomKeys(event) {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey || event.target.closest('input,textarea,select,[role=dialog]')) return;
    if (event.key === '/') { event.preventDefault(); search.current.focus(); }
    if (event.key.toLowerCase() === 'l') { event.preventDefault(); locate(); }
    const action = timelineZoomKey(event);
    if (!action) return;
    event.preventDefault();
    if (action === 'fit') fit(); else setZoom(z => timelineZoomStep(z, action === 'in' ? 1 : -1, ZOOM_MAX));
  }
  const renderLeft = printing ? 0 : scroll.left, renderViewport = printing ? width : viewport;
  const geometry = React.useMemo(() => GanttGraph.paths(active, model, width, {
    left: renderLeft, top: printing ? 0 : scroll.top, width: renderViewport, height: printing ? model.height : viewportHeight
  }, { locationIndex }), [active, model, width, renderLeft, renderViewport, scroll.top, viewportHeight, printing, locationIndex]);
  // 打印态按泳道纵向区间一次性二分分桶连线路径，避免每泳道重复全量扫描 geometry.paths。
  const printRowPaths = React.useMemo(() => {
    if (!printing || !model.rows.length) return null;
    const buckets = GanttGraphLayer.bucketPaths(geometry.paths, model.rows.map(row => ({ top: row.top, bottom: row.top + row.height })));
    return new Map(model.rows.map((row, index) => [row.key, buckets[index]]));
  }, [printing, model, geometry]);
  const visible = React.useMemo(() => {
    const rows = printing ? model.rows : M.visibleRows(model.rows, scroll.top - 56, scroll.top + viewportHeight + 56);
    const scale = width / (model.end - model.start), start = model.start + renderLeft / scale, end = model.start + (renderLeft + renderViewport) / scale;
    return rows.map(row => ({ row, items: row.point || row.baselinePoint ? PointGanttModel.visible(row.items, start, end, scale) : GanttPresentation.visiblePaintedItems(row.items, renderLeft, renderLeft + renderViewport, model.start, scale) }));
  }, [model, printing, scroll.top, viewportHeight, width, renderLeft, renderViewport]);
  const axis = React.useMemo(() => GanttPresentation.axis({ start: model.start, end: model.end, width, left: renderLeft, viewport: renderViewport }),
    [model.start, model.end, width, renderLeft, renderViewport]);
  return <section ref={host} className={'rc-gantt' + (expansion.expanded ? ' rc-expanded' : '')} aria-label={subject + '甘特图'} onKeyDown={zoomKeys}>
    <div className="rc-gantt-toolbar"><PlanSegmentUI value={mode} options={Object.entries(M.kindLabels)} onChange={setMode} label={subject + '甘特维度'} />
      {canCompare && <><BC.Toggle state={baseline} />
        <label className="rb-toggle" title="只显示和原安排相比，时间或资源有变化的工序">
          <input type="checkbox" aria-label="只看有变化的工序" checked={displayChangedOnly} onChange={event => filterChanges(event.target.checked)} />只看有变化的工序</label></>}
      <label className="search plan-search"><span className="ic"><ResourceControls.Icon name="search" /></span><input ref={search} type="search" aria-label={'搜索' + subject + '工序'} placeholder="批次、工序、资源" value={query}
        onChange={event => onQuery(event.target.value)} onKeyDown={event => { if (event.key === 'Enter') { event.preventDefault(); move(event.shiftKey ? -1 : 1); } if (event.key === 'Escape') onQuery(''); }} /></label>
      <div className="rc-tools"><TimelineZoom zoom={zoom} max={ZOOM_MAX} scope={subject} onZoom={setZoom} onFit={fit} />
        <Button icon="search" aria-label={'定位选中' + subject + '任务'} title="定位选中任务 (L)" disabled={!target} onClick={() => locate()} />
        <Button icon={expansion.expanded ? 'x' : 'chart-gantt'} aria-label={expansion.expanded ? '收起甘特' : '展开甘特'} title={expansion.expanded ? '返回完整工作区' : '展开甘特工作区'} aria-expanded={expansion.expanded} onClick={expansion.toggle}>{expansion.expanded ? '收起' : '展开'}</Button>
        {toolbarActions}
      </div></div>
    {!data.reference && baseline.enabled && <BC.Source workspace={data} />}
    <BC.Panel state={baseline} rows={model.comparisons} chosen={chosen} onChoose={selectBaseline} workspace={data} />
    <GanttGraphLayer.Controls graph={data.gantt_graph} enabled={chainEnabled} onChange={setChainEnabled} active={active} geometry={geometry} onClear={() => { setHover(null); onSelect(null, null); }} />
    <div className="rc-axis-row"><div className="rc-axis-corner">{M.kindLabels[mode]} / 工序<small>{model.groupCount} 组</small></div><div className="rc-axis"><GanttPresentationUI.Axis axis={axis} width={width} offset={renderLeft} printing={printing} /></div></div>
    <div ref={owner} className="rc-scroll" data-candidate-gantt-scroll role="region" aria-label={subject + '时间安排'} tabIndex={0}
      onScroll={e => { if (!printState.current && !window.matchMedia('print').matches) setScroll({ left: e.currentTarget.scrollLeft, top: e.currentTarget.scrollTop }); setHover(null); }}>
      <div style={{ position: 'relative', width: width + labelWidth, height: Math.max(120, model.height) }}>
        {visible.map(({ row, items }) => <div key={row.key} className="rc-lane" data-candidate-track={row.baseline ? undefined : row.key} data-baseline-track={row.baseline ? row.key : undefined}
          data-gantt-row-kind={row.baseline ? 'original' : row.point ? 'point' : row.normalLaneCount > 1 ? 'overlap' : 'current'} data-gantt-subrow={row.lane + 1}
          style={{ top: row.top, height: row.height }}><div className="rc-lane-label" style={{ height: row.height - 1, paddingTop: row.baseline ? 5 : 7 }} title={row.label + ' · ' + M.laneLabel(row, data.reference)}>
            <strong>{row.label}</strong>{row.baseline ? <span className="rc-lane-kind"> · {M.laneLabel(row, data.reference)}</span> : <small><span className="rc-lane-kind">{M.laneLabel(row, data.reference)}</span> · {row.taskCount} 道</small>}</div>
          <div className="rc-bar-space" style={{ width, height: row.height, overflow: 'hidden' }}>{React.createElement(row.point ? PointLane : Lane, { row, items, model, mode, risks, width, left: renderLeft, viewport: renderViewport, printing, pick, active, reference: data.reference, onSelect: selectCandidate, onBaselineSelect: selectBaseline, onHover: setHover })}</div>
          {printing && <GanttGraphLayer.Lines geometry={geometry} paths={printRowPaths.get(row.key)} width={width} height={row.height} labelWidth={labelWidth} rowTop={row.top} />}</div>)}
        {!printing && <GanttGraphLayer.Lines geometry={geometry} width={width} height={model.height} labelWidth={labelWidth} />}
        {!model.rows.length && <div className="rc-empty">{displayChangedOnly ? '当前范围没有匹配的变更安排。' : '当前范围没有可绘制的安排。'}</div>}</div></div>
    {zoom > 1 && <input type="range" aria-label={subject + '时间轴水平位置'} style={{ width: '100%' }} min="0" max={Math.max(0, width - viewport)} step="any" value={Math.min(scroll.left, Math.max(0, width - viewport))} onChange={e => pan(Number(e.target.value))} />}
    <div className="rc-legend rc-muted"><span><i />安排</span>
      <span><i className="rc-risk" />{hasActualDelivery ? '超期（含实绩）' : '预计超期'}</span><span><i className="rc-on-time" />{hasActualDelivery ? '按期（含实绩）' : '预计按期'}</span><span><i className="rc-fixed" />保存锁定标记</span><span><i className="rc-external" />外协工序</span>
      <span><i className="rc-overlap" />同时段安排分子行显示</span><span>◇ 零工时点独立行，不占资源</span><span className="rc-tools"><Button icon="chevron-left" aria-label={'上一匹配' + subject + '任务'} disabled={currentIndex <= 0} onClick={() => move(-1)} />
        {currentIndex >= 0 && <span>第 {currentIndex + 1} 道匹配</span>}<Button icon="chevron-right" aria-label={'下一匹配' + subject + '任务'} disabled={!model.tasks.length || currentIndex >= model.tasks.length - 1} onClick={() => move(1)} /></span></div>
    {PointContract.isPoint(selected) && <dl className="rc-meta" data-candidate-point-facts><div><dt>安排类型</dt><dd>零工时工序</dd></div><div><dt>发生时间</dt><dd title={M.timeLabel(selected.start)}>{WorkbenchFormat.dateTime(selected.start)}</dd></div><div><dt>本工序占用</dt><dd>0 小时 · 不占设备人员</dd></div></dl>}
    {hover && <div role="tooltip" className="rc-tooltip" style={{ left: Math.max(8, Math.min(innerWidth - 358, hover.x + 12)), top: Math.max(8, Math.min(innerHeight - 238, hover.y + 14)) }}>{hover.text}</div>}
  </section>;
}
RunCandidateGantt.TaskList = TaskList;
export { RunCandidateGantt };
export default RunCandidateGantt;
