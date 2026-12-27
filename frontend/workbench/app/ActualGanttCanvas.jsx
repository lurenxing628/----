import React from './shared/runtime/react.js';
import M from './ActualGanttModel.js';
import GanttPresentation, { fitText } from './GanttPresentation.js';
import PointGanttModel from './PointGanttModel.js';
import ActualGanttWindow from './ActualGanttWindow.js';

function DenseRow({
  row,
  marks,
  visibleMarks,
  model,
  width,
  viewport,
  left,
  printing = false,
  cursorMarkKey = null,
  markSelected,
  graphActive,
  onSelect,
  onHover,
  onOverlap,
  onFocusMark,
  onStep,
  renderMark,
}) {
  const ref = React.useRef(null);
  const [focused, setFocused] = React.useState(false);
  const activeIndex = Math.max(
    0,
    cursorMarkKey
      ? marks.findIndex((mark) => mark.key === cursorMarkKey)
      : marks.findIndex((mark) => markSelected(row, mark)),
  );
  const active = marks[activeIndex],
    critical = graphActive.critical.has(row.item.task.task_ref);
  GanttPresentation.useCanvasPaint(
    ref,
    (ctx, w, h, colors) => {
      const paintTrackWidth = printing ? w : width;
      const paintLeftOffset = printing ? 0 : left;
      const related = graphActive.related.has(row.item.task.task_ref);
      let focusBox;
      for (const mark of visibleMarks) {
        const chosen = markSelected(row, mark);
        const box = ActualGanttWindow.markBox(mark, model, paintTrackWidth, paintLeftOffset);
        const paintX = box.paintLeft - paintLeftOffset,
          paintW = box.paintWidth;
        if (!printing && (paintX > w + 12 || paintX + paintW < -12)) continue;
        ctx.save();
        if (graphActive.target && !related && !critical) ctx.globalAlpha = 0.66;
        const tone = mark.kind === 'plan' || mark.kind === 'plan-point' ? colors.plan : colors.primary;
        ctx.fillStyle = tone.fill;
        ctx.strokeStyle = chosen ? colors.selected : critical || related ? colors.gold : tone.edge;
        ctx.setLineDash([]);
        const point = mark.kind === 'point' || mark.kind === 'plan-point';
        if (point) {
          PointGanttModel.paint(
            ctx,
            box.x,
            mark.y + 12,
            ctx.fillStyle,
            ctx.strokeStyle,
            chosen,
            chosen || critical ? 2 : related ? 1.5 : 1,
            critical ? colors.gold : null,
          );
        } else {
          ctx.fillRect(paintX, mark.y, paintW, mark.height);
          ctx.lineWidth = Math.min(chosen ? 2 : related ? 1.5 : 1, paintW);
          ctx.setLineDash(mark.kind === 'plan' ? [3, 2] : []);
          ctx.strokeRect(
            paintX + ctx.lineWidth / 2,
            mark.y + ctx.lineWidth / 2,
            paintW - ctx.lineWidth,
            mark.height - ctx.lineWidth,
          );
          if (critical && mark.kind === 'actual') {
            ctx.fillStyle = colors.gold;
            ctx.fillRect(paintX, mark.y, paintW, 3);
          }
          if (critical && mark.kind === 'plan' && chosen) {
            ctx.fillStyle = colors.gold;
            ctx.fillRect(paintX, mark.y - 2, paintW, 2);
          }
          const label = M.markLabel(mark, row.item, box, paintLeftOffset, w);
          if (label) {
            ctx.font = colors.font;
            ctx.fillStyle = tone.ink;
            ctx.textBaseline = 'middle';
            const top = mark.y + (mark.height - label.lines.length * 16) / 2;
            label.lines.forEach((line, index) => {
              ctx.fillText(fitText(ctx, line, label.width - 12), paintX + label.offset + 6, top + index * 16 + 8);
            });
          }
        }
        if (!printing && focused && mark.key === active.key) {
          focusBox = point ? [box.x - 9, mark.y + 3, 18, 18] : [box.hitLeft, mark.y, box.hitWidth, mark.height];
        }
        ctx.restore();
      }
      if (focusBox) GanttPresentation.paintFocus(ctx, colors.text, ...focusBox);
    },
    GanttPresentation.palette,
    [row, width, viewport, left, printing, markSelected, graphActive, focused, active.key],
    printing,
  );
  function reveal(mark) {
    const board = ref.current.closest('[data-actual-scroll]');
    if (!board) return;
    const box = ActualGanttWindow.markBox(mark, model, width);
    if (box.hitLeft < board.scrollLeft + 12 || box.hitLeft + box.hitWidth > board.scrollLeft + viewport - 12)
      board.scrollLeft = Math.max(0, box.hitLeft - Math.max(12, (viewport - box.hitWidth) / 2));
    const frame = board.getBoundingClientRect(),
      canvas = ref.current.getBoundingClientRect();
    if (canvas.top < frame.top + 52) board.scrollTop += canvas.top - frame.top - 52;
    else if (canvas.bottom > frame.bottom) board.scrollTop += canvas.bottom - frame.bottom;
  }
  function keyDown(event) {
    setFocused(true);
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      event.stopPropagation();
      reveal(active);
      onSelect(row.item, active.report);
      return;
    }
    onStep(event, row, activeIndex);
  }
  function hitsAt(event) {
    const rect = ref.current.getBoundingClientRect(),
      x = event.clientX - rect.left,
      y = event.clientY - rect.top;
    return ActualGanttWindow.hitMarks(visibleMarks, model, width, left, x, y);
  }
  const label =
    '第 ' +
    (activeIndex + 1) +
    ' / ' +
    marks.length +
    ' 个色块；' +
    M.markTitle(active, row.item, model.labels, critical) +
    '；方向键切换色块，Home/End 跳到首末，Enter/空格查看详情';
  return (
    <>
      <canvas
        ref={ref}
        className="fg-row-canvas"
        data-actual-canvas
        data-actual-canvas-row={row.key}
        data-active-mark={active.key}
        role="button"
        tabIndex={0}
        aria-pressed={markSelected(row, active)}
        style={{ left, width: viewport }}
        aria-label={label}
        onMouseDown={() => setFocused(false)}
        onFocus={(e) => {
          const visible = e.currentTarget.matches(':focus-visible');
          setFocused(visible);
          if (visible) reveal(active);
        }}
        onBlur={() => {
          setFocused(false);
          onHover(null);
        }}
        onClick={(e) => {
          const hits = hitsAt(e);
          if (hits.length === 1) {
            onFocusMark(row.key, hits[0].key);
            onSelect(row.item, hits[0].report);
          } else if (hits.length >= 2) {
            onHover(null);
            onOverlap({ row, marks: hits, x: e.clientX, y: e.clientY, trigger: e.currentTarget });
          }
        }}
        onMouseMove={(e) => {
          const hits = hitsAt(e);
          if (!hits.length) onHover(null);
          else if (hits.length === 1)
            onHover({
              item: row.item,
              report: hits[0].report,
              title: M.markTitle(hits[0], row.item, model.labels, critical),
              x: e.clientX,
              y: e.clientY,
            });
          else onHover({ item: row.item, report: null, row, marks: hits, x: e.clientX, y: e.clientY });
        }}
        onMouseLeave={() => onHover(null)}
        onKeyDown={keyDown}
      />
      {visibleMarks
        .filter((mark) => mark.kind === 'point' || mark.kind === 'plan-point')
        .map((mark) => renderMark(mark, true))}
    </>
  );
}
const ActualGanttCanvas = { DenseRow };
export { ActualGanttCanvas, DenseRow };
export default ActualGanttCanvas;
