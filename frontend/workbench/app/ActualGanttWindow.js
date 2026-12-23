import SegmentLaneModel from './SegmentLaneModel.js';
import GanttViewport from './GanttViewport.js';

const DAY = 86400000;
const LONG_SPAN_MS = 14 * DAY;
const FOCUS_WINDOW_MS = 7 * DAY;

function dimensions(width) {
  const labelWidth = width < 550 ? 160 : 292;
  return { labelWidth, viewport: GanttViewport.trackViewport(width, labelWidth, 80) };
}
// 记住的查看位置只存时间窗口（中心时刻与跨度）和纵向滚动；横向像素随当时宽度变化，恢复时按当前宽度换算。
function capture(position, viewport, model, zoom) {
  const windowSpan = (model.end - model.start) / zoom;
  return { top: position.top, windowSpan, centerAt: model.start + (position.left / viewport + 0.5) * windowSpan };
}
function restoreZoom(position, model) {
  return Math.max(1, Math.min(1024, (model.end - model.start) / position.windowSpan));
}
function restoreLeft(position, viewport, model, zoom) {
  return GanttViewport.scrollLeftForCenterTime({
    centerTime: position.centerAt,
    viewport,
    trackWidth: viewport * zoom,
    start: model.start,
    end: model.end,
  });
}
// The default window follows the data but never opens beyond 64x: a few hours inside a months-long axis otherwise
// started at 1024x with a board hundreds of thousands of pixels wide and a scrollbar thumb too small to grab.
// Manual zoom still reaches 1024.
const INITIAL_ZOOM_MAX = 64;
function recentFocus(model) {
  const span = model.end - model.start;
  if (!(span > 0)) return { available: false, label: '定位最近报工' };
  const windowSpan = Math.min(span, FOCUS_WINDOW_MS);
  const zoom = Math.max(1, Math.min(INITIAL_ZOOM_MAX, span / Math.max(60000, windowSpan)));
  const clampCenter = (at) => Math.max(model.start, Math.min(model.end, at));
  if (model.latestReport && Number.isFinite(model.latestReport.end)) {
    return {
      available: true,
      label: '定位最近报工',
      centerTime: clampCenter((model.latestReport.start + model.latestReport.end) / 2),
      zoom,
      taskRef: model.latestReport.taskRef,
      reportRef: model.latestReport.reportRef,
      groupId: model.latestReport.groupId ?? null,
    };
  }
  if (Number.isFinite(model.asOf) && model.asOf >= model.start && model.asOf <= model.end) {
    return {
      available: true,
      label: '定位今日',
      centerTime: clampCenter(model.asOf),
      zoom,
      taskRef: null,
      reportRef: null,
      groupId: null,
    };
  }
  return { available: false, label: '定位最近报工' };
}
function initial(model) {
  const span = model.end - model.start;
  if (span > 0) {
    const focus = recentFocus(model);
    if (focus.available && (focus.reportRef !== null || span > LONG_SPAN_MS)) {
      return {
        zoom: focus.zoom,
        centerTime: focus.centerTime,
        taskRef: focus.taskRef,
        reportRef: focus.reportRef,
        groupId: focus.groupId,
      };
    }
  }
  const target = model.dataRange;
  if (!target) return { zoom: 1, centerTime: model.start + span / 2, taskRef: null, reportRef: null, groupId: null };
  const pad = Math.max(60000, (target.end - target.start) * 0.08);
  const start = Math.max(model.start, target.start - pad),
    end = Math.min(model.end, target.end + pad);
  return {
    zoom: Math.max(1, Math.min(INITIAL_ZOOM_MAX, span / Math.max(60000, end - start))),
    centerTime: (start + end) / 2,
    taskRef: null,
    reportRef: null,
    groupId: null,
  };
}
function markBox(mark, model, width, left = 0) {
  const scale = width / (model.end - model.start),
    rawX = (mark.start - model.start) * scale,
    x = rawX - left;
  const size = (mark.end - mark.start) * scale,
    point = mark.kind === 'point' || mark.kind === 'plan-point';
  if (point)
    return {
      x,
      size,
      paintLeft: rawX,
      paintWidth: size,
      hitWidth: 24,
      hitLeft: x - 12,
      faceLeft: 12,
      left: x - 12,
      width: 24,
      top: mark.y,
      height: mark.height,
    };
  const box = SegmentLaneModel.barHitBox(rawX, size, width, { top: mark.y, height: mark.height });
  return {
    x,
    size,
    paintLeft: box.paintLeft,
    paintWidth: box.paintWidth,
    hitWidth: box.hitWidth,
    hitLeft: box.hitLeft - left,
    faceLeft: box.faceLeft,
    left: box.hitLeft - left,
    width: box.hitWidth,
    top: mark.y,
    height: mark.height,
  };
}
function hitMarks(marks, model, width, left, x, y) {
  const hits = [];
  for (const mark of marks) {
    const box = markBox(mark, model, width, left);
    if (SegmentLaneModel.containsPoint2D(box, x, y)) hits.push(mark);
  }
  return hits;
}
const ActualGanttWindow = { dimensions, capture, restoreZoom, restoreLeft, recentFocus, initial, markBox, hitMarks };
export { ActualGanttWindow, dimensions, capture, restoreZoom, restoreLeft, recentFocus, initial, markBox, hitMarks };
export default ActualGanttWindow;
