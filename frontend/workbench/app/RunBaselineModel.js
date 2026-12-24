import M, { resourceLabel, segmentResourceLabel } from './RunCandidateModel.js';
import PointContract from './PointContract.js';
import PointGanttModel from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import ArrangementExecutor from './ArrangementExecutor.js';

const resourceLabels = { machine: '设备', operator: '人员', supplier: ArrangementExecutor.terms.supplier };
const sourceLabel = (side) => WorkbenchTerms.operation_sources[side.source];
const statusLabels = {
  matched: '可对照安排',
  newly_scheduled: '新增安排',
  unscheduled: '候选未排',
  baseline_only: '仅原安排',
};
const searchText = (row) =>
  [...M.operationSearchTerms(row), ...M.sideSearchTerms(row.candidate), ...M.sideSearchTerms(row.baseline_segment)]
    .filter((value) => value != null)
    .join(' ')
    .toLocaleLowerCase();
// segIndex 默认是这一条自己的实占段；批次视图整道一条时由调用方传入投影到这一条上的所选段（与 RunCandidateModel.title 同一口径）。
function title(item, segIndex = item.segIndex) {
  const r = item.comparison,
    s = item.segment,
    seg = segIndex === null ? null : s.occupied_segments[segIndex];
  const start = seg ? seg.start : s.start,
    end = seg ? seg.end : s.end;
  return [
    '原安排 · ' + r.batch_label + ' · ' + M.number(r.sequence) + ' ' + r.process_label,
    (seg ? SegmentLaneModel.segmentOrdinal(segIndex, s.occupied_segments.length, seg) : '') +
      WorkbenchFormat.rangeParts(start, end).text,
    ...(seg ? ['整道工序：' + WorkbenchFormat.rangeParts(s.start, s.end).text] : []),
    '来源：' + sourceLabel(s),
    ...Object.keys(resourceLabels).map(
      (kind) =>
        resourceLabels[kind] +
        '：' +
        (seg && kind !== 'supplier' ? segmentResourceLabel(s, seg, kind) : resourceLabel(s, kind)),
    ),
    statusLabels[r.status],
    ...(r.comparison_available
      ? Object.keys(resourceLabels).map((kind) => resourceLabels[kind] + '变化：' + resourceChange(r, kind))
      : []),
  ].join('\n');
}
// 可对照（matched）行两边的资源身份都已知：资源都带永久编号，没有这类资源的一边就是没有。
function resourceChange(row, kind) {
  return row.delta[kind + '_changed'] ? '有' : '无';
}
function tracks(items) {
  return SegmentLaneModel.packLanes(items, {
    tieBreak: (a, b) => a.segment.row_ref.localeCompare(b.segment.row_ref),
  });
}
// 搜索文本与两侧的甘特事实随原安排读取结果算一次；换维度、换资源焦点只重新分组。bar 是原安排一侧（叠层条的来源），candidate 是对照的
// 候选一侧，只用来按资源焦点判断这一对是否列出。实占段在单资源筛选前按原始 occupied_segments 下标解析（SegmentLaneModel.laneFact），
// 段序号即叠层条的身份。
function prepare(baseline) {
  const facts = baseline
    ? baseline.comparisons.map((comparison) => {
        const segment = comparison.baseline_segment,
          candidate = comparison.candidate;
        return {
          comparison,
          search: searchText(comparison),
          bar:
            segment &&
            SegmentLaneModel.laneFact(segment, { comparison, segment, point: PointContract.isPoint(segment) }),
          candidate: candidate && SegmentLaneModel.laneFact(candidate, {}),
        };
      })
    : [];
  return { facts };
}
// range 是候选一侧的显式日期窗（RunCandidateModel.prepare，完整视图为 null）：原安排叠层与候选条按同一窗入轴。
function groupPrepared(prepared, mode, focus, range) {
  const groups = new Map(),
    comparisons = [];
  let start = null,
    end = null,
    hasPoints = false;
  function pushItem(item, id, label) {
    start = start === null ? item.start : Math.min(start, item.start);
    end = end === null ? item.end : Math.max(end, item.end);
    hasPoints = hasPoints || item.point;
    if (!groups.has(id)) groups.set(id, { id, label, before: [] });
    groups.get(id).before.push(item);
  }
  for (const fact of prepared.facts) {
    const source = fact.bar && (!focus || M.occupies(fact.bar, fact.bar.segment, focus, range)) ? fact.bar : null;
    // 聚焦资源时，原安排或新安排至少一侧在显式日期窗内占用这台资源（RunCandidateModel.occupies，与候选任务表同一判断）的工序才进对照列表；
    // 跨资源迁移的工序两侧事实都保留，原安排只在它占用当前资源时绘到画布上，且只画聚焦资源上的段（SegmentLaneModel.bars）。
    // 两侧都不在这台资源上的工序不列出。
    if (source || !focus || (fact.candidate && M.occupies(fact.candidate, fact.comparison.candidate, focus, range)))
      comparisons.push(fact);
    if (!source) continue;
    for (const item of SegmentLaneModel.bars(source, mode, range, focus)) {
      const resource = mode === 'batch' ? null : item.seg ? item.seg[mode] : item.segment[mode];
      const id = SegmentLaneModel.laneGroup(mode, {
        batchId: source.comparison.batch_ref,
        resourceRef: resource && resource.ref,
        external: ArrangementExecutor.isExternal(item.segment.source),
        zero: item.point,
      });
      const label =
        mode === 'batch' ? source.comparison.batch_label : resource ? resource.label : M.specialLaneLabel(id, mode);
      pushItem(item, id, label);
    }
  }
  for (const group of groups.values()) {
    group.intervals = tracks(group.before.filter((item) => !item.point));
    group.points = PointGanttModel.prepareTracks(group.before.filter((item) => item.point));
  }
  return { groups, comparisons, start, end, hasPoints };
}
function selectPrepared(candidate, baseline, query, operationRefs, baselineVisible) {
  const groups = new Map(),
    needle = SegmentLaneModel.normalizeQuery(query);
  const comparisons = (baselineVisible ? baseline.comparisons : [])
    .filter(
      (entry) =>
        (!operationRefs || operationRefs.has(entry.comparison.operation_ref)) &&
        SegmentLaneModel.matchesSearchTerms(entry.search, needle),
    )
    .map((entry) => entry.comparison);
  const included = new Set(comparisons.map((row) => row.operation_ref));
  for (const group of candidate.groups.values())
    groups.set(group.id, { id: group.id, label: group.label, candidate: group, intervals: [], points: [] });
  for (const [id, source] of baselineVisible ? baseline.groups : []) {
    const before = source.before.filter((item) => included.has(item.comparison.operation_ref));
    if (!before.length) continue;
    const shown = new Set(before),
      group = groups.get(id) || { id, label: source.label, current: [] };
    groups.set(id, {
      ...group,
      shown,
      intervals: source.intervals.map((lane) => lane.filter((item) => shown.has(item))),
      points: source.points,
    });
  }
  const orderedGroups = SegmentLaneModel.orderLaneGroups(groups, candidate.mode);
  // 时间轴：显式日期窗时就是日期窗；完整视图取安排跨度，显示原安排时并入原安排包络，任一侧有零工时点时统一留白一次。
  let start = null,
    end = null,
    points = candidate.hasPoints;
  if (candidate.range) ({ start, end } = candidate.range);
  else {
    if (candidate.span) ({ start, end } = candidate.span);
    if (baselineVisible && baseline.start !== null) {
      start = start === null ? baseline.start : Math.min(start, baseline.start);
      end = end === null ? baseline.end : Math.max(end, baseline.end);
      points = points || baseline.hasPoints;
    }
    ({ start, end } = PointGanttModel.bounds(start, end, points));
  }
  return { candidate, groups: orderedGroups, start, end, comparisons, comparisonRefs: included };
}
// barLocations 按条身份（SegmentLaneModel.barKey）定位，规则见 SegmentLaneModel.place；collapsedBarGroups 按同一身份记下折叠组里
// 通过筛选的候选条与原安排叠层条所在的组（SegmentLaneModel.recordCollapsedBar），选中落在折叠组里时据此展开。
// 屏幕折叠投影与完整打印投影由此分离：collapsed 为 null 或 printing 为 true 时全展开，collapsedBarGroups 为空。
function layoutPrepared(prepared, width, { collapsed = null, printing = false } = {}) {
  const { candidate, start, end } = prepared;
  const rows = [],
    barLocations = new Map(),
    collapsedBarGroups = new Map();
  let top = 0;
  const groupIds = Array.from(prepared.groups.keys());
  const canCollapseExternal = SegmentLaneModel.shouldDefaultCollapseExternal(candidate.mode, groupIds);
  function append(source) {
    const row = { ...source, top },
      baseline = !!row.baseline;
    if (!row.collapsedGroup) {
      row.items.forEach((item) =>
        SegmentLaneModel.place(barLocations, (baseline ? item.segment : item.task).row_ref, baseline, {
          row: rows.length,
          top,
          item,
        }),
      );
    }
    rows.push(row);
    top += row.height;
  }
  for (const [id, group] of prepared.groups) {
    if (SegmentLaneModel.isGroupCollapsed(id, { mode: candidate.mode, groupIds, collapsed, printing })) {
      const ops = new Set();
      const recordCandidate = (item) => {
        ops.add(item.task.operation_ref);
        SegmentLaneModel.recordCollapsedBar(collapsedBarGroups, item.task.row_ref, false, item, id);
      };
      const recordBaseline = (item) => {
        ops.add(item.comparison.operation_ref);
        SegmentLaneModel.recordCollapsedBar(collapsedBarGroups, item.segment.row_ref, true, item, id);
      };
      if (group.candidate) {
        for (const lane of group.candidate.normal) for (const item of lane) recordCandidate(item);
        for (const item of group.candidate.shownPoints) recordCandidate(item);
      }
      for (const lane of group.intervals) for (const item of lane) recordBaseline(item);
      for (const item of group.points) if (group.shown.has(item)) recordBaseline(item);
      if (ops.size > 0) {
        append({
          id,
          key: id + ':collapsed',
          label: group.label,
          items: [],
          taskCount: ops.size,
          height: 40,
          lane: 0,
          laneCount: 1,
          normalLaneCount: 1,
          point: false,
          baseline: false,
          collapsedGroup: true,
        });
      }
      continue;
    }
    const firstIndex = rows.length;
    const current = group.candidate ? M.groupRows(group.candidate, start, end, width) : group.current;
    current.forEach((r) =>
      append({
        ...r,
        collapsibleGroup: !printing && rows.length === firstIndex && id === 'external' && canCollapseExternal,
      }),
    );
    const points = group.points.length
      ? PointGanttModel.layoutTracks(group.points, start, end, width).map((lane) =>
          lane.filter((item) => group.shown.has(item)),
        )
      : [];
    for (const [baselinePoint, lanes] of [
      [false, group.intervals],
      [true, points],
    ])
      lanes.forEach((items, lane) => {
        if (items.length)
          append({
            id,
            key: 'baseline:' + id + ':' + (baselinePoint ? 'point:' : '') + lane,
            label: group.label,
            items,
            taskCount: SegmentLaneModel.taskCount(items, (item) => item.comparison),
            height: 30,
            lane,
            laneCount: lanes.length,
            baseline: true,
            baselinePoint,
            collapsibleGroup: !printing && rows.length === firstIndex && id === 'external' && canCollapseExternal,
          });
      });
  }
  // comparisons 恒为数组：没有原安排或原安排未显示时是空数组。
  return {
    tasks: candidate.tasks,
    rows,
    height: top,
    barLocations,
    collapsedBarGroups,
    start,
    end,
    groupCount: prepared.groups.size,
    comparisons: prepared.comparisons,
  };
}
const RunBaselineModel = {
  prepare,
  groupPrepared,
  selectPrepared,
  layoutPrepared,
  title,
  resourceChange,
  sourceLabel,
  statusLabels,
};
export {
  RunBaselineModel,
  prepare,
  groupPrepared,
  selectPrepared,
  layoutPrepared,
  title,
  resourceChange,
  sourceLabel,
  statusLabels,
};
export default RunBaselineModel;
