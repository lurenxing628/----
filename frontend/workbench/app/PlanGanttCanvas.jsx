import React from './shared/runtime/react.js';
import M from './PlanGanttModel.js';
import V from './GanttPresentation.js';
import PointGanttModel from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';

// 密集行在画布上绘条；指针只报时间轴横坐标与行内纵坐标（onPointer），命中、悬浮与点击和 DOM 行的轨道同一套（PlanGantt 的 pointer），
// 条身纵向几何与命中同一份（GanttPresentation.barBody）。键盘方向键与 Home/End 交给 PlanGantt 移动游标与行间焦点（不自动选中或展开抽屉），
// Enter / 空格用当前游标条的完整身份（含侧别与段序号）激活并打开抽屉。画布带行身份 data-plan-dense-row，切换后焦点按它找回。
function DenseRow({
  row,
  items,
  model,
  width,
  viewport,
  left,
  selectedRef,
  selectedBefore,
  selectedSegment,
  cursorBarKey = null,
  active,
  deliveryRisks,
  onSelect,
  onStep,
  onPointer,
}) {
  const ref = React.useRef(null),
    scale = width / (model.end - model.start),
    body = row.before ? V.barBody.planBaseline : V.barBody.current;
  const [focused, setFocused] = React.useState(false);
  const G = PointGanttModel;
  const picked = (item) =>
    item.task.task_ref === selectedRef &&
    !!row.before === !!selectedBefore &&
    SegmentLaneModel.barPicked(selectedSegment, item);
  const cursorIndex = cursorBarKey
    ? row.items.findIndex(
        (item) => SegmentLaneModel.barKey(item.task.task_ref, item.segIndex, item.baseline) === cursorBarKey,
      )
    : row.items.findIndex(picked);
  const cursorItem = cursorIndex >= 0 ? row.items[cursorIndex] : focused ? items[0] || row.items[0] : null;
  const stepFrom = cursorIndex >= 0 ? cursorIndex : cursorItem ? row.items.indexOf(cursorItem) : -1;
  V.useCanvasPaint(
    ref,
    (ctx, w, _h, colors) => {
      let focusBox;
      for (const item of items) {
        const deliveryRow = row.before ? null : deliveryRisks.get(item.task.batch_id);
        const tone = row.before ? 'plan' : M.tone(deliveryRow);
        const chosen = picked(item);
        const isCursor = focused && item === cursorItem;
        const related = !row.before && active.related.has(item.task.task_ref),
          critical = !row.before && active.critical.has(item.task.task_ref);
        const edge = chosen ? colors.selected : related || critical ? colors.gold : colors[tone].edge;
        const lineWidth = chosen || critical ? 2 : related ? 1.5 : 1;
        if (row.point) {
          const x = (item.start - model.start) * scale - left,
            cy = row.before ? 13 : 27;
          ctx.save();
          if (active.target && !row.before && !related && !critical) ctx.globalAlpha = 0.66;
          G.paint(ctx, x, cy, colors[tone].fill, edge, chosen, lineWidth, critical ? colors.gold : null);
          if (isCursor) focusBox = [x - 9, cy - 9, 18, 18];
          ctx.restore();
          continue;
        }
        const geom = V.barGeometry(item.start, item.end, model.start, scale, true);
        const paintX = geom.x - left,
          painted = geom.width;
        const task = item.task,
          lines = row.before
            ? null
            : V.taskLines(
                {
                  sequence: task.sequence,
                  process: task.process_label,
                  batch: task.batch_id,
                  piece: M.pieceLabel(task),
                  resource: M.executorText(
                    task,
                    V.laneResource(model.mode, (kind) => M.barLabel(item, kind)),
                  ),
                },
                model.mode,
                painted,
              );
        V.paintBar(ctx, {
          x: paintX,
          y: body.y,
          width: painted,
          height: body.height,
          fill: colors[tone].fill,
          edge,
          lineWidth,
          dashed: row.before,
          texture: !row.before && M.hasConflict(model, task.task_ref, item.segIndex) ? 'conflict' : null,
          textureColor: colors.overlap.edge,
          textColor: colors[tone].ink,
          font: colors.font,
          lines,
          viewport: w,
          critical,
          criticalColor: colors.gold,
          muted: !row.before && !!active.target && !related && !critical,
          onTime: !row.before && deliveryRow && deliveryRow.risk === 'on_time',
          statusColor: colors.success.edge,
        });
        if (isCursor) focusBox = [paintX, body.y, painted, body.height];
      }
      if (focusBox) V.paintFocus(ctx, colors.text, ...focusBox);
    },
    V.palette,
    [
      items,
      selectedRef,
      selectedBefore,
      selectedSegment,
      cursorBarKey,
      focused,
      active,
      width,
      left,
      viewport,
      deliveryRisks,
    ],
  );
  const at = (event, click) => {
    const box = ref.current.getBoundingClientRect();
    onPointer(event, event.clientX - box.left + left, event.clientY - box.top, click);
  };
  const activeBarKey = cursorItem
    ? SegmentLaneModel.barKey(cursorItem.task.task_ref, cursorItem.segIndex, cursorItem.baseline)
    : undefined;
  return (
    <canvas
      ref={ref}
      className="plan-row-canvas"
      data-plan-dense-row={row.key}
      data-active-bar={activeBarKey}
      data-point-row={row.point || undefined}
      role="button"
      tabIndex={0}
      aria-pressed={cursorItem ? picked(cursorItem) : undefined}
      style={{ left, width: viewport }}
      aria-label={
        row.label +
        '，' +
        row.taskCount +
        ' 道' +
        (row.before ? '原安排' : '安排') +
        (cursorItem
          ? '\n' +
            (cursorItem.baseline ? '原安排\n' : '') +
            M.taskTitle(
              cursorItem.task,
              cursorItem.segIndex,
              !cursorItem.baseline && M.hasConflict(model, cursorItem.task.task_ref, cursorItem.segIndex),
              !cursorItem.baseline && active.critical.has(cursorItem.task.task_ref),
            )
          : '')
      }
      onMouseDown={() => setFocused(false)}
      onFocus={(e) => setFocused(e.currentTarget.matches(':focus-visible'))}
      onBlur={() => setFocused(false)}
      onMouseMove={(event) => at(event, false)}
      onMouseLeave={() => onPointer(null, 0, 0, false)}
      onClick={(event) => at(event, true)}
      onKeyDown={(event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          const item = cursorItem || row.items[0];
          if (item) onSelect(item.task, row.before, item.segIndex);
          return;
        }
        setFocused(true);
        onStep(event, stepFrom);
      }}
    />
  );
}
// 全局时间轴：按每道当前安排真实占用的时间统计像素桶，有实占段的逐段计（历史实绩段与计划尾段，段间空档不计），没有展开段的计整道起止；
// 零工时点画菱形。区间随甘特事实 facts.items 整理一次（它就是缓存身份），时间轴变了只重算像素桶。
function Overview({ model, prepared: facts, cache, width, viewport, left, onPan }) {
  const ref = React.useRef(null);
  if (!cache.current || cache.current.items !== facts.items) {
    const intervals = [],
      points = [];
    for (const item of facts.items) {
      if (item.segments) intervals.push(...item.segments.entries);
      else if (item.point) points.push(item.start);
      else intervals.push(item);
    }
    cache.current = { items: facts.items, intervals, points, histogram: null };
  }
  const prepared = cache.current;
  V.useCanvasPaint(
    ref,
    (ctx, w, h, colors) => {
      let facts = prepared.histogram;
      if (!facts || facts.start !== model.start || facts.end !== model.end || facts.cssWidth !== w) {
        const bins = new Float64Array(Math.max(1, Math.ceil(w)) + 1),
          bars = [];
        for (const item of prepared.intervals) {
          // 显式日期窗外的段与安排不进直方图；跨界的在窗内的像素桶上计数。
          if (item.end <= model.start || item.start >= model.end) continue;
          const start = Math.max(0, Math.floor(((item.start - model.start) / (model.end - model.start)) * w));
          const end = Math.min(
            bins.length - 1,
            Math.max(start + 1, Math.ceil(((item.end - model.start) / (model.end - model.start)) * w)),
          );
          bins[start]++;
          bins[end]--;
        }
        let max = 1,
          count = 0;
        for (let x = 0; x < bins.length; x++) {
          count += bins[x];
          bins[x] = count;
          max = Math.max(max, count);
        }
        for (let x = 0; x < bins.length; x++) if (bins[x]) bars.push({ x, ratio: bins[x] / max });
        facts = {
          start: model.start,
          end: model.end,
          cssWidth: w,
          bars,
          points: prepared.points.map((at) => ((at - model.start) / (model.end - model.start)) * w),
        };
        prepared.histogram = facts;
      }
      ctx.fillStyle = colors.primary.edge;
      for (const bar of facts.bars) {
        const barHeight = 3 + bar.ratio * (h - 8);
        ctx.fillRect(bar.x, h - barHeight, 1, barHeight);
      }
      for (const x of facts.points) PointGanttModel.paint(ctx, x, 8, colors.plan.fill, colors.plan.edge, false);
      ctx.strokeStyle = colors.selected;
      ctx.lineWidth = 2;
      ctx.strokeRect((left / width) * w + 1, 1, Math.max(1, Math.min(w - 2, (viewport / width) * w - 2)), h - 2);
    },
    V.palette,
    [model.start, model.end, prepared, width, left, viewport],
  );
  return (
    <div className="plan-global">
      <div className="plan-global-labels">
        <span>全局时间轴</span>
      </div>
      <canvas
        ref={ref}
        role="img"
        aria-label="真实安排时间分布"
        onClick={(event) => {
          const r = ref.current.getBoundingClientRect();
          onPan(((event.clientX - r.left) / r.width) * width - viewport / 2);
        }}
      />
      <input
        type="range"
        aria-label="时间轴水平位置"
        min={0}
        max={Math.max(0, width - viewport)}
        step="any"
        value={Math.min(left, Math.max(0, width - viewport))}
        disabled={width <= viewport}
        onChange={(event) => onPan(Number(event.target.value))}
      />
    </div>
  );
}
const PlanGanttCanvas = { DenseRow, Overview };
export { PlanGanttCanvas, DenseRow, Overview };
export default PlanGanttCanvas;
