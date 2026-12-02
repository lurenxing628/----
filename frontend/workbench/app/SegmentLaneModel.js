import { instant } from './PointGanttModel.js';

// 多段实占泳道的共同模型：正式计划、候选、原安排与值班台时间轴的甘特都经这里展开实占段。
// 一道工序有实占段（occupied_segments 非空：后端按开始、结束、报工次序排好的全部正时长段）时，设备、人员维度逐段一条，
// 各落到该段资源的泳道；批次维度和没有实占段的工序整道一条。段序号是 occupied_segments 的原始下标（0 基，与公开字段
// segment_index 一致），在任何单资源筛选之前确定。

// 甘特条身份（前端自有，不来自后端）：整道条是安排行编号，实占段条另加“#seg:段序号”，原安排叠层再加“baseline:”前缀。
function barKey(rowRef, segIndex, baseline = false) { return (baseline ? 'baseline:' : '') + rowRef + (segIndex === null ? '' : '#seg:' + segIndex); }
// 实占段序号对用户从 1 数起，并写出这道工序共有几段。
const segmentOrdinal = (segIndex, count) => '第 ' + (segIndex + 1) + ' / ' + count + ' 段实占：';
// 一道安排的占用片段（明细、工序链与资源列表用）：有实占段时逐段一片，seg 是这一段；否则整道一片，seg 是安排本身、segIndex 为 null。
function pieces(side) {
  return side.occupied_segments.length ? side.occupied_segments.map((seg, segIndex) => ({ seg, segIndex })) : [{ seg: side, segIndex: null }];
}
// 解析实占段起止，并标出末段：最晚完工的一段（同时完工取下标大的），即整道工序确认完工的那一段；首段恒为下标 0。
// 没有实占段时为 null。
function parse(segments) {
  if (!segments.length) return null;
  const entries = segments.map((seg, segIndex) => ({ seg, segIndex, start: instant(seg.start), end: instant(seg.end) }));
  let exit = 0;
  for (const entry of entries) if (entry.end >= entries[exit].end) exit = entry.segIndex;
  return { entries, exit };
}
// fact 在 mode 维度上的甘特条；fact.segments 是 parse 的结果，fact.start / end 是整道起止。每条带 seg（这一段，整道条为 null）、
// segIndex（整道条为 null），以及连线端点：entry 是首段（入边落点），exit 是末段（出边起点），整道条两端都在自己。
function bars(fact, mode) {
  const segments = fact.segments;
  if (!segments || mode === 'batch') return [{ ...fact, seg: null, segIndex: null, entry: true, exit: true }];
  return segments.entries.map(entry => ({ ...fact, start: entry.start, end: entry.end, seg: entry.seg, segIndex: entry.segIndex,
    entry: entry.segIndex === 0, exit: entry.segIndex === segments.exit }));
}
// 段序号是否落在选中上：选中整道工序（null）点亮这道工序的全部条；选中某段只点亮这一段，代表整道工序的条（批次视图）也算这一段的位置。
const segmentPicked = (picked, segIndex) => picked === null || segIndex === null || picked === segIndex;
// 一条甘特条或一段实占段的起止（毫秒）是否与读取范围 scope 相交：读取范围是半开区间 [start, end)，按正时长区间相交判断
// （实占段都是正时长段）。
const inScope = (value, scope) => value.start < scope.end && value.end > scope.start;
// 把一条已排好位置的甘特条记进定位表 locations（barKey → { row, top, item }）。整道身份落在首选条上：读取范围 scope 内的优先，
// 再取开始早的（scope 为 null 表示没有读取范围）；实占段身份落在那一段的条上；整道一条（批次视图）时，这道工序各段的身份都落在这一条上。
function place(locations, rowRef, baseline, location, scope) {
  const item = location.item, scoped = value => scope !== null && inScope(value, scope);
  const record = key => {
    const existing = locations.get(key);
    if (!existing || !scoped(existing.item) && scoped(item) || scoped(existing.item) === scoped(item) && item.start < existing.item.start) locations.set(key, location);
  };
  record(barKey(rowRef, null, baseline));
  if (item.segIndex !== null) record(barKey(rowRef, item.segIndex, baseline));
  else if (item.segments) for (const entry of item.segments.entries) record(barKey(rowRef, entry.segIndex, baseline));
}
// 一道安排落在 kind 资源 ref 上的那一段实占段的序号（负荷行跳转与恢复资源焦点共用），与 place 同一取法：读取范围 scope 内的优先，
// 再取开始早的（实占段按开始先后排好）。segments 是这道安排已解析的实占段（parse 的结果，甘特事实的 segments）；
// 没有实占段、或没有段落在这台资源上时为 null。
function resourceSegment(segments, kind, ref, scope) {
  if (!segments) return null;
  const own = segments.entries.filter(entry => entry.seg[kind].ref === ref);
  const chosen = own.find(entry => inScope(entry, scope)) || own[0];
  return chosen ? chosen.segIndex : null;
}
// 一组甘特条代表几道安排：一道安排的多段条只算一道。owner 取一条所属的安排（同一道安排的各段条给出同一个对象）。
function taskCount(items, owner) { return new Set(items.map(owner)).size; }
const SegmentLaneModel = { barKey, segmentOrdinal, pieces, parse, bars, segmentPicked, place, resourceSegment, taskCount };
export { SegmentLaneModel, barKey, segmentOrdinal, pieces, parse, bars, segmentPicked, place, resourceSegment, taskCount };
export default SegmentLaneModel;
