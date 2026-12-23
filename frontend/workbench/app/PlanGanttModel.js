import WorkbenchFormat from './WorkbenchFormat.js';
import { quantityReasons } from './FieldContract.js';
import PointContract from './PointContract.js';
import PointGanttModel, { instant } from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import ArrangementExecutor from './ArrangementExecutor.js';

// Axis labels only. Business task/scope strings bypass Date so all six fractional digits remain intact.
const wire = (value) => new Date(value).toISOString().slice(0, 19);
const timeLabel = (value) => WorkbenchFormat.dateTime(value, { seconds: true, fractions: true });
const number = (value) => WorkbenchFormat.number(value, { digits: 2 });
const count = (value) => WorkbenchFormat.number(value, { digits: 0 });
const quantityLabel = (value, reason) =>
  value === null ? quantityReasons[reason] || '未知' : typeof value === 'string' ? value : number(value);
const pieceLabel = (task) => (task.piece_id === null ? '共同工序' : '分件 ' + task.piece_id);
const kindLabels = { machine: '设备', operator: '人员', batch: '批次' };
function scopeWindow(data) {
  const range = WorkbenchFormat.rangeParts(data.time_scope.range_start, data.time_scope.range_end);
  const includesPlanEnd = data.scope.range_start === null && data.plan_span.end_inclusive === true;
  const caption =
    includesPlanEnd && data.plan_span.start === data.plan_span.end
      ? `计划时刻：${range.startExact}`
      : `计划时间范围：${range.title}（${includesPlanEnd ? '包含末端零工时工序' : '不含结束时刻'}）`;
  return { caption, text: range.text };
}
function scopeCaption(data) {
  return scopeWindow(data).caption;
}
function resourceSearchText(code, label) {
  const display = code || label ? WorkbenchFormat.resourceLabel(code, label) : '';
  const terms = [];
  for (const value of [code, label, display]) {
    if (value && !terms.includes(value)) terms.push(value);
  }
  return terms.join(' ');
}
function refLabel(ref, kind, labels) {
  return ref ? labels.get(ref) || kindLabels[kind] + '名称未填写' : '未选' + kindLabels[kind];
}
// 一条甘特条占用的设备或人员：分段条是这一段的（SegmentLaneModel.bars 给出的 seg），整道条是安排行自己的。
const barResource = (item, kind) => (item.seg ? item.seg[kind] && item.seg[kind].ref : item.task[kind + '_ref']);
// 甘特条、悬浮提示、打印与正式工序详情写的名称（A3）：分段条读这一段自己冻结的名称（同一永久资源在历史段与新槽上可以是建稿名与保存名），
// 整道条和工序详情读安排行自己冻结的名称（正式任务与对照的原安排都带 machine_label / operator_label）。外协工序的本厂设备/人员位置
// 经 ArrangementExecutor.slot 写「不适用」，自制缺资源写「未选…」，有资源但没记下名称写「…名称未填写」。泳道按名称目录分组命名（groupBars）；搜索词组见 resourceTerm，不走这里。
const frozenLabel = (resource, kind, source) =>
  !resource || !resource.ref
    ? ArrangementExecutor.slot(source, '未选' + kindLabels[kind])
    : resource.label === null
      ? kindLabels[kind] + '名称未填写'
      : resource.label;
function barLabel(item, mode) {
  if (mode === 'batch') return item.task.batch_id;
  return frozenLabel(
    item.seg ? item.seg[mode] : { ref: item.task[mode + '_ref'], label: item.task[mode + '_label'] },
    mode,
    item.task.source,
  );
}
// 一条甘特条由谁执行（条形副标题、悬浮、打印与工序详情同一句）：外协写这一侧冻结的外协供应商（当前安排与对照的原安排各带 supplier_label），
// 自制写调用方按维度拼好的设备 / 人员冻结名。
const executorText = (task, internalText) =>
  ArrangementExecutor.summary(task.source, task.supplier_label, internalText);
