import { barBody, isBarPaintedInViewport } from './GanttPresentation.js';
import SegmentLaneModel from './SegmentLaneModel.js';

function create(graph) {
  const nodes = new Map(),
    operations = new Map(),
    batchFacts = new Map(),
    missingPredecessors = new Map();
  for (const node of graph.nodes) {
    nodes.set(node.task_ref, node);
    operations.set(node.operation_ref, node);
    if (!batchFacts.has(node.batch_id)) {
      const facts = {
        nodes: [],
        edges: [],
        previous: new Map(),
        route: null,
      };
      batchFacts.set(node.batch_id, facts);
    }
    const facts = batchFacts.get(node.batch_id);
    facts.nodes.push(node);
    facts.previous.set(node.task_ref, []);
  }
  for (const to of graph.nodes) {
    const facts = batchFacts.get(to.batch_id);
    let missing = 0;
    for (const parent of to.predecessor_operation_refs) {
      const from = operations.get(parent);
      if (!from) {
        missing++;
        continue;
      }
      facts.previous.get(to.task_ref).push(from);
      facts.edges.push({ from_task_ref: from.task_ref, to_task_ref: to.task_ref, edge_type: 'process' });
    }
    missingPredecessors.set(to.task_ref, missing);
  }
  return {
    graph,
    nodes,
    batchFacts,
    missingPredecessors,
    critical: new Set(graph.critical_task_refs),
    global: edgeIndex(graph.critical_edges.map((edge) => ({ ...edge, kind: 'critical' }))),
    empty: new Map(),
    selected: null,
  };
}
function edgeIndex(edges) {
  const adjacency = new Map();
  edges.forEach((edge, order) => {
    if (!adjacency.has(edge.from_task_ref)) adjacency.set(edge.from_task_ref, []);
    adjacency.get(edge.from_task_ref).push({ edge, order });
  });
  return adjacency;
}
function selection(index, { enabled = false, targetRef = null } = {}) {
  const { graph, critical } = index,
    ready = graph.nodes_complete !== false,
    target = ready ? index.nodes.get(targetRef) || null : null;
  if (ready && enabled)
    return {
      mode: 'critical',
      target,
      critical,
      highlighted: critical.size ? critical : null,
      adjacency: index.global,
    };
  if (!target) return { mode: 'idle', target, critical, highlighted: null, adjacency: index.empty };
  let selected = index.selected;
  if (!selected || selected.batch !== target.batch_id) {
    const facts = index.batchFacts.get(target.batch_id),
      related = new Set();
    facts.nodes.forEach((node) => related.add(node.task_ref));
    selected = {
      batch: target.batch_id,
      related,
      adjacency: edgeIndex(facts.edges.map((edge) => ({ ...edge, kind: 'related' }))),
    };
    index.selected = selected;
  }
  return { mode: 'related', target, critical, highlighted: selected.related, adjacency: selected.adjacency };
}
function isMuted(active, ref, chosen) {
  return !chosen && active.highlighted !== null && !active.highlighted.has(ref);
}
function route(index, targetRef) {
  const target = index.nodes.get(targetRef);
  if (!target) return null;
  const facts = index.batchFacts.get(target.batch_id);
  if (facts.route) return { target, ...facts.route };
  const { nodes, previous } = facts,
    next = new Map(nodes.map((node) => [node.task_ref, []])),
    ordered = [];
  for (const node of nodes) for (const parent of previous.get(node.task_ref)) next.get(parent.task_ref).push(node);
  const pending = new Map(nodes.map((node) => [node.task_ref, previous.get(node.task_ref).length]));
  const compare = (a, b) => a.sequence - b.sequence;
  let layer = nodes.filter((node) => pending.get(node.task_ref) === 0);
  while (layer.length) {
    const following = [];
    for (const node of layer.sort(compare)) {
      ordered.push(node);
      for (const child of next.get(node.task_ref)) {
        const count = pending.get(child.task_ref) - 1;
        pending.set(child.task_ref, count);
        if (!count) following.push(child);
      }
    }
    layer = following;
  }
  facts.route = {
    count: nodes.length,
    previous,
    nodes: ordered,
  };
  return { target, ...facts.route };
}
// 一个已绘条的连线几何：时间区间、条的中线与上下沿（画布纵坐标），以及所在行的上下界。
function anchorPoint(row, start, end, markTop, markHeight) {
  return {
    start,
    end,
    y: markTop + markHeight / 2,
    markTop,
    markBottom: markTop + markHeight,
    top: row.top,
    bottom: row.top + row.height,
  };
}
// 每道工序的连线端点：in 是真实最早开工段（入边落点），out 是真实最晚完工段（出边起点），segments 按实占段序号登记已绘条，
// boxes 是本画布已绘的全部条。计划与候选的条由 SegmentLaneModel.bars 定型：分段条带自己的段序号，批次视图的整道条带各段真实区间
// segmentSpans（落在日期窗内、且在资源焦点上的段，可能一段也没有），首末段显示在甘特上时才是 entry / exit；这里直接按条上的段区间登记，
// 批次视图的段锚点以整道条为 backingBoxes，不再从全部实占段推。端点段没绘在当前画布（日期窗、单资源筛选或其他维度）时对应端为空，这道工序的入边或出边省略，不改连到剩下的其他段。
// 条的纵向几何与绘制同一份（GanttPresentation.barBody）；零工时点取菱形上下沿。candidate 只决定工序身份读安排行编号（row_ref）还是计划任务编号（task_ref）。
function locations(model, { candidate = false } = {}) {
  const result = new Map();
  for (const row of model.rows) {
    if (row.before || row.baseline) continue;
    const markHeight = row.point ? 14 : barBody.current.height,
      markTop = row.top + (row.point ? 27 - markHeight / 2 : barBody.current.y);
    for (const item of row.items) {
      const ref = item.task[candidate ? 'row_ref' : 'task_ref'],
        box = anchorPoint(row, item.start, item.end, markTop, markHeight);
      let point = result.get(ref);
      if (!point) result.set(ref, (point = { in: null, out: null, segments: new Map(), boxes: [] }));
      point.boxes.push(box);
      if (item.entry) point.in = box;
      if (item.exit) point.out = box;
      if (Number.isInteger(item.segIndex)) {
        point.segments.set(item.segIndex, box);
      } else if (item.segmentSpans) {
        for (const [segIndex, span] of item.segmentSpans) {
          point.segments.set(segIndex, {
            ...anchorPoint(row, span.start, span.end, markTop, markHeight),
            backingBoxes: [box],
          });
        }
      }
    }
  }
  return result;
}
function locationIndex(points) {
  const buckets = new Map();
  for (const [ref, point] of points) {
    for (const box of point.boxes) {
      if (!buckets.has(box.top)) buckets.set(box.top, { top: box.top, bottom: box.bottom, entries: [] });
      const bucket = buckets.get(box.top);
      bucket.bottom = Math.max(bucket.bottom, box.bottom);
      bucket.entries.push({ ref, box });
    }
  }
  const rows = Array.from(buckets.values()).sort((a, b) => a.top - b.top);
  let bottom = -Infinity;
  for (const row of rows) {
    bottom = Math.max(bottom, row.bottom);
    row.lastBottom = bottom;
  }
  return { locations: points, rows };
}
function paths(active, model, width, viewport, { locationIndex: prepared, withInset = false, actualBars = false }) {
  if (viewport.width <= 0 || viewport.height <= 0) return { paths: [], criticalVisible: 0, relatedVisible: 0 };
  const points = prepared.locations,
    visible = new Set(),
    visibleBoxes = new Set(),
    span = model.end > model.start ? model.end - model.start : 1,
    scale = width / span;
  const x = (value) => (value - model.start) * scale;
  // 与画布绘条同一口径：区间条按实际绘制像素区间（GanttPresentation.isBarPaintedInViewport），零时长点按 ±12px 命中半径（PointGanttModel.visible），
  // 纵向按条的实际上下沿，不按泳道上下界。
  const leftPx = viewport.left,
    rightPx = viewport.left + viewport.width;
  const rangeStart = model.start + leftPx / scale,
    rangeEnd = model.start + rightPx / scale,
    pointPad = 12 / scale;
  let low = 0,
    high = prepared.rows.length,
    criticalVisible = 0,
    relatedVisible = 0;
  while (low < high) {
    const mid = (low + high) >> 1;
    if (prepared.rows[mid].lastBottom <= viewport.top) low = mid + 1;
    else high = mid;
  }
  // 一道工序有任一已绘条在视口内就算可见，按工序去重计数；连线只画两端真实端点条都在视口内的边。
  // 实际甘特不带段号的 critical 边读冻结端点（criticalIn / criticalOut），related 边读实时首尾（in / out）；
  // 带段序号的边一律从 point.segments 按段序号取对应锚点，找不到时省略，不回退到整道包络条。
  const isSpanVisible = actualBars
    ? (start, end) => {
        const { paintLeft, paintWidth } = SegmentLaneModel.barHitBox(
          (start - model.start) * scale,
          (end - start) * scale,
          width,
        );
        return paintLeft + paintWidth > leftPx && paintLeft < rightPx;
      }
    : (start, end) => isBarPaintedInViewport(start, end, leftPx, rightPx, model.start, scale, withInset);
  const inViewport = (box) =>
    (box.start === box.end
      ? box.start >= rangeStart - pointPad && box.start < rangeEnd + pointPad
      : isSpanVisible(box.start, box.end)) &&
    box.markBottom > viewport.top &&
    box.markTop < viewport.top + viewport.height;
  for (let row = low; row < prepared.rows.length && prepared.rows[row].top < viewport.top + viewport.height; row++) {
    for (const { ref, box } of prepared.rows[row].entries) {
      if (inViewport(box)) {
        visibleBoxes.add(box);
        if (!visible.has(ref)) {
          visible.add(ref);
          if (active.critical.has(ref)) criticalVisible++;
          if (active.mode === 'related' && active.highlighted.has(ref)) relatedVisible++;
        }
      }
    }
  }
  const edgeOut = (point, edge) =>
    Number.isInteger(edge.from_segment)
      ? point.segments.get(edge.from_segment)
      : edge.kind === 'critical' && 'criticalOut' in point
        ? point.criticalOut
        : point.out;
  const edgeIn = (point, edge) =>
    Number.isInteger(edge.to_segment)
      ? point.segments.get(edge.to_segment)
      : edge.kind === 'critical' && 'criticalIn' in point
        ? point.criticalIn
        : point.in;
  const boxVisible = (box) =>
    box &&
    (visibleBoxes.has(box) ||
      (Array.isArray(box.backingBoxes) && inViewport(box) && box.backingBoxes.some((b) => visibleBoxes.has(b))));
  const adjacency = active.adjacency,
    drawnEdges = [];
  for (const ref of visible) {
    const fromPoint = points.get(ref);
    for (const record of adjacency.get(ref) || []) {
      const { edge } = record,
        to = edge.to_task_ref;
      if (!visible.has(to)) continue;
      const from = edgeOut(fromPoint, edge),
        toBox = edgeIn(points.get(to), edge);
      if (boxVisible(from) && boxVisible(toBox)) {
        drawnEdges.push({ from, to: toBox, edge, order: record.order });
      }
    }
  }
  drawnEdges.sort((a, b) => a.order - b.order);
  const drawn = drawnEdges.map(({ from, to, edge }) => {
    const a = x(from.end),
      b = x(to.start);
    let d,
      endY = to.y,
      arrowX = 0,
      arrowY = 0,
      minY,
      maxY;
    if (b < a) {
      // 倒退边按目标真实上下方位选择走廊，水平转折点夹在 [0, width] 内；箭翼方向严格跟随最终进入目标的线段。
      const detourY = to.y < from.y ? from.top + 3 : from.bottom - 3;
      const exitX = Math.max(0, Math.min(width, a + 6));
      const entryX = Math.max(0, Math.min(width, b - 6));
      const exitStep = exitX !== a ? ' H' + exitX : '';
      if (b - entryX >= 4) {
        d = 'M' + a + ',' + from.y + exitStep + ' V' + detourY + ' H' + entryX + ' V' + to.y + ' H' + b;
        arrowX = 4;
      } else {
        endY = detourY < to.markTop ? to.markTop : to.markBottom;
        d = 'M' + a + ',' + from.y + exitStep + ' V' + detourY + ' H' + b + ' V' + endY;
        arrowY = Math.sign(endY - detourY) * Math.min(4, Math.abs(endY - detourY));
      }
      minY = Math.min(from.y, detourY, endY);
      maxY = Math.max(from.y, detourY, endY);
    } else if (from.y === to.y) {
      // 同排相邻或极窄间距保留可辨认的紧凑水平箭头，不额外绕行。
      d = 'M' + a + ',' + from.y + ' H' + b;
      arrowX = b - a < 3 ? 3 : Math.min(4, b - a);
      minY = maxY = from.y;
    } else {
      const down = to.y > from.y,
        startY = down ? from.markBottom : from.markTop;
      endY = down ? to.markTop : to.markBottom;
      minY = Math.min(startY, endY);
      maxY = Math.max(startY, endY);
      if (a === b) {
        d = 'M' + a + ',' + startY + ' V' + endY;
        arrowY = Math.sign(endY - startY) * Math.min(4, Math.abs(endY - startY));
      } else {
        const halfGap = (b - a) / 2,
          halfVert = Math.abs(endY - startY) / 2;
        if (halfGap < 4 && halfVert > halfGap) {
          // 跨行极窄水平间距优先经中线走廊垂直入条，避免箭翼被 1.5px 线宽吞没。
          const midY = (startY + endY) / 2;
          d = 'M' + a + ',' + startY + ' V' + midY + ' H' + b + ' V' + endY;
          arrowY = Math.sign(endY - midY) * Math.min(4, Math.abs(endY - midY));
        } else {
          const middle = (a + b) / 2;
          d = 'M' + a + ',' + startY + ' H' + middle + ' V' + endY + ' H' + b;
          arrowX = Math.min(4, b - middle);
        }
      }
    }
    const wing = Math.min(2.5, Math.abs(arrowX || arrowY));
    const cap = arrowY
      ? ' M' + (b - wing) + ',' + (endY - arrowY) + ' L' + b + ',' + endY + ' L' + (b + wing) + ',' + (endY - arrowY)
      : ' M' + (b - arrowX) + ',' + (endY - wing) + ' L' + b + ',' + endY + ' L' + (b - arrowX) + ',' + (endY + wing);
    const capMinY = arrowY ? Math.min(endY, endY - arrowY) : endY - wing;
    const capMaxY = arrowY ? Math.max(endY, endY - arrowY) : endY + wing;
    const top = Math.min(minY, capMinY) - 1;
    const bottom = Math.max(maxY, capMaxY) + 1;
    return { ...edge, d: d + cap, top, bottom };
  });
  return { paths: drawn, criticalVisible, relatedVisible };
}
const GanttGraph = { create, selection, route, anchorPoint, locations, locationIndex, paths };
export { GanttGraph, create, selection, isMuted, route, anchorPoint, locations, locationIndex, paths };
export default GanttGraph;
