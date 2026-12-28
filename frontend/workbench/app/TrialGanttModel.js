import ArrangementExecutor from './ArrangementExecutor.js';
import PlanGanttModel from './PlanGanttModel.js';
import PointContract from './PointContract.js';
import { instant as wall } from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import C from './TrialContract.js';

const PAGE_SIZE = 30;
const compareText = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
const trialSideKey = (taskRef, side) => taskRef + ':' + side;
const sideData = (task, side) => (side === 'original' ? task.original : task);
const isZeroActualAnchor = (task, isPoint = PointContract.isPoint(task)) =>
  !isPoint &&
  Boolean(task.execution_anchor && task.execution_anchor.basis === 'completed_actuals') &&
  task.start === task.end;

// 共享资源目录（泳道、搜索、资源占用与调整记录共用，按读取结果身份缓存）：
// 先纳入当前或保存时资源目录，再用任务两侧补齐目录外或缺名资源的冻结真名，出口由 C.resourceLabel 延迟生成占位。
const resourceDirectoryCache = new WeakMap();
function resourceDirectory(data) {
  let directory = resourceDirectoryCache.get(data);
  if (!directory) {
    const names = new Map();
    for (const k of ['machines', 'operators']) {
      for (const r of data.resources[k]) {
        names.set(r.ref, { code: r.business_code, label: r.label });
      }
    }
    for (const t of data.tasks) {
      for (const side of [t, t.original]) {
        for (const kind of ['machine', 'operator']) {
          const ref = side[kind + '_ref'];
          if (ref === null) continue;
          const existing = names.get(ref);
          const label = side[kind + '_label'];
          if (!existing || (existing.label === null && label !== null)) {
            names.set(ref, { code: side[kind + '_code'], label });
          }
        }
      }
    }
    const name = (ref, code = null) => {
      const resource = names.get(ref);
      return resource ? C.resourceLabel(ref, resource.code, resource.label) : C.resourceLabel(ref, code, null);
    };
    const search = (ref, code, label) =>
      ref === null ? name(ref) : name(ref) + ' ' + PlanGanttModel.resourceSearchText(code, label);
    const searchRef = (ref) => {
      if (ref === null) return name(ref);
      const resource = names.get(ref);
      return resource ? search(ref, resource.code, resource.label) : name(ref);
    };
    directory = { name, search, searchRef };
    resourceDirectoryCache.set(data, directory);
  }
  return directory;
}
const resourceNames = (data) => resourceDirectory(data).name;

// 试调一侧（current / original）按扁平 occupancy 展开为甘特条：
// 点事件、当前侧零时长实绩锚及无实占段安排保留 segIndex=null 独立条目；有实占段时同时保留全部真实占用段（点预约补报正时长实绩后
// 与实绩段并存，同一工序同资源分次报工保留多段不去重，segCount 只统计占用段），复用 SegmentLaneModel.barKey 生成稳定条身份。
function sideBars(task, side) {
  const isOriginal = side === 'original';
  const raw = sideData(task, side);
  const isPoint = PointContract.isPoint(raw);
  const isZeroActual = !isOriginal && isZeroActualAnchor(task, isPoint);
  const bars = [];
  if (isPoint || isZeroActual || !raw.occupancy.length) {
    bars.push({
      task,
      side,
      isOriginal,
      kind: isPoint ? 'point' : isZeroActual ? 'zero_actual' : 'bar',
      key: SegmentLaneModel.barKey(task.task_ref, null, isOriginal),
      start: raw.start,
      end: raw.end,
      startMs: wall(raw.start),
      endMs: wall(raw.end),
      machine_ref: raw.machine_ref,
      operator_ref: raw.operator_ref,
      seg: null,
      segIndex: null,
      segCount: 0,
    });
  }
  for (let segIndex = 0; segIndex < raw.occupancy.length; segIndex++) {
    const seg = raw.occupancy[segIndex];
    bars.push({
      task,
      side,
      isOriginal,
      kind: 'bar',
      key: SegmentLaneModel.barKey(task.task_ref, segIndex, isOriginal),
      start: seg.start,
      end: seg.end,
      startMs: wall(seg.start),
      endMs: wall(seg.end),
      machine_ref: seg.machine_ref,
      operator_ref: seg.operator_ref,
      seg,
      segIndex,
      segCount: raw.occupancy.length,
    });
  }
  return bars;
}

