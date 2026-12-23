import { instant } from './PointGanttModel.js';

// 多段占用泳道的共同模型：正式计划、候选、原安排与值班台时间轴的甘特都经这里展开有序分段。
// 一道工序有分段（occupied_segments 非空：后端按开始、结束、次序排好的历史实绩段 role='actual' 与续占/计划段 role='planned'）时，
// 设备、人员维度逐段一条，各落到该段资源的泳道；批次维度和没有分段的工序整道一条。段序号是 occupied_segments 的原始下标（0 基，
// 与公开字段 segment_index 一致），在任何单资源筛选之前确定。

// 甘特条身份（前端自有，不来自后端）：整道条是安排行编号，分段条另加“#seg:段序号”，原安排叠层再加“baseline:”前缀。
function barKey(rowRef, segIndex, baseline = false) {
  return (baseline ? 'baseline:' : '') + rowRef + (segIndex === null ? '' : '#seg:' + segIndex);
}
// 分段角色：'planned' 为续占尾段/计划预约段，其余（'actual' 或历史无 role 字段）为历史实绩段。
const isPlanned = (seg) => seg.role === 'planned';
const isActual = (seg) => seg.role !== 'planned';
const roleLabel = (seg) => (isPlanned(seg) ? '计划段' : seg.role === 'actual' ? '实绩段' : '实占段');
// 分段序号对用户从 1 数起，并写出这道工序共有几段；带 role 时区分实绩与计划，历史无 role 字段沿用“实占”。
const segmentOrdinal = (segIndex, count, seg) =>
  '第 ' +
  (segIndex + 1) +
  ' / ' +
  count +
  ' 段' +
  (isPlanned(seg) ? '计划' : seg.role === 'actual' ? '实绩' : '实占') +
  '：';
function actualSegments(side) {
  return side.occupied_segments.filter(isActual);
}
function plannedSegments(side) {
  return side.occupied_segments.filter(isPlanned);
}
// 一道安排的占用片段（明细、工序链与资源列表用）：有实占段时逐段一片，seg 是这一段；否则整道一片，seg 是安排本身、segIndex 为 null。
function pieces(side) {
  return side.occupied_segments.length
    ? side.occupied_segments.map((seg, segIndex) => ({ seg, segIndex }))
    : [{ seg: side, segIndex: null }];
}
// 解析实占段起止，并标出末段：最晚完工的一段（同时完工取下标大的），即整道工序确认完工的那一段；首段恒为下标 0。
// 没有实占段时为 null。
function parse(segments) {
  if (!segments.length) return null;
  const entries = segments.map((seg, segIndex) => ({
    seg,
    segIndex,
    start: instant(seg.start),
    end: instant(seg.end),
  }));
  let exit = 0;
  for (const entry of entries) if (entry.end >= entries[exit].end) exit = entry.segIndex;
  return { entries, exit };
}
// 一道安排（正式任务、候选任务、原安排行或对照的候选一侧 side）的甘特事实：fields 是各视图自己的字段（安排行、搜索文本、零工时标记等），
// 这里一次补上整道起止 start / end、实占段 segments（parse 的结果）与完整占用包络 span = { start, end }：整道起止并上全部实占段，
// 冻结的历史实绩段可以早于安排起点。批次视图的整道条、原安排对照的时间轴都读这个包络，不再各自重算。
function laneFact(side, fields) {
  const start = instant(side.start),
    end = instant(side.end),
    segments = parse(side.occupied_segments);
  let low = start,
    high = end;
  if (segments)
    for (const entry of segments.entries) {
      low = Math.min(low, entry.start);
      high = Math.max(high, entry.end);
    }
  return Object.assign(fields, { start, end, segments, span: { start: low, end: high } });
}
// 一条甘特条或一段实占段的起止（毫秒）是否落在显式日期窗 range = [start, end) 里（完整计划视图 range 为 null，都算在内）：
// 正时长的与之相交，零时长点落在其中（含左端、不含右端）。
const inWindow = (value, range) =>
  range === null || (value.start < range.end && (value.end > range.start || value.start === range.start));