// 一道安排的设备 / 人员搜索词，当前安排与原安排对照同一条规则：取这一侧名称目录的词组（当前安排是工作区资源目录，原安排是
// 原安排自己冻结名称的目录）；安排行或实占段冻结的名称与目录名不同（资源改名）时再加「编码 · 冻结名」词组，条上写的名称和
// 泳道标题都能搜到。原安排一侧的目录本身就是冻结名，不混入改名后的现用名称。
function resourceTerm(ref, label, searchLabels, labels, directory) {
  if (!label || label === labels.get(ref)) return searchLabels.get(ref);
  const resource = directory.get(ref);
  return searchLabels.get(ref) + ' ' + resourceSearchText(resource && resource.business_code, label);
}
function searchText(task, searchLabels, labels, directory) {
  const ownTerm = (kind) => resourceTerm(task[kind + '_ref'], task[kind + '_label'], searchLabels, labels, directory);
  const segTerm = (seg, kind) =>
    seg[kind] ? resourceTerm(seg[kind].ref, seg[kind].label, searchLabels, labels, directory) : null;
  return [
    task.batch_id,
    task.process_label,
    task.sequence,
    pieceLabel(task),
    ...ArrangementExecutor.searchWords(task.source, {
      supplier: task.supplier_label,
      machine: ownTerm('machine'),
      operator: ownTerm('operator'),
    }),
    ...task.occupied_segments.flatMap((seg) => [segTerm(seg, 'machine'), segTerm(seg, 'operator')]),
  ]
    .filter((value) => value != null)
    .join(' ')
    .toLocaleLowerCase();
}
function tracks(items) {
  return SegmentLaneModel.packLanes(items, {
    tieBreak: (a, b) => a.task.task_ref.localeCompare(b.task.task_ref),
  });
}
// 一道安排（当前或原安排）的甘特事实：整道起止、实占段与完整占用包络（SegmentLaneModel.laneFact）及搜索文本（resourceTerm），换维度只重新分组。
function taskFact(task, baseline, searchLabels, labels, directory) {
  return SegmentLaneModel.laneFact(task, {
    task,
    baseline,
    search: searchText(task, searchLabels, labels, directory),
    point: PointContract.isPoint(task),
  });
}
// scope 是读取范围（time_scope，负荷行跳转按它选段：SegmentLaneModel.resourceSegment）；range 是显式日期窗：请求带日期窗（scope.range_start 非空）时就是读取范围，时间轴锁定在它上面，
// 不加零工时点留白、不被原安排撑宽，窗外的条与段不上轴（SegmentLaneModel.bars）；完整计划视图为 null，时间轴取计划跨度。
function prepareTasks(data) {
  const labels = new Map(),
    directory = new Map(),
    searchLabels = new Map();
  for (const row of data.resources) {
    labels.set(row.ref, row.label || row.business_code);
    directory.set(row.ref, row);
    searchLabels.set(row.ref, resourceSearchText(row.business_code, row.label));
  }
  const items = data.tasks.map((task) => taskFact(task, false, searchLabels, labels, directory));
  const taskIndex = new Map(items.map((item) => [item.task.task_ref, item]));
  const deliveryRisks = new Map(data.projections.delivery_risks.items.map((row) => [row.batch_id, row]));
  const scope = { start: instant(data.time_scope.range_start), end: instant(data.time_scope.range_end) };
  const range = data.scope.range_start === null ? null : scope;
  return {
    labels,
    directory,
    items,
    taskIndex,
    occupancy: new Map(),
    deliveryRisks,
    scope,
    range,
    start: range ? range.start : instant(data.plan_span.start),
    end: range ? range.end : instant(data.plan_span.end),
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
  const baselineLoaded = Boolean(
    comparison && comparison.state === 'available' && (baselineItems !== null || comparison.items_complete === true),
  );
  if (!baselineLoaded)
    return {
      before: [],
      baselineLoaded,
      comparisons: new Map(),
      changed: new Set(),
      labels: taskFacts.labels,
      baselineLabels: taskFacts.labels,
    };
  // 对照明细与工作区同一数据版本（后端按首屏快照重新绑定），读取范围内的当前安排都在工作区的已排工序里。
  const sides = rawItems.map((item) => {
    const current = item.after_in_scope ? taskIndex.get(item.after.task_ref) : null;
    return { item, current, after: current ? current.task : item.after };
  });
  const labels = new Map(taskFacts.labels);
  for (const { item, current, after } of sides)
    for (const side of [item.before, current ? null : after])
      if (side)
        for (const seg of side.occupied_segments)
          for (const resource of [seg.machine, seg.operator])
            if (resource && !labels.has(resource.ref)) labels.set(resource.ref, resource.label);
  // 原安排叠层的名称目录取原安排自己冻结的名称：安排行的设备、人员名与各实占段的名称（对照项的 before_resources 由同一行和同一批段合成，不另读）。
  const baselineLabels = new Map(labels);
  for (const item of rawItems) {
    if (!item.before) continue;
    for (const kind of ['machine', 'operator']) {
      if (item.before[kind + '_ref'] && item.before[kind + '_label'])
        baselineLabels.set(item.before[kind + '_ref'], item.before[kind + '_label']);
    }
    for (const seg of item.before.occupied_segments) {
      for (const resource of [seg.machine, seg.operator])
        if (resource) baselineLabels.set(resource.ref, resource.label);
    }
  }
  const baselineSearch = new Map();
  for (const [ref, label] of baselineLabels.entries()) {
    const resource = taskFacts.directory.get(ref);
    baselineSearch.set(ref, resourceSearchText(resource && resource.business_code, label));
  }
  const before = rawItems
    .filter((item) => item.before)
    .map((item) => taskFact(item.before, true, baselineSearch, baselineLabels, taskFacts.directory));
  const beforeIndex = new Map(before.map((item) => [item.task.task_ref, item]));
  // 起止取已解析的甘特事实：原安排与读取范围内的当前安排各有一份，只有移出范围的当前安排在这里解析。
  const comparisons = new Map(
    sides.map(({ item, current, after }) => [
      item.operation_ref,
      {
        ...item,
        after,
        beforeTime: item.before ? beforeIndex.get(item.before.task_ref) : null,
        afterTime: current || (after ? { start: instant(after.start), end: instant(after.end) } : null),
      },
    ]),
  );
  const changed = new Set(rawItems.filter((item) => item.change !== 'unchanged').map((item) => item.operation_ref));
  return { before, baselineLoaded, comparisons, changed, labels, baselineLabels };
}
// occupancyProjection 是按需读取的资源占用（未读取时为 null），读到后取代工作区首屏的占用投影。负荷投影的 task_refs 已按
// 实占段拆到各段资源上，是“这道工序在读取范围内占用哪些资源”的唯一来源：taskResources 是安排 → 负荷行（按投影顺序，
// 读取范围内不占资源的安排没有条目）。它只随占用投影变，不随按需到达的原安排对照重建。
function prepareOccupancy(data, occupancyProjection) {
  const occ = occupancyProjection || data.projections.occupancy;
  const occupancy = new Map(),
    taskResources = new Map();
  for (const row of occ.resources) {
    occupancy.set(row.resource_ref, {
      resource: row,
      conflictSegments: row.has_overlap ? row.conflict_segments : [],
      conflictIntervalsByTask: null,
    });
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
      const start = instant(seg.start),
        end = instant(seg.end);
      for (const ref of seg.task_refs) {
        let list = map.get(ref);
        if (!list) {
          list = [];
          map.set(ref, list);
        }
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
// 按资源（或批次）分组的甘特条：设备、人员维度有实占段的工序逐段落到各段资源的泳道，显式日期窗外的条不上轴（SegmentLaneModel.bars，
// 正式计划没有资源焦点）。
function groupBars(facts, mode, labels, directory, range) {
  const groups = new Map();
  for (const fact of facts)
    for (const item of SegmentLaneModel.bars(fact, mode, range, null)) {
      const resourceRef = mode === 'batch' ? null : barResource(item, mode);
      const external = mode !== 'batch' && !resourceRef && ArrangementExecutor.isExternal(item.task.source);
      const id = SegmentLaneModel.laneGroup(mode, {
        batchId: item.task.batch_id,
        resourceRef,
        external,
        zero: item.point,
      });
      if (!groups.has(id)) {
        const label =
          mode === 'batch'
            ? id
            : id === 'external'
              ? ArrangementExecutor.terms.supplier
              : id === 'zero'
                ? '零工时工序（不占' + kindLabels[mode] + '）'
                : refLabel(resourceRef, mode, labels);
        const resource = directory.get(id);
        groups.set(id, {
          id,
          label,
          code: resource && resource.business_code !== label ? resource.business_code : null,
          items: [],
        });
      }
      groups.get(id).items.push(item);
    }
  return groups;
}
function groupPrepared(prepared, mode) {
  const { items, labels, directory, occupancy, start, end, range } = prepared;
  const conflicts = new Set(),
    barConflicts = new Set(),
    G = PointGanttModel,
    bounds =
      range ||
      G.bounds(
        start,
        end,
        items.some((item) => item.point),
      );
  const facts = [];
  for (const group of groupBars(items, mode, labels, directory, range).values()) {
    const resource = occupancy.get(group.id);
    const currentNormal = tracks(group.items.filter((item) => !item.point));
    if (resource && resource.conflictSegments.length) {
      const intervalsByTask = resourceConflictIntervals(resource);
      for (const item of group.items) {
        const intervals = intervalsByTask.get(item.task.task_ref);
        if (intervals && intervals.some((seg) => item.start < seg.end && item.end > seg.start)) {
          conflicts.add(item.task.task_ref);
          barConflicts.add(SegmentLaneModel.barKey(item.task.task_ref, item.segIndex, false));
        }
      }
    }
    facts.push({
      group,
      currentNormal,
      currentPoints: G.prepareTracks(group.items.filter((item) => item.point)),
      occupancy: resource && resource.resource,
    });
  }
  if (mode === 'batch') {
    for (const entry of occupancy.values()) {
      for (const seg of entry.conflictSegments) for (const ref of seg.task_refs) conflicts.add(ref);
    }
  }
  return { mode, groups: facts, start: bounds.start, end: bounds.end, conflicts, barConflicts, items };
}
// 显示原安排时的时间轴：显式日期窗时仍是日期窗；完整计划视图并入各道原安排的完整占用包络（span：冻结的历史实绩段可以早于
// 原安排起点，不落到轴左外），有零工时点时留白。
function groupBaseline(prepared, mode) {
  const { before, directory, items, baselineLabels, range } = prepared,
    G = PointGanttModel;
  const baselineGroups = new Map();
  for (const [id, group] of groupBars(before, mode, baselineLabels, directory, range).entries()) {
    baselineGroups.set(id, {
      group,
      oldNormal: tracks(group.items.filter((item) => !item.point)),
      oldPoints: G.prepareTracks(group.items.filter((item) => item.point)),
    });
  }
  if (range) return { groups: baselineGroups, baselineStart: range.start, baselineEnd: range.end };
  let start = prepared.start,
    end = prepared.end;
  for (const item of before) {
    start = Math.min(start, item.span.start);
    end = Math.max(end, item.span.end);
  }
  const comparisonBounds = G.bounds(start, end, items.some((item) => item.point) || before.some((item) => item.point));
  return { groups: baselineGroups, baselineStart: comparisonBounds.start, baselineEnd: comparisonBounds.end };
}
function matchesQuery(fact, query) {
  return SegmentLaneModel.matchesSearchTerms(fact.search, SegmentLaneModel.normalizeQuery(query));
}
function matching(prepared, query) {
  const needle = SegmentLaneModel.normalizeQuery(query);
  return prepared.items.filter((item) => SegmentLaneModel.matchesSearchTerms(item.search, needle));
}
// 设备/人员视图经 SegmentLaneModel.orderLaneGroups 将本厂真实资源排在 external / unbound 之前；按批次视图保持原序。
function selectPrepared(
  grouped,
  query = '',
  changedOnly = false,
  baseline = false,
  baselineFacts = null,
  baselineGrouped = null,
) {
  const changed = changedOnly ? baselineFacts.changed : null;
  const needle = SegmentLaneModel.normalizeQuery(query);
  const tasks = grouped.items
    .filter(
      (item) =>
        (!changed || changed.has(item.task.operation_ref)) && SegmentLaneModel.matchesSearchTerms(item.search, needle),
    )
    .map((item) => item.task);
  const shown = new Set(tasks),
    taskOrder = new Map(tasks.map((task, index) => [task.task_ref, index]));
  // 筛选结果只交给 layoutPrepared：带它要读的字段，原安排对照的事实仍由调用方从 prepared 读。
  const { mode, conflicts, barConflicts } = grouped;
  const current = (fact) => {
    const bars = fact.group.items.filter((item) => shown.has(item.task));
    return {
      group: fact.group,
      shown,
      taskCount: SegmentLaneModel.taskCount(bars, (item) => item.task),
      currentNormal: fact.currentNormal.map((lane) => lane.filter((item) => shown.has(item.task))),
      currentPoints: fact.currentPoints,
      occupancy: fact.occupancy,
    };
  };
  let groups,
    start = grouped.start,
    end = grouped.end;
  if (!baseline) {
    groups = grouped.groups.map((fact) => ({ ...current(fact), baselineGroup: null, oldNormal: [], oldPoints: [] }));
  } else {
    for (const item of baselineFacts.before)
      if (
        (!changed || changed.has(item.task.operation_ref)) &&
        SegmentLaneModel.matchesSearchTerms(item.search, needle)
      )
        shown.add(item.task);
    const seenIds = new Set();
    groups = grouped.groups.map((fact) => {
      seenIds.add(fact.group.id);
      const bFact = baselineGrouped.groups.get(fact.group.id);
      return {
        ...current(fact),
        baselineGroup: bFact ? bFact.group : null,
        oldNormal: bFact ? bFact.oldNormal.map((lane) => lane.filter((item) => shown.has(item.task))) : [],
        oldPoints: bFact ? bFact.oldPoints : [],
      };
    });
    // 只在原安排里出现的资源组只有原安排行，layoutPrepared 给原安排行不挂当前占用。
    for (const [id, bFact] of baselineGrouped.groups.entries()) {
      if (seenIds.has(id)) continue;
      groups.push({
        group: bFact.group,
        baselineGroup: bFact.group,
        shown,
        taskCount: 0,
        currentNormal: [],
        currentPoints: [],
        oldNormal: bFact.oldNormal.map((lane) => lane.filter((item) => shown.has(item.task))),
        oldPoints: bFact.oldPoints,
        occupancy: null,
      });
    }
    start = baselineGrouped.baselineStart;
    end = baselineGrouped.baselineEnd;
  }
  return {
    mode,
    conflicts,
    barConflicts,
    groups: SegmentLaneModel.orderLaneGroups(groups, mode, (fact) => fact.group.id),
    tasks,
    taskOrder,
    start,
    end,
  };
}
// barLocations 按条身份（SegmentLaneModel.barKey）定位当前安排与原安排叠层的每一条，规则见 SegmentLaneModel.place；
// collapsedBarGroups 按同一身份记下折叠组里通过筛选的条所在的组（SegmentLaneModel.recordCollapsedBar），选中落在折叠组里时据此展开。
// 每行直接产出本行工序数（taskCount）与整组当前工序数（groupTaskCount），下游时间轴与画布直接读取，不再二次扫描或复制行列表。
// 屏幕折叠投影与完整打印投影由此分离：collapsed 为 null 或 printing 为 true 时全展开，collapsedBarGroups 为空。
function layoutPrepared(prepared, width, { collapsed = null, printing = false } = {}) {
  const { mode, start, end, conflicts, barConflicts, tasks, taskOrder } = prepared;
  const rows = [],
    barLocations = new Map(),
    collapsedBarGroups = new Map(),
    G = PointGanttModel;
  const activeGroupIds = [];
  for (const fact of prepared.groups) {
    const hasItems =
      fact.taskCount > 0 ||
      fact.oldNormal.some((lane) => lane.length) ||
      fact.oldPoints.some((item) => fact.shown.has(item.task));
    if (hasItems) activeGroupIds.push(fact.group.id);
  }
  const canCollapseExternal = SegmentLaneModel.shouldDefaultCollapseExternal(mode, activeGroupIds);
  let top = 0,
    groupCount = 0;
  for (const fact of prepared.groups) {
    const { group, shown, currentNormal, oldNormal } = fact,
      firstRow = rows.length;
    if (SegmentLaneModel.isGroupCollapsed(group.id, { mode, groupIds: activeGroupIds, collapsed, printing })) {
      const ops = new Set();
      const record = (item, before) => {
        ops.add(item.task.operation_ref);
        SegmentLaneModel.recordCollapsedBar(collapsedBarGroups, item.task.task_ref, before, item, group.id);
      };
      for (const lane of currentNormal) for (const item of lane) record(item, false);
      for (const item of fact.currentPoints) if (shown.has(item.task)) record(item, false);
      for (const lane of oldNormal) for (const item of lane) record(item, true);
      for (const item of fact.oldPoints) if (shown.has(item.task)) record(item, true);
      if (!ops.size) continue;
      const height = 40;
      rows.push({
        id: group.id,
        label: group.label,
        code: group.code,
        taskCount: ops.size,
        groupTaskCount: fact.taskCount,
        items: [],
        top,
        height,
        before: false,
        occupancy: null,
        point: false,
        track: 0,
        trackCount: 1,
        subrow: 1,
        key: group.id + ':collapsed',
        collapsedGroup: true,
      });
      top += height;
      groupCount++;
      continue;
    }
    const currentPoints = fact.currentPoints.length ? G.layoutTracks(fact.currentPoints, start, end, width) : [];
    const oldPoints = fact.oldPoints.length ? G.layoutTracks(fact.oldPoints, start, end, width) : [];
    const currentCount = currentNormal.length + currentPoints.length;
    // groupFirst 标出组里的第一行（不论现行安排行还是只剩原安排行）：组名与外协组的折叠按钮只挂在这一行。
    function append(items, before, point, track, trackCount, subrow, index, rowGroup = group) {
      if (!items.length) return;
      const height = before ? 26 : 56,
        groupFirst = rows.length === firstRow;
      const row = {
        id: rowGroup.id,
        label: rowGroup.label,
        code: rowGroup.code,
        taskCount: SegmentLaneModel.taskCount(items, (item) => item.task),
        groupTaskCount: fact.taskCount,
        items,
        top,
        height,
        before,
        occupancy: before ? null : fact.occupancy,
        point,
        track,
        trackCount,
        subrow,
        key: group.id + ':' + index,
        groupFirst,
        collapsibleGroup: !printing && groupFirst && group.id === 'external' && canCollapseExternal,
      };
      items.forEach((item) =>
        SegmentLaneModel.place(barLocations, item.task.task_ref, before, { row: rows.length, top, item }),
      );
      rows.push(row);
      top += height;
    }
    currentNormal.forEach((items, lane) => append(items, false, false, lane, currentNormal.length, lane + 1, lane));
    currentPoints.forEach((items, lane) =>
      append(
        items.filter((item) => shown.has(item.task)),
        false,
        true,
        currentNormal.length + lane,
        currentPoints.length,
        lane + 1,
        currentNormal.length + lane,
      ),
    );
    const oldGroup = rows.length === firstRow && fact.baselineGroup ? fact.baselineGroup : group;
    oldNormal.forEach((items, lane) =>
      append(items, true, false, lane, oldNormal.length, lane + 1, currentCount + lane, oldGroup),
    );
    oldPoints.forEach((items, lane) =>
      append(
        items.filter((item) => shown.has(item.task)),
        true,
        true,
        oldNormal.length + lane,
        oldPoints.length,
        lane + 1,
        currentCount + oldNormal.length + lane,
        oldGroup,
      ),
    );
    if (rows.length > firstRow) groupCount++;
  }
  return {
    mode,
    rows,
    height: top,
    start,
    end,
    conflicts,
    barConflicts,
    barLocations,
    collapsedBarGroups,
    tasks,
    taskOrder,
    groupCount,
  };
}
function firstIntersecting(items, start) {
  let low = 0,
    high = items.length;
  while (low < high) {
    const mid = (low + high) >> 1;
    if (items[mid].end <= start) low = mid + 1;
    else high = mid;
  }
  return low;
}
function visibleRows(rows, start, end) {
  let low = 0,
    high = rows.length;
  while (low < high) {
    const mid = (low + high) >> 1;
    if (rows[mid].top + rows[mid].height < start) low = mid + 1;
    else high = mid;
  }
  const result = [];
  for (let index = low; index < rows.length && rows[index].top < end; index++) result.push(rows[index]);
  return result;
}
function tickStep(start, end, width) {
  const span = end > start ? end - start : 1;
  const target = span / Math.max(1, width / 125);
  const steps = [
    1000, 5000, 15000, 30000, 60000, 300000, 900000, 1800000, 3600000, 10800000, 21600000, 43200000, 86400000,
    172800000, 604800000, 2592000000, 31536000000,
  ];
  return steps.find((value) => value >= target) || Math.ceil(target / 31536000000) * 31536000000;
}
function ticks(start, end, width, left, visibleWidth) {
  const span = end > start ? end - start : 1,
    step = tickStep(start, end, width);
  const low = start + (Math.max(0, left - 150) / width) * span,
    high = Math.min(end, start + ((left + visibleWidth + 150) / width) * span);
  const result = [];
  for (let at = Math.ceil(low / step) * step; at < high; at += step)
    result.push({ at, x: ((at - start) / span) * width, label: wire(at) });
  return result;
}
// segIndex 为 null 是整道工序；给出分段序号时写这一段的角色、起止与资源，并附整道起止（与 RunCandidateModel.title 同一口径）。
function taskTitle(task, segIndex, conflict, critical = false) {
  const seg = segIndex === null ? null : task.occupied_segments[segIndex];
  const resource = (kind) => barLabel({ task, seg }, kind);
  return [
    (critical ? '关键工序 · ' : '') + task.batch_id + ' · ' + task.sequence + ' ' + task.process_label,
    pieceLabel(task),
    '本工序目标量：' + quantityLabel(task.quantity) + ' · 计划来源整批量：' + quantityLabel(task.batch_quantity),
    task.quantity_reason ? quantityReasons[task.quantity_reason] : null,
    PointContract.isPoint(task) ? '零工时工序 · 0 小时 · 不占设备人员' : null,
    seg
      ? SegmentLaneModel.segmentOrdinal(segIndex, task.occupied_segments.length, seg) +
        timeLabel(seg.start) +
        ' 至 ' +
        timeLabel(seg.end)
      : timeLabel(task.start) + ' 至 ' + timeLabel(task.end),
    seg ? '整道工序：' + timeLabel(task.start) + ' 至 ' + timeLabel(task.end) : null,
    executorText(task, resource('machine') + ' / ' + resource('operator')),
    conflict ? '资源时间冲突（安排重叠）' : null,
  ]
    .filter(Boolean)
    .join('\n');
}
// 选中的一条（selected = { task, before, segIndex }）在 mode 维度、显式日期窗内有没有甘特条，与搜索和“只看变化”无关
// （与泳道同一套条与段身份：SegmentLaneModel.bars 入窗，barPicked 判断这一条是否代表所选的段），区分“被筛选藏起”和“本就在日期窗外”。
// 原安排一侧取对照里已解析的原安排事实。
function hasWindowBar(prepared, selected, mode) {
  const fact = selected.before
    ? prepared.comparisons.get(selected.task.operation_ref)?.beforeTime
    : prepared.taskIndex.get(selected.task.task_ref);
  return Boolean(
    fact &&
      SegmentLaneModel.bars(fact, mode, prepared.range, null).some((item) =>
        SegmentLaneModel.barPicked(selected.segIndex, item),
      ),
  );
}
function hasConflict(model, taskRef, segIndex) {
  return model.mode === 'batch'
    ? model.conflicts.has(taskRef)
    : model.barConflicts.has(SegmentLaneModel.barKey(taskRef, segIndex, false));
}
function tone(deliveryRow) {
  return deliveryRow && deliveryRow.risk === 'overdue' ? 'critical' : 'primary';
}
const PlanGanttModel = {
  wire,
  timeLabel,
  number,
  count,
  quantityLabel,
  pieceLabel,
  quantityReasons,
  resourceSearchText,
  barLabel,
  executorText,
  prepareTasks,
  prepareBaseline,
  prepareOccupancy,
  combinePrepared,
  groupPrepared,
  groupBaseline,
  matchesQuery,
  matching,
  selectPrepared,
  layoutPrepared,
  hasWindowBar,
  hasConflict,
  firstIntersecting,
  visibleRows,
  tickStep,
  ticks,
  taskTitle,
  tone,
  kindLabels,
  scopeWindow,
  scopeCaption,
};
export {
  PlanGanttModel,
  wire,
  timeLabel,
  number,
  count,
  quantityLabel,
  pieceLabel,
  quantityReasons,
  resourceSearchText,
  barLabel,
  executorText,
  prepareTasks,
  prepareBaseline,
  prepareOccupancy,
  combinePrepared,
  groupPrepared,
  groupBaseline,
  matchesQuery,
  matching,
  selectPrepared,
  layoutPrepared,
  hasWindowBar,
  hasConflict,
  firstIntersecting,
  visibleRows,
  tickStep,
  ticks,
  taskTitle,
  tone,
  kindLabels,
  scopeWindow,
  scopeCaption,
};
export default PlanGanttModel;
