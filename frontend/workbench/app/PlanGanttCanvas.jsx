import React from './shared/runtime/react.js';
import M from './PlanGanttModel.js';
import V from './GanttPresentation.js';
import PointGanttModel from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';

function DenseRow({ row, items, model, width, viewport, left, selectedRef, selectedBefore, selectedSegment, active, deliveryRisks, onSelect, onHover }) {
  const ref = React.useRef(null), scale = width / (model.end - model.start);
  const G = PointGanttModel;
  const picked = item => item.task.task_ref === selectedRef && !!row.before === !!selectedBefore && SegmentLaneModel.segmentPicked(selectedSegment, item.segIndex);
  V.useCanvasPaint(ref, (ctx, w, _h, colors) => {
    for (const item of items) {
      const deliveryRow = row.before ? null : deliveryRisks.get(item.task.batch_id);
      const tone = row.before ? 'plan' : M.tone(deliveryRow), y = row.before ? 9 : 7, height = row.before ? 8 : 40;
      const chosen = picked(item);
      const related = !row.before && active.related.has(item.task.task_ref), critical = !row.before && active.critical.has(item.task.task_ref);
      const edge = chosen || related || critical ? colors.gold : colors[tone].edge, lineWidth = chosen || critical ? 2 : related ? 1.5 : 1;
      if (row.point) {
        const x = (item.start - model.start) * scale - left, cy = row.before ? 13 : 27;
        ctx.save(); if (active.target && !row.before && !related && !critical) ctx.globalAlpha = .66;
        G.paint(ctx, x, cy, colors[tone].fill, edge, chosen, lineWidth);
        ctx.restore();
        continue;
      }
      const geom = V.barGeometry(item.start, item.end, model.start, scale, true);
      const paintX = geom.x - left, painted = geom.width;
      const task = item.task, lines = row.before ? null
        : V.taskLines({ sequence: task.sequence, process: task.process_label, batch: task.batch_id, piece: M.pieceLabel(task),
          resource: V.laneResource(model.mode, kind => M.barLabel(item, kind, model.labels)) }, model.mode, painted);
      V.paintBar(ctx, { x: paintX, y, width: painted, height, fill: colors[tone].fill, edge, lineWidth, dashed: row.before,
        texture: !row.before && M.hasConflict(model, task.task_ref, item.segIndex) ? 'conflict' : null, textureColor: colors.overlap.edge,
        textColor: colors[tone].ink, font: colors.font, lines, viewport: w,
        critical, criticalColor: colors.gold, muted: !row.before && !!active.target && !related && !critical,
        onTime: !row.before && deliveryRow && deliveryRow.risk === 'on_time', statusColor: colors.success.edge });
    }
  }, V.palette, [items, selectedRef, selectedBefore, selectedSegment, active, width, left, viewport, deliveryRisks]);
  function hit(event) {
    const box = ref.current.getBoundingClientRect();
    if (row.point) return G.hit(items, event.clientX - box.left, event.clientY - box.top, model, width, left, row.before ? 13 : 27);
    return V.hitPaintedBar(items, event.clientX - box.left + left, model.start, scale, true);
  }
  return <canvas ref={ref} className="plan-row-canvas" data-plan-dense-row data-point-row={row.point || undefined} role="button" tabIndex={0}
    style={{ left, width: viewport }} aria-label={row.label + '，' + row.taskCount + ' 道' + (row.before ? '原安排' : '安排')}
    onMouseMove={event => { const item = hit(event); onHover(item ? { task: item.task, before: row.before, segIndex: item.segIndex, x: event.clientX, y: event.clientY } : null); }}
    onMouseLeave={() => onHover(null)} onClick={event => { const item = hit(event); if (item) onSelect(item.task, row.before, item.segIndex); }}
    onKeyDown={event => {
      if (!['Enter', ' ', 'ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault(); const index = row.items.findIndex(picked);
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? row.items.length - 1 : Math.max(0, Math.min(row.items.length - 1, index + (event.key === 'ArrowLeft' ? -1 : 1)));
      onSelect(row.items[next].task, row.before, row.items[next].segIndex);
    }} />;
}
function Overview({ model, tasks, prepared: facts, cache, width, viewport, left, onPan }) {
  const ref = React.useRef(null);
  if (!cache.current || cache.current.tasks !== tasks) {
    const intervals = [], points = [];
    for (const item of facts.items) {
      if (item.point) points.push(item.start);
      else intervals.push(item);
    }
    cache.current = { tasks, intervals, points, histogram: null };
  }
  const prepared = cache.current;
  V.useCanvasPaint(ref, (ctx, w, h, colors) => {
    let facts = prepared.histogram;
    if (!facts || facts.start !== model.start || facts.end !== model.end || facts.cssWidth !== w) {
      const bins = new Float64Array(Math.max(1, Math.ceil(w)) + 1), bars = [];
      for (const item of prepared.intervals) {
        const start = Math.max(0, Math.floor((item.start - model.start) / (model.end - model.start) * w));
        const end = Math.min(bins.length - 1, Math.max(start + 1, Math.ceil((item.end - model.start) / (model.end - model.start) * w)));
        bins[start]++; bins[end]--;
      }
      let max = 1, count = 0; for (let x = 0; x < bins.length; x++) { count += bins[x]; bins[x] = count; max = Math.max(max, count); }
      for (let x = 0; x < bins.length; x++) if (bins[x]) bars.push({ x, ratio: bins[x] / max });
      facts = { start: model.start, end: model.end, cssWidth: w, bars,
        points: prepared.points.map(at => (at - model.start) / (model.end - model.start) * w) };
      prepared.histogram = facts;
    }
    ctx.fillStyle = colors.primary.edge;
    for (const bar of facts.bars) { const barHeight = 3 + bar.ratio * (h - 8); ctx.fillRect(bar.x, h - barHeight, 1, barHeight); }
    for (const x of facts.points) PointGanttModel.paint(ctx, x, 8, colors.plan.fill, colors.plan.edge, false);
    ctx.strokeStyle = colors.gold; ctx.lineWidth = 2;
    ctx.strokeRect(left / width * w + 1, 1, Math.max(1, Math.min(w - 2, viewport / width * w - 2)), h - 2);
  }, V.palette, [model.start, model.end, prepared, width, left, viewport]);
  return <div className="plan-global">
    <div className="plan-global-labels"><span>全局时间轴</span></div>
    <canvas ref={ref} role="img" aria-label="真实安排时间分布" onClick={event => {
      const r = ref.current.getBoundingClientRect(); onPan((event.clientX - r.left) / r.width * width - viewport / 2);
    }} />
    <input type="range" aria-label="时间轴水平位置" min={0} max={Math.max(0, width - viewport)} step="any" value={Math.min(left, Math.max(0, width - viewport))}
      disabled={width <= viewport} onChange={event => onPan(Number(event.target.value))} />
  </div>;
}
const PlanGanttCanvas = { DenseRow, Overview };
export { PlanGanttCanvas, DenseRow, Overview };
export default PlanGanttCanvas;