// 资源焦点 focus = { kind, ref }（候选页按资源收窄；不聚焦时为空）下，一段实占段是否在这台资源上。
const onFocus = (seg, focus) => !focus || (!!seg[focus.kind] && seg[focus.kind].ref === focus.ref);
// 一段实占段（parse 的条目）是否显示在当前甘特上：落在显式日期窗内、且在聚焦资源上。甘特条（bars）与候选的资源焦点筛选
// （RunCandidateModel.occupies）共用这一个取法，泳道上画出的段与任务表按焦点列出的工序是同一组事实。
const entryShown = (entry, range, focus) => inWindow(entry, range) && onFocus(entry.seg, focus);
// fact（laneFact 的结果）在 mode 维度上落到时间轴的甘特条。设备、人员视图有实占段时逐段一条，只出显示在甘特上的段（entryShown）；
// 批次视图和没有分段的工序整道一条，跨度取完整占用包络 fact.span，包络与日期窗不相交时不上轴。每条带 seg（这一段，整道条为 null）、
// segIndex（整道条为 null）、segIndexes（批次视图有实占段的整道条代表的段序号：落在窗内、且在聚焦资源上的那些；分段条与没有展开段的
// 整道条为 null），以及连线端点 entry / exit：分段条是首段（入边落点）与末段（出边起点）；批次视图的整道条只在首段 / 末段本身显示在
// 甘特上时才是入边落点 / 出边起点；没有展开段的整道条两端都在自己。range 是显式日期窗 [start, end)（完整计划视图为 null）：先判定入窗
// 再构造条，跨界的条起止裁到窗内，作为绘制、定位与打印的区间；真实起止仍在 task 与 seg 上，供详情与悬浮提示展示。
// focus 是候选页的资源焦点（正式计划与值班台为 null）。
function bars(fact, mode, range, focus) {
  const segments = fact.segments;
  const low = (start) => (range === null ? start : Math.max(start, range.start)),
    high = (end) => (range === null ? end : Math.min(end, range.end));
  if (segments && mode !== 'batch') {
    return segments.entries
      .filter((entry) => entryShown(entry, range, focus))
      .map((entry) => ({
        ...fact,
        start: low(entry.start),
        end: high(entry.end),
        seg: entry.seg,
        segIndex: entry.segIndex,
        segIndexes: null,
        entry: entry.segIndex === 0,
        exit: entry.segIndex === segments.exit,
      }));
  }
  if (!inWindow(fact.span, range)) return [];
  const segIndexes = segments
    ? segments.entries.filter((entry) => entryShown(entry, range, focus)).map((entry) => entry.segIndex)
    : null;
  return [
    {
      ...fact,
      start: low(fact.span.start),
      end: high(fact.span.end),
      seg: null,
      segIndex: null,
      segIndexes,
      entry: segIndexes === null || segIndexes.includes(0),
      exit: segIndexes === null || segIndexes.includes(segments.exit),
    },
  ];
}
// 段序号是否落在选中上：选中整道工序（null）点亮这道工序的全部；选中某段只点亮这一段，整道一片（segIndex 为 null）也算这一段的位置。
const segmentPicked = (picked, segIndex) => picked === null || segIndex === null || picked === segIndex;
// 选中（picked 段序号，null 为整道工序）是否落在这条甘特条上：分段条与没有展开段的整道条同 segmentPicked；批次视图有实占段的整道条
// 只代表它的 segIndexes（落在窗内、且在聚焦资源上的段），窗外的段不投影到这一条上。高亮、定位与“日期窗内有没有这一条”都按它判断。
const barPicked = (picked, item) =>
  item.segIndexes === null ? segmentPicked(picked, item.segIndex) : picked === null || item.segIndexes.includes(picked);