function entryLaneGroup(entry, mode) {
  return SegmentLaneModel.laneGroup(mode, {
    batchId: entry.task.batch_ref,
    resourceRef: mode === 'batch' ? null : entry[mode + '_ref'],
    external: entry.task.source === 'external',
    zero: entry.kind === 'point' || entry.kind === 'zero_actual',
  });
}

// 按任务数组身份一次展开双侧全部安排与实占段，同时产出：
// 1. barsByTaskSide（任务×侧的稳定条目列表）；
// 2. drawableLanes（甘特与结果页「资源占用」共用的可绘设备/人员泳道集合，含历史实绩段资源）；
// 3. bounds 与 placement（两侧安排与全部分段的时间轴并集及位置百分比）。
const preparedTasksCache = new WeakMap();
function prepareTasks(tasks) {
  let cached = preparedTasksCache.get(tasks);
  if (!cached) {
    let low = Infinity;
    let high = -Infinity;
    const barsByTaskSide = new Map();
    const drawableLanes = { machine: new Set(), operator: new Set() };
    const entries = [];
    for (const task of tasks) {
      for (const side of ['current', 'original']) {
        const raw = sideData(task, side);
        low = Math.min(low, wall(raw.start));
        high = Math.max(high, wall(raw.end));
        const list = sideBars(task, side);
        barsByTaskSide.set(trialSideKey(task.task_ref, side), list);
        for (const entry of list) {
          low = Math.min(low, entry.startMs);
          high = Math.max(high, entry.endMs);
          entries.push(entry);
          for (const kind of ['machine', 'operator']) {
            const group = entryLaneGroup(entry, kind);
            if (SegmentLaneModel.isRealResourceGroup(group)) drawableLanes[kind].add(group);
          }
        }
      }
    }
    const hasSpan = Number.isFinite(low);
    const pad = hasSpan ? Math.max(60000, (high - low) * 0.025) : 60000;
    const bounds = hasSpan ? { start: low - pad, end: high + pad } : { start: 0, end: 60000 };
    const range = bounds.end - bounds.start;
    const placement = new Map(
      entries.map((entry) => {
        const leftShare = (entry.startMs - bounds.start) / range;
        const share = (entry.endMs - entry.startMs) / range;
        const style = { left: leftShare * 100 + '%', width: share * 100 + '%' };
        if (entry.endMs > entry.startMs) style.minWidth = SegmentLaneModel.MIN_BAR_PAINT_PX + 'px';
        return [entry.key, { start: entry.startMs, end: entry.endMs, leftShare, share, style }];
      }),
    );
    cached = { bounds, barsByTaskSide, drawableLanes, placement };
    preparedTasksCache.set(tasks, cached);
  }
  return cached;
}

function drawableResourceLanes(tasks) {
  return prepareTasks(tasks).drawableLanes;
}

function trialGroupLabel(mode, group, sampleTask, name) {
  if (mode === 'batch') return sampleTask.batch_id + ' · ' + sampleTask.part_name;
  const kindLabel = mode === 'machine' ? '设备' : '人员';
  if (group === 'external') return ArrangementExecutor.terms.supplier;
  if (group === 'zero') return '零工时工序（不占' + kindLabel + '）';
  if (group === 'unbound') return '未指定' + kindLabel;
  return name(group);
}

// 「原显示范围」只表达来源实际生效的结构筛选：成对起止（半开窗）、批次（显式 [] 表示零匹配）、资源。
// 只有 query（只用来初始化搜索框）或只有 resource_type（只是分组偏好）时没有结构筛选，返回 null：不筛行、不显示开关、不揭示。
// 同时限定时间窗与设备/人员资源时，按同一占用段同时命中时间窗与该资源判断，与源端 SegmentLaneModel.entryShown 一致；
// 单独时间窗按整道工序的选定安排（点、零时长实绩锚各按发生时刻）或任一有效占用段判断；单独设备/人员只看实际占用段（occupancy），
// 与候选页按正时长实占筛资源同一口径：不占设备人员的零工时点不算命中，报工更正后的资源按更正后的段判断。
function scopeFilter(scope) {
  const low = scope.range_start;
  const high = scope.range_end;
  const resource = scope.resource_ref;
  const windowed = low !== undefined;
  const batches = scope.batch_refs === undefined ? null : new Set(scope.batch_refs);
  if (!windowed && !batches && resource === undefined) return null;
  const field = scope.resource_type + '_ref';
  const sameSegment = windowed && resource !== undefined && scope.resource_type !== 'batch';
  const inWindow = (task) =>
    (isZeroActualAnchor(task) ? task.start >= low && task.start < high : PointContract.overlaps(task, low, high)) ||
    task.occupancy.some((segment) => PointContract.overlaps(segment, low, high));
  const onResource = (task) =>
    scope.resource_type === 'batch'
      ? task.batch_ref === resource
      : task.occupancy.some((segment) => segment[field] === resource);
  return (task) => {
    if (batches && !batches.has(task.batch_ref)) return false;
    if (sameSegment) {
      return task.occupancy.some(
        (segment) => PointContract.overlaps(segment, low, high) && segment[field] === resource,
      );
    }
    return (!windowed || inWindow(task)) && (resource === undefined || onResource(task));
  };
}

