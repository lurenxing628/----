import WorkbenchFormat from './WorkbenchFormat.js';
import { quantityReasons } from './FieldContract.js';
import PointContract from './PointContract.js';
import PointGanttModel, { instant } from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';

// Axis labels only. Business task/scope strings bypass Date so all six fractional digits remain intact.
const wire = value => new Date(value).toISOString().slice(0, 19);
const timeLabel = value => WorkbenchFormat.dateTime(value, { seconds: true, fractions: true });
const number = value => WorkbenchFormat.number(value, { digits: 2 });
const count = value => WorkbenchFormat.number(value, { digits: 0 });
const quantityLabel = (value, reason) => value === null ? quantityReasons[reason] || '未知' : typeof value === 'string' ? value : number(value);
const pieceLabel = task => task.piece_id === null ? '共同工序' : '分件 ' + task.piece_id;
const kindLabels = { machine: '设备', operator: '人员', batch: '批次' };
function scopeWindow(data) {
  const range = WorkbenchFormat.rangeParts(data.time_scope.range_start, data.time_scope.range_end);
  const includesPlanEnd = data.scope.range_start === null && data.plan_span.end_inclusive === true;
  const caption = includesPlanEnd && data.plan_span.start === data.plan_span.end
    ? `计划时刻：${range.startExact}`
    : `计划时间范围：${range.title}（${includesPlanEnd ? '包含末端零工时工序' : '不含结束时刻'}）`;
  return { caption, text: range.text };
}
function scopeCaption(data) {
  return scopeWindow(data).caption;
}
function names(data) {
  return new Map(data.resources.map(row => [row.ref, row.label || row.business_code]));
}
function refLabel(ref, kind, labels) {
  return ref ? labels.get(ref) || kindLabels[kind] + '名称未填写' : '未选' + kindLabels[kind];
}
function resourceLabel(task, mode, labels) {
  return mode === 'batch' ? task.batch_id : refLabel(task[mode + '_ref'], mode, labels);
}
// 一条甘特条占用的设备或人员：实占段条是这一段的（SegmentLaneModel.bars 给出的 seg），整道条是安排行自己的。
const barResource = (item, kind) => item.seg ? item.seg[kind].ref : item.task[kind + '_ref'];
function barLabel(item, mode, labels) {
  if (mode === 'batch') return item.task.batch_id;
  if (item.baseline) {
    if (item.seg) return item.seg[mode].label;
    if (!item.seg && item.task[mode + '_label']) return item.task[mode + '_label'];
  }
  return refLabel(barResource(item, mode), mode, labels);
}
function searchText(task, labels, baseline = false) {
  const ownLabel = kind => (baseline && task[kind + '_label']) || labels.get(task[kind + '_ref']);
  const segLabel = (seg, kind) => baseline ? seg[kind].label : labels.get(seg[kind].ref);
  return [task.batch_id, task.process_label, task.sequence, pieceLabel(task), ownLabel('machine'), ownLabel('operator'),
    ...task.occupied_segments.flatMap(seg => [segLabel(seg, 'machine'), segLabel(seg, 'operator')])].filter(value => value != null).join(' ').toLocaleLowerCase();
}
function heapPush(heap, item) {
  let index = heap.length; heap.push(item);
  while (index > 0) {
    const parent = (index - 1) >> 1;
    if (heap[parent].end <= item.end) break;
    heap[index] = heap[parent]; index = parent;
  }
  heap[index] = item;
}
function heapPop(heap) {
  const first = heap[0], last = heap.pop();
  if (!heap.length) return first;
  let index = 0;
  while (index * 2 + 1 < heap.length) {
    let child = index * 2 + 1;
    if (child + 1 < heap.length && heap[child + 1].end < heap[child].end) child++;
    if (heap[child].end >= last.end) break;
    heap[index] = heap[child]; index = child;
  }
  heap[index] = last; return first;
}
function tracks(items, conflicts = null) {
  const sorted = items.sort((a, b) => a.start - b.start || a.end - b.end || a.task.task_ref.localeCompare(b.task.task_ref));
  const heap = [], result = [];
  let furthest = null;
  for (const item of sorted) {
    if (conflicts) {
      if (furthest && item.start < furthest.end) { conflicts.add(item.task.task_ref); conflicts.add(furthest.task.task_ref); }
      if (!furthest || item.end > furthest.end) furthest = item;
    }
    const lane = heap.length && heap[0].end <= item.start ? heapPop(heap).lane : result.length;
    if (!result[lane]) result[lane] = [];
    result[lane].push(item); heapPush(heap, { end: item.end, lane });
  }
  return result;
}
// 一道安排（当前或原安排）的甘特事实：整道起止、实占段（SegmentLaneModel.parse）与搜索文本，换维度只重新分组。
function taskFact(task, baseline, labels) {
  return { task, baseline, start: instant(task.start), end: instant(task.end), segments: SegmentLaneModel.parse(task.occupied_segments),
    search: searchText(task, labels, baseline), point: PointContract.isPoint(task) };
}
function prepareTasks(data) {
  const labels = names(data), directory = new Map(data.resources.map(row => [row.ref, row]));
  const items = data.tasks.map(task => taskFact(task, false, labels));
  const taskIndex = new Map(items.map(item => [item.task.task_ref, item]));
  // 值班台时间轴的合成数据不带 projections.delivery_risks。
  const deliveryRisks = data.projections && data.projections.delivery_risks ? new Map(data.projections.delivery_risks.items.map(row => [row.batch_id, row])) : null;
  return {
    labels, directory, items, taskIndex, occupancy: new Map(),
    deliveryRisks, start: instant(data.plan_span.start), end: instant(data.plan_span.end),
    scope: { start: instant(data.time_scope.range_start), end: instant(data.time_scope.range_end) }
  };
}
// baselineItems 是按需读取的原安排对照明细（未读取时为 null），读到后取代工作区里不完整的首屏对照。
// 对照项的当前一侧按服务端判别字段 after_in_scope 取：读取范围内的就是工作区里的这道安排（明细只带 task_ref），
// 移出读取范围的是明细自带的完整安排。labels 是读到对照后的资源名称目录：工作区目录只补原安排与移出范围的当前安排
// 实占段自带的名称（已结案批次只在历史原安排次段出现的设备、人员不在工作区目录里），甘特泳道、搜索与详情都查这一份；
// 没读到对照时就是工作区目录。
function prepareBaseline(data, taskFacts, baselineItems = null) {
  const { taskIndex } = taskFacts;
  const comparison = data.projections && data.projections.baseline;
  const rawItems = baselineItems !== null ? baselineItems : comparison && comparison.items;
  const baselineLoaded = Boolean(comparison && comparison.state === 'available' && (baselineItems !== null || comparison.items_complete === true));
  if (!baselineLoaded) return { before: [], baselineLoaded, comparisons: new Map(), changed: new Set(), labels: taskFacts.labels, baselineLabels: taskFacts.labels };
  // 对照明细与工作区同一数据版本（后端按首屏快照重新绑定），读取范围内的当前安排都在工作区的已排工序里。
  const sides = rawItems.map(item => {
    const current = item.after_in_scope ? taskIndex.get(item.after.task_ref) : null;
    return { item, current, after: current ? current.task : item.after };
  });
  const labels = new Map(taskFacts.labels);
  for (const { item, current, after } of sides) for (const side of [item.before, current ? null : after]) if (side) for (const seg of side.occupied_segments)
    for (const resource of [seg.machine, seg.operator]) if (!labels.has(resource.ref)) labels.set(resource.ref, resource.label);
  const baselineLabels = new Map(labels);
  for (const item of rawItems) {
    if (!item.before) continue;
    for (const kind of ['machine', 'operator']) {
      if (item.before_resources && Array.isArray(item.before_resources[kind])) {
        for (const entry of item.before_resources[kind]) if (entry.ref && entry.label) baselineLabels.set(entry.ref, entry.label);
      }
      if (item.before[kind + '_ref'] && item.before[kind + '_label']) baselineLabels.set(item.before[kind + '_ref'], item.before[kind + '_label']);
    }
    for (const seg of item.before.occupied_segments) {
      for (const resource of [seg.machine, seg.operator]) baselineLabels.set(resource.ref, resource.label);
    }
  }
  const before = rawItems.filter(item => item.before).map(item => taskFact(item.before, true, baselineLabels));
  const beforeIndex = new Map(before.map(item => [item.task.task_ref, item]));
  // 起止取已解析的甘特事实：原安排与读取范围内的当前安排各有一份，只有移出范围的当前安排在这里解析。
  const comparisons = new Map(sides.map(({ item, current, after }) => [item.operation_ref, { ...item, after,
    beforeTime: item.before ? beforeIndex.get(item.before.task_ref) : null,
    afterTime: current || (after ? { start: instant(after.start), end: instant(after.end) } : null) }]));
  const changed = new Set(rawItems.filter(item => item.change !== 'unchanged').map(item => item.operation_ref));
  return { before, baselineLoaded, comparisons, changed, labels, baselineLabels };
}
// occupancyProjection 是按需读取的资源占用（未读取时为 null），读到后取代工作区首屏的占用投影。负荷投影的 task_refs 已按
// 实占段拆到各段资源上，是“这道工序在读取范围内占用哪些资源”的唯一来源：taskResources 是安排 → 负荷行（按投影顺序，
// 读取范围内不占资源的安排没有条目）。它只随占用投影变，不随按需到达的原安排对照重建。
function prepareOccupancy(data, occupancyProjection) {
  const occ = occupancyProjection || data.projections.occupancy;
  const occupancy = new Map(), taskResources = new Map();
  for (const row of occ.resources) {
    occupancy.set(row.resource_ref, { resource: row, conflictSegments: row.has_overlap ? row.conflict_segments : [], conflictIntervalsByTask: null });
    for (const ref of row.task_refs) {
      if (!taskResources.has(ref)) taskResources.set(ref, []);
      taskResources.get(ref).push(row);
    }
  }
  return { occupancy, taskResources };
}
function resourceConflictIntervals(entry) {
  if (!entry.conflictIntervalsByTask) {
    const map = new Map();
    for (const seg of entry.conflictSegments) {
      const start = instant(seg.start), end = instant(seg.end);
      for (const ref of seg.task_refs) {
        let list = map.get(ref);
        if (!list) { list = []; map.set(ref, list); }
        list.push({ start, end });
      }
    }
    entry.conflictIntervalsByTask = map;
  }
  return entry.conflictIntervalsByTask;
}
// 三步准备合成一份；baselineFacts 的 labels 取代工作区资源名称目录。
function combinePrepared(taskFacts, baselineFacts, occupancyFacts) {
  return { ...taskFacts, ...baselineFacts, ...occupancyFacts };
}
// 按资源（或批次）分组的甘特条：设备、人员维度有实占段的工序逐段落到各段资源的泳道（SegmentLaneModel.bars）。
function groupBars(facts, mode, labels, directory) {
  const groups = new Map();
  for (const fact of facts) for (const item of SegmentLaneModel.bars(fact, mode)) {
    const id = mode === 'batch' ? item.task.batch_id : barResource(item, mode) || 'unbound';
    if (!groups.has(id)) {
      const label = barLabel(item, mode, labels), resource = directory.get(id);
      groups.set(id, { id, label, code: resource && resource.business_code !== label ? resource.business_code : null, items: [] });
    }
    groups.get(id).items.push(item);
  }
  return groups;
}
function groupPrepared(prepared, mode) {
  const { items, labels, directory, occupancy, start, end } = prepared;
  const conflicts = new Set(), barConflicts = new Set(), G = PointGanttModel, bounds = G.bounds(start, end, items.some(item => item.point));
  const facts = [];
  for (const group of groupBars(items, mode, labels, directory).values()) {
    const overlap = new Set(), resource = occupancy.get(group.id);
    const currentNormal = tracks(group.items.filter(item => !item.point), overlap);
    if (resource && resource.conflictSegments.length) {
      const intervalsByTask = resourceConflictIntervals(resource);
      for (const item of group.items) {
        const intervals = intervalsByTask.get(item.task.task_ref);
        if (intervals && intervals.some(seg => item.start < seg.end && item.end > seg.start)) {
          conflicts.add(item.task.task_ref);
          barConflicts.add(SegmentLaneModel.barKey(item.task.task_ref, item.segIndex, false));
        }
      }
    }
    facts.push({ group, currentNormal, currentPoints: G.prepareTracks(group.items.filter(item => item.point)),
      overlap: overlap.size, occupancy: resource && resource.resource });
  }
  if (mode === 'batch') {
    for (const entry of occupancy.values()) {
      for (const seg of entry.conflictSegments) for (const ref of seg.task_refs) conflicts.add(ref);
    }
  }
  return { mode, groups: facts, start: bounds.start, end: bounds.end, conflicts, barConflicts, items, labels, scope: prepared.scope };
}
function groupBaseline(prepared, mode) {
  const { before, directory, items } = prepared, labels = prepared.baselineLabels || prepared.labels, G = PointGanttModel;
  const baselineGroups = new Map();
  let start = prepared.start, end = prepared.end;
  for (const item of before) { start = Math.min(start, item.start); end = Math.max(end, item.end); }
  for (const [id, group] of groupBars(before, mode, labels, directory).entries()) {
    baselineGroups.set(id, {
      group,
      oldNormal: tracks(group.items.filter(item => !item.point)),
      oldPoints: G.prepareTracks(group.items.filter(item => item.point))
    });
  }
  const comparisonBounds = G.bounds(start, end, items.some(item => item.point) || before.some(item => item.point));
  return { groups: baselineGroups, baselineStart: comparisonBounds.start, baselineEnd: comparisonBounds.end };
}
function matching(prepared, query) {
  const needle = query.trim().toLocaleLowerCase();
  return prepared.items.filter(item => !needle || item.search.includes(needle));
}
// 一组资源的筛选结果：shown 是入选的安排（任务对象），条按所属安排筛；taskCount 是这一组入选的工序数（SegmentLaneModel.taskCount）。
function selectPrepared(grouped, query = '', changedOnly = false, baseline = false, baselineFacts = null, baselineGrouped = null) {
  const changed = baselineFacts ? baselineFacts.changed : new Set();
  const beforeItems = baselineFacts ? baselineFacts.before : [];
  const needle = query.trim().toLocaleLowerCase();
  const tasks = grouped.items.filter(item => (!changedOnly || changed.has(item.task.operation_ref)) && (!needle || item.search.includes(needle))).map(item => item.task);
  const shown = new Set(tasks), taskOrder = new Map(tasks.map((task, index) => [task.task_ref, index]));
  // 筛选结果只交给 layoutPrepared：带它要读的字段，原安排对照的事实仍由调用方从 prepared 读。条的说明与打印明细查的名称目录
  // 是 baselineFacts 带的那份（读到对照后补进了对照专有的名称，prepareBaseline）；没有对照事实时用当前泳道分组时的目录。
  const { mode, conflicts, barConflicts, scope } = grouped, labels = baselineFacts ? baselineFacts.labels : grouped.labels;
  const baselineLabels = baselineFacts && baselineFacts.baselineLabels ? baselineFacts.baselineLabels : labels;
  const current = fact => {
    const bars = fact.group.items.filter(item => shown.has(item.task));
    return { group: fact.group, shown, taskCount: SegmentLaneModel.taskCount(bars, item => item.task), currentNormal: fact.currentNormal.map(lane => lane.filter(item => shown.has(item.task))),
      currentPoints: fact.currentPoints, overlap: fact.overlap, occupancy: fact.occupancy };
  };
  if (!baseline) {
    const groups = grouped.groups.map(fact => ({ ...current(fact), baselineGroup: null, oldNormal: [], oldPoints: [] }));
    return { mode, labels, baselineLabels, conflicts, barConflicts, scope, groups, tasks, taskOrder, start: grouped.start, end: grouped.end };
  }
  for (const item of beforeItems) if ((!changedOnly || changed.has(item.task.operation_ref)) && (!needle || item.search.includes(needle))) shown.add(item.task);
  const seenIds = new Set();
  const groups = grouped.groups.map(fact => {
    seenIds.add(fact.group.id);
    const bFact = baselineGrouped.groups.get(fact.group.id);
    return { ...current(fact),
      baselineGroup: bFact ? bFact.group : null,
      oldNormal: bFact ? bFact.oldNormal.map(lane => lane.filter(item => shown.has(item.task))) : [],
      oldPoints: bFact ? bFact.oldPoints : [] };
  });
  // 只在原安排里出现的资源组只有原安排行，layoutPrepared 给原安排行不挂当前占用。
  for (const [id, bFact] of baselineGrouped.groups.entries()) {
    if (seenIds.has(id)) continue;
    groups.push({
      group: bFact.group, baselineGroup: bFact.group, shown, taskCount: 0, currentNormal: [], currentPoints: [],
      oldNormal: bFact.oldNormal.map(lane => lane.filter(item => shown.has(item.task))),
      oldPoints: bFact.oldPoints, overlap: 0, occupancy: null
    });
  }
  return { mode, labels, baselineLabels, conflicts, barConflicts, scope, groups, tasks, taskOrder, start: baselineGrouped.baselineStart, end: baselineGrouped.baselineEnd };
}
// barLocations 按条身份（SegmentLaneModel.barKey）定位当前安排与原安排叠层的每一条，规则见 SegmentLaneModel.place。
// 每行直接产出本行工序数（taskCount）与整组当前工序数（groupTaskCount），下游时间轴与画布直接读取，不再二次扫描或复制行列表。
function layoutPrepared(prepared, width) {
  const { mode, labels, baselineLabels = labels, start, end, conflicts, barConflicts, tasks, taskOrder, scope } = prepared;
  const rows = [], barLocations = new Map(), G = PointGanttModel;
  let top = 0, groupCount = 0;
  for (const fact of prepared.groups) {
    const { group, shown, currentNormal, oldNormal } = fact, firstRow = rows.length;
    const currentPoints = fact.currentPoints.length ? G.layoutTracks(fact.currentPoints, start, end, width) : [];
    const oldPoints = fact.oldPoints.length ? G.layoutTracks(fact.oldPoints, start, end, width) : [];
    const currentCount = currentNormal.length + currentPoints.length;
    function append(items, before, point, track, trackCount, subrow, index, rowGroup = group) {
      if (!items.length) return;
      const height = before ? 26 : 56;
      const row = { id: rowGroup.id, label: rowGroup.label, code: rowGroup.code, taskCount: SegmentLaneModel.taskCount(items, item => item.task), groupTaskCount: fact.taskCount, items, top, height, before, occupancy: before ? null : fact.occupancy, point, track,
        trackCount, subrow, overlap: point ? 0 : fact.overlap, key: group.id + ':' + index };
      items.forEach(item => SegmentLaneModel.place(barLocations, item.task.task_ref, before, { row: rows.length, top, item }, scope));
      rows.push(row); top += height;
    }
    currentNormal.forEach((items, lane) => append(items, false, false, lane, currentNormal.length, lane + 1, lane));
    currentPoints.forEach((items, lane) => append(items.filter(item => shown.has(item.task)), false, true,
      currentNormal.length + lane, currentPoints.length, lane + 1, currentNormal.length + lane));
    const oldGroup = rows.length === firstRow && fact.baselineGroup ? fact.baselineGroup : group;
    oldNormal.forEach((items, lane) => append(items, true, false, lane, oldNormal.length, lane + 1, currentCount + lane, oldGroup));
    oldPoints.forEach((items, lane) => append(items.filter(item => shown.has(item.task)), true, true,
      oldNormal.length + lane, oldPoints.length, lane + 1, currentCount + oldNormal.length + lane, oldGroup));
    if (rows.length > firstRow) groupCount++;
  }
  return { mode, labels, baselineLabels, rows, height: top, start, end, conflicts, barConflicts, barLocations, tasks, taskOrder, groupCount };
}
function firstIntersecting(items, start) {
  let low = 0, high = items.length;
  while (low < high) { const mid = (low + high) >> 1; if (items[mid].end <= start) low = mid + 1; else high = mid; }
  return low;
}
function visibleRows(rows, start, end) {
  let low = 0, high = rows.length;
  while (low < high) { const mid = (low + high) >> 1; if (rows[mid].top + rows[mid].height < start) low = mid + 1; else high = mid; }
  const result = [];
  for (let index = low; index < rows.length && rows[index].top < end; index++) result.push(rows[index]);
  return result;
}
function tickStep(start, end, width) {
  const span = end > start ? end - start : 1;
  const target = span / Math.max(1, width / 125);
  const steps = [1000, 5000, 15000, 30000, 60000, 300000, 900000, 1800000, 3600000, 10800000, 21600000, 43200000, 86400000, 172800000, 604800000, 2592000000, 31536000000];
  return steps.find(value => value >= target) || Math.ceil(target / 31536000000) * 31536000000;
}
function ticks(start, end, width, left, visibleWidth) {
  const span = end > start ? end - start : 1, step = tickStep(start, end, width);
  const low = start + Math.max(0, left - 150) / width * span, high = Math.min(end, start + (left + visibleWidth + 150) / width * span);
  const result = [];
  for (let at = Math.ceil(low / step) * step; at < high; at += step) result.push({ at, x: (at - start) / span * width, label: wire(at) });
  return result;
}
// segIndex 为 null 是整道工序；给出实占段序号时写这一段的起止与资源，并附整道起止（与 RunCandidateModel.title 同一口径）。
function taskTitle(task, segIndex, labels, conflict, baseline = false) {
  const seg = segIndex === null ? null : task.occupied_segments[segIndex];
  const resource = kind => seg
    ? (baseline ? seg[kind].label : refLabel(seg[kind].ref, kind, labels))
    : ((baseline && task[kind + '_label']) || resourceLabel(task, kind, labels));
  return [task.batch_id + ' · ' + task.sequence + ' ' + task.process_label, pieceLabel(task),
    '本工序目标量：' + quantityLabel(task.quantity) + ' · 计划来源整批量：' + quantityLabel(task.batch_quantity),
    task.quantity_reason ? quantityReasons[task.quantity_reason] : null,
    PointContract.isPoint(task) ? '零工时工序 · 0 小时 · 不占设备人员' : null,
    seg ? SegmentLaneModel.segmentOrdinal(segIndex, task.occupied_segments.length) + timeLabel(seg.start) + ' 至 ' + timeLabel(seg.end) : timeLabel(task.start) + ' 至 ' + timeLabel(task.end),
    seg ? '整道工序：' + timeLabel(task.start) + ' 至 ' + timeLabel(task.end) : null,
    resource('machine') + ' / ' + resource('operator'),
    conflict ? '资源时间冲突（安排重叠）' : null].filter(Boolean).join('\n');
}
function hasConflict(model, taskRef, segIndex) {
  return model.mode === 'batch' ? model.conflicts.has(taskRef) : model.barConflicts.has(SegmentLaneModel.barKey(taskRef, segIndex, false));
}
function tone(deliveryRow) {
  return deliveryRow && deliveryRow.risk === 'overdue' ? 'critical' : 'primary';
}
const PlanGanttModel = { wire, timeLabel, number, count, quantityLabel, pieceLabel, quantityReasons, names, resourceLabel, barLabel, searchText, prepareTasks, prepareBaseline, prepareOccupancy, combinePrepared, groupPrepared, groupBaseline, matching, selectPrepared, layoutPrepared, hasConflict, firstIntersecting, visibleRows, tickStep, ticks, taskTitle, tone, kindLabels, scopeWindow, scopeCaption };
export { PlanGanttModel, wire, timeLabel, number, count, quantityLabel, pieceLabel, quantityReasons, names, resourceLabel, barLabel, searchText, prepareTasks, prepareBaseline, prepareOccupancy, combinePrepared, groupPrepared, groupBaseline, matching, selectPrepared, layoutPrepared, hasConflict, firstIntersecting, visibleRows, tickStep, ticks, taskTitle, tone, kindLabels, scopeWindow, scopeCaption };
export default PlanGanttModel;