// 一条甘特条代表的条身份：整道身份，加上实占段身份（分段条是它那一段；批次视图有实占段的整道条是它代表的 segIndexes，窗外的段不算）。
// 定位表（place）与折叠组登记（recordCollapsedBar）共用这一份取法，选中在展开与折叠时按同一身份找到。
function representedKeys(rowRef, baseline, item) {
  const keys = [barKey(rowRef, null, baseline)];
  if (item.segIndex !== null) keys.push(barKey(rowRef, item.segIndex, baseline));
  else if (item.segIndexes) for (const segIndex of item.segIndexes) keys.push(barKey(rowRef, segIndex, baseline));
  return keys;
}
// 把一条已排好位置的甘特条记进定位表 locations（barKey → { row, top, item }）。条已按日期窗入轴裁剪（bars），所以整道身份落在开始早的
// 一条上；实占段身份落在那一段的条上。
function place(locations, rowRef, baseline, location) {
  const item = location.item;
  for (const key of representedKeys(rowRef, baseline, item)) {
    const existing = locations.get(key);
    if (!existing || item.start < existing.item.start) locations.set(key, location);
  }
}
// 把折叠组 groupId 里一条通过筛选的甘特条记进 collapsedBarGroups（barKey → 组号）：折叠组不出条，选中的条不在定位表里时
// 按这张表找到要展开的组。只有外协组会折叠（isGroupCollapsed），一条身份只落在这一个组里。
function recordCollapsedBar(collapsedBarGroups, rowRef, baseline, item, groupId) {
  for (const key of representedKeys(rowRef, baseline, item)) collapsedBarGroups.set(key, groupId);
}
// 一道安排落在 kind 资源 ref 上的那一段实占段的序号（负荷行跳转与恢复资源焦点共用）：读取范围 scope 内的优先（日期窗内的段才有甘特条），
// 再取开始早的（实占段按开始先后排好）。segments 是这道安排已解析的实占段（parse 的结果，甘特事实的 segments）；
// 没有实占段、或没有段落在这台资源上时为 null。
function resourceSegment(segments, kind, ref, scope) {
  if (!segments) return null;
  const own = segments.entries.filter((entry) => entry.seg[kind] && entry.seg[kind].ref === ref);
  const chosen = own.find((entry) => inWindow(entry, scope)) || own[0];
  return chosen ? chosen.segIndex : null;
}
// 一组甘特条代表几道安排：一道安排的多段条只算一道。owner 取一条所属的安排（同一道安排的各段条给出同一个对象）。
function taskCount(items, owner) {
  return new Set(items.map(owner)).size;
}

// 四张甘特共享的泳道分组与稳定排序底座：
// 非 batch 视角下严格按「本厂真实资源（保持原相对顺序） → external（外协） → zero（零工时） → unbound（未指定）」分区；
// batch 视角保持工艺顺序不重排也不折叠外协。
const SPECIAL_LANE_RANK = { external: 1, zero: 2, unbound: 3 };
const isRealResourceGroup = (id) => !Object.prototype.hasOwnProperty.call(SPECIAL_LANE_RANK, id);

function laneGroup(mode, { batchId = null, resourceRef = null, external = false, zero = false } = {}) {
  if (mode === 'batch') return batchId;
  if (resourceRef) return resourceRef;
  if (external) return 'external';
  if (zero) return 'zero';
  return 'unbound';
}

function orderLaneGroups(groups, mode, idOf = (group) => group.id) {
  if (mode === 'batch') return groups;
  const isMap = groups instanceof Map;
  const entries = isMap ? Array.from(groups.entries()) : groups;
  const real = [],
    external = [],
    zero = [],
    unbound = [];
  for (const entry of entries) {
    const id = isMap ? entry[0] : idOf(entry);
    if (id === 'external') external.push(entry);
    else if (id === 'zero') zero.push(entry);
    else if (id === 'unbound') unbound.push(entry);
    else real.push(entry);
  }
  const ordered = real.concat(external, zero, unbound);
  return isMap ? new Map(ordered) : ordered;
}

// 屏幕折叠投影 vs 完整打印投影：
// 设备/人员视角下同时存在本厂真实资源与外协汇总组时，external 组默认折叠；打印模式永不折叠；
// collapsed 为 null 时按无折叠处理（供不带 UI 折叠状态的模型计算复用）。
function shouldDefaultCollapseExternal(mode, groupIds) {
  if (mode === 'batch') return false;
  let hasReal = false,
    hasExternal = false;
  for (const id of groupIds) {
    if (id === 'external') hasExternal = true;
    else if (isRealResourceGroup(id)) hasReal = true;
    if (hasReal && hasExternal) return true;
  }
  return false;
}

function isGroupCollapsed(id, { mode, groupIds, collapsed = null, printing = false } = {}) {
  if (printing || collapsed === null) return false;
  if (Object.prototype.hasOwnProperty.call(collapsed, id)) return Boolean(collapsed[id]);
  return id === 'external' && shouldDefaultCollapseExternal(mode, groupIds);
}