// 任务对象只读、刷新读回新对象，资源搜索词函数随资源表一起换新（resourceDirectory）：同一任务配同一份资源表、同一对照开关时搜索文本只拼一次。
// 对照原安排（baseline）开着时，搜索同时覆盖原侧冻结的执行主体（原外协供应商、原设备 / 人员），按旧供应商名也能搜到；关着时只搜当前侧。
const searchCache = new WeakMap();
function matchesQuery(task, needle, search, searchRef, baseline) {
  if (!needle) return true;
  let cached = searchCache.get(task);
  if (!cached || cached.search !== search || cached.baseline !== baseline) {
    const words = (side) => [
      ...ArrangementExecutor.searchWords(task.source, {
        supplier: side.supplier_label,
        machine: search(side.machine_ref, side.machine_code, side.machine_label),
        operator: search(side.operator_ref, side.operator_code, side.operator_label),
      }),
      ...side.occupancy.flatMap((seg) => [searchRef(seg.machine_ref), searchRef(seg.operator_ref)]),
    ];
    cached = {
      search,
      baseline,
      text: [
        task.batch_id,
        task.part_no,
        task.part_name,
        task.process_label,
        ...words(task),
        ...(baseline ? words(task.original) : []),
      ]
        .join(' ')
        .toLowerCase(),
    };
    searchCache.set(task, cached);
  }
  return cached.text.includes(needle);
}

function matching(data, filter, query, changed, search, searchRef, baseline) {
  const needle = query.trim().toLowerCase();
  return data.tasks.filter(
    (t) => (!changed || t.changed) && (!filter || filter(t)) && matchesQuery(t, needle, search, searchRef, baseline),
  );
}

// 同一工序在同一泳道内按 side 分轨（packLanes 分区路径保证数值时间排序、零时长点/实绩锚独立轨、同侧不重叠段复用轨道），
// 同轨序号配成一行，实际行数取两侧轨数较大值（关闭原安排时排除原侧贡献），传入新数组不污染共享 barsByTaskSide。
function packTaskGroupRows(taskGroup) {
  const packed = SegmentLaneModel.packLanes(
    taskGroup.entries.map((entry) => ({
      start: entry.startMs,
      end: entry.endMs,
      entry,
    })),
    {
      partitionKey: (item) => item.entry.side,
      tieBreak: (a, b) => (a.entry.segIndex ?? -1) - (b.entry.segIndex ?? -1),
    },
  );
  const currentLanes = [];
  const originalLanes = [];
  for (const lane of packed) {
    const laneEntries = lane.map((item) => item.entry);
    if (laneEntries[0].side === 'original') originalLanes.push(laneEntries);
    else currentLanes.push(laneEntries);
  }
  const laneCount = Math.max(currentLanes.length, originalLanes.length);
  const rows = [];
  for (let laneIndex = 0; laneIndex < laneCount; laneIndex++) {
    const currentBars = currentLanes[laneIndex] || [];
    const originalBars = originalLanes[laneIndex] || [];
    rows.push({
      t: taskGroup.t,
      group: taskGroup.group,
      rowKey: taskGroup.t.task_ref + ':' + taskGroup.group + ':lane:' + laneIndex,
      currentBars,
      originalBars,
      ghost: currentBars.length === 0,
    });
  }
  return rows;
}

