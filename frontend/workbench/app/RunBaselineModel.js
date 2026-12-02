import M, { resourceLabel, segmentResourceLabel } from './RunCandidateModel.js';
import PointContract from './PointContract.js';
import PointGanttModel, { instant } from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import WorkbenchTerms from './WorkbenchTerms.js';

const resourceLabels = { machine: '设备', operator: '人员', supplier: '供应商' };
const sourceLabel = side => WorkbenchTerms.operation_sources[side.source];
const statusLabels = { matched: '可对照安排', newly_scheduled: '新增安排', unscheduled: '候选未排', baseline_only: '仅原安排' };
const searchText = row => [...M.operationSearchTerms(row), ...M.sideSearchTerms(row.candidate), ...M.sideSearchTerms(row.baseline_segment)]
  .filter(value => value != null).join(' ').toLocaleLowerCase();
// segIndex 默认是这一条自己的实占段；批次视图整道一条时由调用方传入投影到这一条上的所选段（与 RunCandidateModel.title 同一口径）。
function title(item, segIndex = item.segIndex) {
  const r = item.comparison, s = item.segment, seg = segIndex === null ? null : s.occupied_segments[segIndex];
  const start = seg ? seg.start : s.start, end = seg ? seg.end : s.end;
  return ['原安排 · ' + r.batch_label + ' · ' + M.number(r.sequence) + ' ' + r.process_label,
    (seg ? SegmentLaneModel.segmentOrdinal(segIndex, s.occupied_segments.length) : '') + M.timeLabel(start) + ' 至 ' + M.timeLabel(end),
    ...(seg ? ['整道工序：' + M.timeLabel(s.start) + ' 至 ' + M.timeLabel(s.end)] : []),
    '来源：' + sourceLabel(s),
    ...Object.keys(resourceLabels).map(kind => resourceLabels[kind] + '：' + (seg && kind !== 'supplier' ? segmentResourceLabel(s, seg, kind) : resourceLabel(s, kind))),
    statusLabels[r.status], ...(r.comparison_available ? Object.keys(resourceLabels).map(kind => resourceLabels[kind] + '变化：' + resourceChange(r, kind)) : [])].join('\n');
}
// 可对照（matched）行两边的资源身份都已知：资源都带永久编号，没有这类资源的一边就是没有。
function resourceChange(row, kind) {
  return row.delta[kind + '_changed'] ? '有' : '无';
}
function push(heap, value) {
  let i = heap.length; heap.push(value);
  while (i > 0) { const p = (i - 1) >> 1; if (heap[p].end <= value.end) break; heap[i] = heap[p]; i = p; } heap[i] = value;
}
function pop(heap) {
  const first = heap[0], last = heap.pop(); if (!heap.length) return first;
  let i = 0;
  while (i * 2 + 1 < heap.length) {
    let child = i * 2 + 1; if (child + 1 < heap.length && heap[child + 1].end < heap[child].end) child++;
    if (heap[child].end >= last.end) break; heap[i] = heap[child]; i = child;
  }
  heap[i] = last; return first;
}
function tracks(items) {
  const heap = [], rows = [];
  items.sort((a, b) => a.start - b.start || a.end - b.end || a.segment.row_ref.localeCompare(b.segment.row_ref));
  for (const item of items) {
    const lane = heap.length && heap[0].end <= item.start ? pop(heap).lane : rows.length;
    if (!rows[lane]) rows[lane] = []; rows[lane].push(item); push(heap, { end: item.end, lane });
  }
  return rows;
}
// 搜索文本随原安排读取结果算一次；换维度、换资源焦点只重新分组。
function prepare(baseline) {
  const facts = baseline ? baseline.comparisons.map(comparison => { const segment = comparison.baseline_segment;
    // 实占段在单资源筛选前按原始 occupied_segments 下标解析（SegmentLaneModel.parse），段序号即叠层条的身份。
    return { comparison, search: searchText(comparison), bar: segment && { comparison, segment, start: instant(segment.start), end: instant(segment.end), point: PointContract.isPoint(segment),
      segments: SegmentLaneModel.parse(segment.occupied_segments) } }; }) : [];
  return { facts };
}
function groupPrepared(prepared, mode, focus) {
  const groups = new Map(), comparisons = []; let start = null, end = null, hasPoints = false;
  function pushItem(item, id, label) {
    start = start === null ? item.start : Math.min(start, item.start); end = end === null ? item.end : Math.max(end, item.end); hasPoints = hasPoints || item.point;
    if (!groups.has(id)) groups.set(id, { id, label, before: [] });
    groups.get(id).before.push(item);
  }
  for (const fact of prepared.facts) {
    const source = fact.bar && M.resourceMatches(fact.bar.segment, focus) ? fact.bar : null;
    // 聚焦资源时，原安排或新安排至少一侧占用这台资源的工序才进对照列表；跨资源迁移的工序两侧事实都保留，
    // 原安排只在它占用当前资源时绘到画布上。两侧都在别的资源上的工序不列出。
    if (source || !focus || fact.comparison.candidate && M.resourceMatches(fact.comparison.candidate, focus)) comparisons.push(fact);
    if (!source) continue;
    for (const item of SegmentLaneModel.bars(source, mode)) {
      if (item.seg) {
        if (!focus || item.seg[focus.kind].ref === focus.ref) pushItem(item, item.seg[mode].ref, segmentResourceLabel(source.segment, item.seg, mode));
        continue;
      }
      const resource = mode === 'batch' ? null : item.segment[mode];
      const id = mode === 'batch' ? source.comparison.batch_ref : resource ? resource.ref : 'baseline-missing:' + item.segment.row_ref;
      pushItem(item, id, mode === 'batch' ? source.comparison.batch_label : resourceLabel(item.segment, mode));
    }
  }
  for (const group of groups.values()) {
    group.intervals = tracks(group.before.filter(item => !item.point)); group.points = PointGanttModel.prepareTracks(group.before.filter(item => item.point));
  }
  return { groups, comparisons, start, end, hasPoints };
}
function selectPrepared(candidate, baseline, query, operationRefs, baselineVisible) {
  const groups = new Map(), needle = query.trim().toLocaleLowerCase();
  const comparisons = (baselineVisible ? baseline.comparisons : []).filter(entry => (!operationRefs || operationRefs.has(entry.comparison.operation_ref)) && (!needle || entry.search.includes(needle))).map(entry => entry.comparison);
  const included = new Set(comparisons.map(row => row.operation_ref));
  for (const group of candidate.groups.values()) groups.set(group.id, { id: group.id, label: group.label, candidate: group, intervals: [], points: [] });
  for (const [id, source] of baselineVisible ? baseline.groups : []) {
    const before = source.before.filter(item => included.has(item.comparison.operation_ref)); if (!before.length) continue;
    const shown = new Set(before), group = groups.get(id) || { id, label: source.label, current: [] };
    groups.set(id, { ...group, shown, intervals: source.intervals.map(lane => lane.filter(item => shown.has(item))), points: source.points });
  }
  let start = candidate.start, end = candidate.end;
  if (baselineVisible && baseline.start !== null) { start = start === null ? baseline.start : Math.min(start, baseline.start); end = end === null ? baseline.end : Math.max(end, baseline.end); }
  if (baselineVisible && baseline.hasPoints) ({ start, end } = PointGanttModel.bounds(start, end, true));
  return { candidate, groups, start, end, comparisons, comparisonRefs: included };
}
// barLocations 按条身份（SegmentLaneModel.barKey）定位，规则见 SegmentLaneModel.place。
function layoutPrepared(prepared, width) {
  const { candidate, start, end } = prepared;
  const rows = [], barLocations = new Map(); let top = 0;
  const scope = Number.isFinite(candidate.rangeStart) && Number.isFinite(candidate.rangeEnd) ? { start: candidate.rangeStart, end: candidate.rangeEnd } : null;
  function append(source) {
    const row = { ...source, top }, baseline = !!row.baseline;
    row.items.forEach(item => SegmentLaneModel.place(barLocations, (baseline ? item.segment : item.task).row_ref, baseline, { row: rows.length, top, item }, scope));
    rows.push(row); top += row.height;
  }
  for (const [id, group] of prepared.groups) {
    const current = group.candidate ? M.groupRows(group.candidate, start, end, width) : group.current;
    current.forEach(append);
    const points = group.points.length ? PointGanttModel.layoutTracks(group.points, start, end, width).map(lane => lane.filter(item => group.shown.has(item))) : [];
    for (const [baselinePoint, lanes] of [[false, group.intervals], [true, points]]) lanes.forEach((items, lane) => { if (items.length) append({
      id, key: 'baseline:' + id + ':' + (baselinePoint ? 'point:' : '') + lane, label: group.label, items,
      taskCount: SegmentLaneModel.taskCount(items, item => item.comparison),
      height: 30, lane, laneCount: lanes.length, baseline: true, baselinePoint
    }); });
  }
  // comparisons 恒为数组：没有原安排或原安排未显示时是空数组。
  return { tasks: candidate.tasks, rows, height: top, barLocations, start, end, groupCount: prepared.groups.size,
    comparisons: prepared.comparisons };
}
const RunBaselineModel = { prepare, groupPrepared, selectPrepared, layoutPrepared, title, resourceChange, sourceLabel, statusLabels };
export { RunBaselineModel, prepare, groupPrepared, selectPrepared, layoutPrepared, title, resourceChange, sourceLabel, statusLabels };
export default RunBaselineModel;