// 共享区间分道（最小堆）：正式计划、候选、原安排与现场实际甘特共用一套区间排轨。
function heapPush(heap, item) {
  let index = heap.length;
  heap.push(item);
  while (index > 0) {
    const parent = (index - 1) >> 1;
    if (heap[parent].end <= item.end) break;
    heap[index] = heap[parent];
    index = parent;
  }
  heap[index] = item;
}
function heapPop(heap) {
  const first = heap[0],
    last = heap.pop();
  if (!heap.length) return first;
  let index = 0;
  while (index * 2 + 1 < heap.length) {
    let child = index * 2 + 1;
    if (child + 1 < heap.length && heap[child + 1].end < heap[child].end) child++;
    if (heap[child].end >= last.end) break;
    heap[index] = heap[child];
    index = child;
  }
  heap[index] = last;
  return first;
}
function packLanes(items, { tieBreak, partitionKey = null }) {
  const sorted = items.sort((a, b) => a.start - b.start || a.end - b.end || tieBreak(a, b));
  const result = [];
  if (partitionKey) {
    const heaps = new Map();
    for (const item of sorted) {
      if (!Number.isFinite(item.start) || !Number.isFinite(item.end) || item.start === item.end) {
        result.push([item]);
        continue;
      }
      const key = partitionKey(item);
      let heap = heaps.get(key);
      if (!heap) heaps.set(key, (heap = []));
      const lane = heap.length && heap[0].end <= item.start ? heapPop(heap).lane : result.length;
      if (!result[lane]) result[lane] = [];
      result[lane].push(item);
      heapPush(heap, { end: item.end, lane });
    }
    return result;
  }
  const heap = [];
  for (const item of sorted) {
    const lane = heap.length && heap[0].end <= item.start ? heapPop(heap).lane : result.length;
    if (!result[lane]) result[lane] = [];
    result[lane].push(item);
    heapPush(heap, { end: item.end, lane });
  }
  return result;
}

// 共享极短正时长条最小可视绘宽与二维 (X, Y) 命中热区（工艺连线仍锚定真实起止时间点）。
const MIN_BAR_PAINT_PX = 4;
const MIN_BAR_HIT_PX = 12;
function normalizeQuery(query) {
  return query.trim().toLocaleLowerCase();
}
function matchesSearchTerms(search, needle) {
  return !needle || search.includes(needle);
}
function containsPoint2D(box, x, y) {
  return x >= box.left && x < box.left + box.width && y >= box.top && y < box.top + box.height;
}
function barHitBox(
  rawX,
  rawWidth,
  trackWidth = null,
  { minPaint = MIN_BAR_PAINT_PX, minHit = MIN_BAR_HIT_PX, top = 0, height = 0 } = {},
) {
  const paintWidth = Math.max(minPaint, rawWidth);
  const hitWidth = Math.max(minHit, paintWidth);
  const center = rawX + rawWidth / 2;
  const hitLeft =
    trackWidth !== null
      ? Math.max(0, Math.min(Math.max(0, trackWidth - hitWidth), center - hitWidth / 2))
      : center - hitWidth / 2;
  const paintLeft = trackWidth !== null ? Math.max(0, Math.min(Math.max(0, trackWidth - paintWidth), rawX)) : rawX;
  return {
    rawX,
    rawWidth,
    paintLeft,
    paintWidth,
    hitLeft,
    hitWidth,
    faceLeft: paintLeft - hitLeft,
    left: hitLeft,
    width: hitWidth,
    top,
    height,
  };
}

const SegmentLaneModel = {
  barKey,
  isPlanned,
  isActual,
  roleLabel,
  segmentOrdinal,
  actualSegments,
  plannedSegments,
  pieces,
  parse,
  laneFact,
  inWindow,
  entryShown,
  bars,
  segmentPicked,
  barPicked,
  place,
  recordCollapsedBar,
  resourceSegment,
  taskCount,
  isRealResourceGroup,
  laneGroup,
  orderLaneGroups,
  shouldDefaultCollapseExternal,
  isGroupCollapsed,
  packLanes,
  MIN_BAR_PAINT_PX,
  MIN_BAR_HIT_PX,
  normalizeQuery,
  matchesSearchTerms,
  containsPoint2D,
  barHitBox,
};
export {
  SegmentLaneModel,
  barKey,
  isPlanned,
  isActual,
  roleLabel,
  segmentOrdinal,
  actualSegments,
  plannedSegments,
  pieces,
  parse,
  laneFact,
  inWindow,
  entryShown,
  bars,
  segmentPicked,
  barPicked,
  place,
  recordCollapsedBar,
  resourceSegment,
  taskCount,
  isRealResourceGroup,
  laneGroup,
  orderLaneGroups,
  shouldDefaultCollapseExternal,
  isGroupCollapsed,
  packLanes,
  MIN_BAR_PAINT_PX,
  MIN_BAR_HIT_PX,
  normalizeQuery,
  matchesSearchTerms,
  containsPoint2D,
  barHitBox,
};
export default SegmentLaneModel;