function buildGroups({ tasks, prepared, mode, baseline, name }) {
  const { barsByTaskSide } = prepared;
  const byGroup = new Map();
  const push = (group, item) => {
    let bucket = byGroup.get(group);
    if (!bucket) byGroup.set(group, (bucket = []));
    bucket.push(item);
  };
  for (const t of tasks) {
    const taskGroups = new Map();
    const ensureGroup = (group) => {
      let entry = taskGroups.get(group);
      if (!entry) {
        entry = { t, group, entries: [], currentEntries: [], originalEntries: [] };
        taskGroups.set(group, entry);
      }
      return entry;
    };
    for (const entry of barsByTaskSide.get(trialSideKey(t.task_ref, 'current'))) {
      const bucket = ensureGroup(entryLaneGroup(entry, mode));
      bucket.entries.push(entry);
      bucket.currentEntries.push(entry);
    }
    if (baseline) {
      for (const entry of barsByTaskSide.get(trialSideKey(t.task_ref, 'original'))) {
        const bucket = ensureGroup(entryLaneGroup(entry, mode));
        bucket.entries.push(entry);
        bucket.originalEntries.push(entry);
      }
    }
    for (const bucket of taskGroups.values()) {
      const leadBars = bucket.currentEntries.length ? bucket.currentEntries : bucket.originalEntries;
      let sortStart = leadBars[0].start;
      let sortStartMs = leadBars[0].startMs;
      for (let i = 1; i < leadBars.length; i++) {
        if (
          leadBars[i].startMs < sortStartMs ||
          (leadBars[i].startMs === sortStartMs && leadBars[i].start < sortStart)
        ) {
          sortStart = leadBars[i].start;
          sortStartMs = leadBars[i].startMs;
        }
      }
      bucket.sortStart = sortStart;
      bucket.sortStartMs = sortStartMs;
      push(bucket.group, bucket);
    }
  }
  let orderedEntries;
  if (mode === 'batch') {
    orderedEntries = Array.from(byGroup.entries());
  } else {
    const realEntries = [];
    const specialEntries = [];
    for (const entry of byGroup.entries()) {
      if (SegmentLaneModel.isRealResourceGroup(entry[0])) realEntries.push(entry);
      else specialEntries.push(entry);
    }
    realEntries.sort((a, b) => compareText(name(a[0]), name(b[0])) || compareText(a[0], b[0]));
    orderedEntries = SegmentLaneModel.orderLaneGroups(realEntries.concat(specialEntries), mode, (entry) => entry[0]);
  }
  const groupList = [];
  const allRows = [];
  for (const [group, taskGroups] of orderedEntries) {
    taskGroups.sort(
      (a, b) =>
        a.sortStartMs - b.sortStartMs ||
        compareText(a.sortStart, b.sortStart) ||
        compareText(a.t.task_ref, b.t.task_ref),
    );
    const rows = [];
    for (const taskGroup of taskGroups) {
      for (const row of packTaskGroupRows(taskGroup)) {
        rows.push(row);
        allRows.push(row);
      }
    }
    groupList.push({
      id: group,
      label: trialGroupLabel(mode, group, rows[0].t, name),
      rows,
      count: SegmentLaneModel.taskCount(rows, (r) => r.t),
    });
  }
  return { groupList, allRows, groupIds: groupList.map((g) => g.id) };
}

function buildDisplayItems({ groupList, groupIds, mode, collapsed = null, printing = false }) {
  const items = [];
  const canCollapseExternal = !printing && SegmentLaneModel.shouldDefaultCollapseExternal(mode, groupIds);
  for (const group of groupList) {
    const isCollapsed = SegmentLaneModel.isGroupCollapsed(group.id, { mode, groupIds, collapsed, printing });
    if (isCollapsed) {
      items.push({ kind: 'collapsed', group: group.id, label: group.label, count: group.count });
    } else {
      for (const r of group.rows) {
        items.push({
          kind: 'row',
          ...r,
          groupLabel: group.label,
          collapsibleGroup: canCollapseExternal && group.id === 'external',
        });
      }
    }
  }
  return items;
}

const TrialGanttModel = {
  PAGE_SIZE,
  trialSideKey,
  sideData,
  isZeroActualAnchor,
  resourceDirectory,
  resourceNames,
  sideBars,
  entryLaneGroup,
  prepareTasks,
  drawableResourceLanes,
  trialGroupLabel,
  scopeFilter,
  matchesQuery,
  matching,
  buildGroups,
  buildDisplayItems,
};
export {
  TrialGanttModel,
  PAGE_SIZE,
  trialSideKey,
  sideData,
  isZeroActualAnchor,
  resourceDirectory,
  resourceNames,
  sideBars,
  entryLaneGroup,
  prepareTasks,
  drawableResourceLanes,
  trialGroupLabel,
  scopeFilter,
  matchesQuery,
  matching,
  buildGroups,
  buildDisplayItems,
};
export default TrialGanttModel;
