import { timeLabel, visibleRows } from './PlanGanttModel.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import PointContract from './PointContract.js';
import PointGanttModel, { instant } from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';

// The candidate DTO preserves integers above MAX_SAFE_INTEGER as exact decimal text.
// Comparison metrics keep up to three decimals; a one-decimal summary would make distinct candidates look identical.
const number = value => typeof value === 'string' ? WorkbenchFormat.integerText(value) : WorkbenchFormat.number(value, { digits: 3, trim: true });
// A real change below the three shown decimals must not read as "增加 0".
const tiny = value => typeof value === 'number' && Number(Math.abs(value).toFixed(3)) === 0;
const signedChange = value => value === 0 ? '不变' : (value > 0 ? '增加' : '减少') + (tiny(value) ? '不到 0.001' : ' ' + number(Math.abs(value)));
const kindLabels = { machine: '设备', operator: '人员', batch: '批次' };
const executionLabels = { target_quantity: '目标数量', known_completed_quantity: '已知完成数量', remaining_quantity: '剩余数量', execution_state: '执行状态', data_quality: '数据质量', target_basis: '数量计算方式',
  first_actual_start: '最早实际开工时间', confirmed_finish: '确认完工时间', unknown_record_count: '完成数量缺失记录数', records_complete: '报工记录资料', quantity_complete: '完成数量资料', completion_basis: '完成依据' };
// 生成时的执行记录按项取词：执行状态与现场记录同一套叫法；数据质量的 complete 是“完整”，不能和执行状态的“已完工”混成一个词。
const executionTexts = { execution_state: WorkbenchTerms.execution_states, data_quality: WorkbenchTerms.data_quality, target_basis: { piece: '件', batch: '批' },
  completion_basis: { complete_reports: '逐次报工记录' } };
// 候选的生成时执行记录读取时已按值域准入（facts/candidate_facts.py 的 _execution_at_generation，读不出记 null 并给缺项）；
// 试调草稿与方案里的执行记录是保存时的副本，读取时不再准入。所以登记过的项遇到词表外的码显示“其他取值”，没有值显示“未知”。
function executionValue(value, key = 'execution_state') {
  const table = executionTexts[key];
  if (table && value != null) return Object.prototype.hasOwnProperty.call(table, value) ? table[value] : '其他取值';
  if (['first_actual_start', 'confirmed_finish'].includes(key)) return timeLabel(value);
  if (typeof value === 'boolean') return ['records_complete', 'quantity_complete'].includes(key) ? value ? '完整' : '不完整' : value ? '是' : '否';
  return typeof value === 'string' ? value : number(value);
}
function executionField(task, key) {
  const value = task.execution_at_generation[key];
  if (value !== null && value !== undefined) return executionValue(value, key);
  const problem = task.data_gaps.find(row => row.field === 'execution_at_generation.' + key || row.field === 'execution_at_generation');
  return problem ? problem.message : '保存时未记录' + executionLabels[key] + '。';
}
function quantityLabel(task, key = 'quantity') {
  if (task[key] !== null) return number(task[key]);
  const fields = key === 'quantity'
    ? ['quantity', 'execution_at_generation.target_quantity', 'execution_at_generation.target_basis', 'execution_at_generation', 'piece_id']
    : ['batch_quantity', 'batch'];
  const problem = fields.map(field => task.data_gaps.find(item => item.field === field)).find(Boolean);
  return problem ? problem.message : key === 'quantity' ? '生成时工序目标量缺少依据。' : '生成时整批量缺少依据。';
}
const pieceLabel = t => t.piece_id === null ? t.data_gaps.some(g => g.field === 'piece_id') ? '分件未记录' : '共同工序' : '分件 ' + t.piece_id;
const operationSearchTerms = row => [row.operation_ref, row.batch_ref, row.batch_label, row.part_label, row.sequence, row.process_label, pieceLabel(row)];
const sideSearchTerms = side => side ? [side.row_ref, side.machine && side.machine.label, side.operator && side.operator.label, side.supplier && side.supplier.label,
  ...side.occupied_segments.flatMap(seg => [seg.machine.label, seg.operator.label])] : [];
const searchText = t => [...operationSearchTerms(t), ...sideSearchTerms(t), t.reason && t.reason.message].filter(v => v != null).join(' ').toLocaleLowerCase();
function matches(item, needle, operationRefs, focus) {
  return (!needle || item.search.includes(needle)) && (!operationRefs || operationRefs.has(item.task.operation_ref)) && resourceMatches(item.task, focus);
}
function matching(prepared, query, focus, unplanned) {
  const needle = query.trim().toLocaleLowerCase();
  return (unplanned ? prepared.unplanned : prepared.items).filter(item => matches(item, needle, null, focus)).map(item => item.task);
}
const resource = (t, mode) => mode === 'batch' ? { ref: t.batch_ref, label: t.batch_label } : t[mode];
function resourceMatches(task, focus) {
  if (!focus) return true;
  const occupied = focus.kind === 'machine' ? task.occupied_machine_refs : task.occupied_operator_refs;
  return occupied.includes(focus.ref);
}
// 记下的资源都带永久编号和归档名称（候选任务、原安排与实占段同一口径）。工序标签同理：批号、工序名、零件名取自归档的
// Batches.batch_id、BatchOperations.op_type_name 与 Parts.part_name，表约束与写入口保证非空（facts/candidate_facts.py 的 _operation_labels_from），各处直读；
// 批次交付行的零件名另取自 Batches.part_name，可以缺（facts/delivery_projection.py 的 part_label_missing）。
function resourceLabelValue(side, kind, value) {
  if (value) return value.label;
  if (['unscheduled', 'skipped'].includes(side.status)) return '尚未安排';
  if (kind === 'supplier' && side.source === 'internal') return '不适用（自制工序）';
  if (kind !== 'supplier' && side.source === 'external') return '不适用（外协工序）';
  if (kind !== 'supplier' && PointContract.isPoint(side)) return '不占用（零工时工序）';
  return '未指定';
}
function resourceLabel(side, kind) {
  return resourceLabelValue(side, kind, side[kind]);
}
function segmentResourceLabel(side, seg, kind) {
  return resourceLabelValue(side, kind, seg[kind]);
}
function laneLabel(row, reference) {
  const count = row.baseline || row.point ? row.laneCount : row.normalLaneCount;
  const suffix = count > 1 ? ' ' + (row.lane + 1) + '/' + count : '';
  if (row.baseline) return '原安排' + (row.baselinePoint ? ' · 零工时点' : '') + suffix;
  if (row.point) return (reference ? '正式归档 · ' : '') + '零工时点' + suffix;
  return count > 1 ? (reference ? '正式归档 · ' : '') + '重叠子行' + suffix : reference ? '正式归档' : '新安排';
}
// segIndex 为 null 是整道工序；给出段序号时写这一段的起止与资源，并附整道起止。
function title(t, segIndex = null) {
  const seg = segIndex === null ? null : t.occupied_segments[segIndex];
  const start = seg ? seg.start : t.start, end = seg ? seg.end : t.end;
  const machine = seg ? segmentResourceLabel(t, seg, 'machine') : resourceLabel(t, 'machine');
  const operator = seg ? segmentResourceLabel(t, seg, 'operator') : resourceLabel(t, 'operator');
  return [t.batch_label, number(t.sequence) + ' · ' + t.process_label, pieceLabel(t),
    '本工序目标量：' + quantityLabel(t) + ' · 生成时整批量：' + quantityLabel(t, 'batch_quantity'),
    (seg ? SegmentLaneModel.segmentOrdinal(segIndex, t.occupied_segments.length) : '') + timeLabel(start) + ' 至 ' + timeLabel(end),
    seg ? '整道工序：' + timeLabel(t.start) + ' 至 ' + timeLabel(t.end) : null,
    PointContract.isPoint(t) ? '零工时工序 · 不占设备人员' : null,
    t.locked ? '保存时锁定标记' : null,
    '设备：' + machine, '人员：' + operator,
    t.source === 'external' ? '供应商：' + resourceLabel(t, 'supplier') : null].filter(Boolean).join('\n');
}
function push(heap, item) {
  let i = heap.length; heap.push(item);
  while (i > 0) { const p = (i - 1) >> 1; if (heap[p].end <= item.end) break; heap[i] = heap[p]; i = p; }
  heap[i] = item;
}
function pop(heap) {
  const first = heap[0], last = heap.pop(); if (!heap.length) return first;
  let i = 0;
  while (i * 2 + 1 < heap.length) {
    let c = i * 2 + 1; if (c + 1 < heap.length && heap[c + 1].end < heap[c].end) c++;
    if (heap[c].end >= last.end) break; heap[i] = heap[c]; i = c;
  }
  heap[i] = last; return first;
}
function tracks(items) {
  const heap = [], lanes = [];
  let furthest = null;
  items.sort((a, b) => a.start - b.start || a.end - b.end || a.task.row_ref.localeCompare(b.task.row_ref));
  for (const item of items) {
    if (furthest && item.start < furthest.end) { furthest.overlap = true; item.overlap = true; }
    if (!furthest || item.end > furthest.end) furthest = item;
    const lane = heap.length && heap[0].end <= item.start ? pop(heap).lane : lanes.length;
    if (!lanes[lane]) lanes[lane] = [];
    lanes[lane].push(item); push(heap, { end: item.end, lane });
  }
  return lanes;
}
function prepare(data) {
  const P = PointContract, G = PointGanttModel;
  const items = data.tasks.map(task => ({
    task, start: instant(task.start), end: instant(task.end), segments: SegmentLaneModel.parse(task.occupied_segments), search: searchText(task), point: P.isPoint(task)
  }));
  const bounds = G.bounds(data.task_span ? instant(data.task_span.start) : null, data.task_span ? instant(data.task_span.end) : null, items.some(item => item.point));
  const rangeStart = data.time_scope.range_start === null ? null : instant(data.time_scope.range_start);
  const rangeEnd = data.time_scope.range_end === null ? null : instant(data.time_scope.range_end);
  return { items, unplanned: data.unplanned_operations.map(task => ({ task, search: searchText(task) })),
    taskIndex: new Map(items.map(item => [item.task.row_ref, item])), start: bounds.start, end: bounds.end, rangeStart, rangeEnd };
}
function groupPrepared(prepared, mode) {
  const raw = new Map(), groups = new Map(), G = PointGanttModel;
  function pushItem(id, label, item) {
    if (!raw.has(id)) raw.set(id, { id, label, items: [] });
    raw.get(id).items.push(item);
  }
  // Overlap belongs to this resource grouping, while parsed time/search facts belong to the data.
  // 实占段条落到这一段资源的泳道（SegmentLaneModel.bars），整道条落到安排行自己的资源。
  for (const fact of prepared.items) for (const item of SegmentLaneModel.bars(fact, mode)) {
    if (item.seg) { pushItem(item.seg[mode].ref, segmentResourceLabel(item.task, item.seg, mode), item); continue; }
    const task = item.task, r = resource(task, mode), id = r ? r.ref : 'missing:' + task.row_ref;
    pushItem(id, mode === 'batch' ? r.label : resourceLabel(task, mode), item);
  }
  for (const [id, group] of raw) {
    groups.set(id, {
      id: group.id,
      label: group.label,
      normal: tracks(group.items.filter(item => !item.point)),
      points: G.prepareTracks(group.items.filter(item => item.point)),
    });
  }
  return { ...prepared, mode, groups };
}
function selectPrepared(prepared, query, operationRefs, focus) {
  const needle = query.trim().toLocaleLowerCase(), groups = new Map(), tasks = [], taskOrder = new Map();
  for (const fact of prepared.items) if (matches(fact, needle, operationRefs, focus)) {
    taskOrder.set(fact.task.row_ref, tasks.length); tasks.push(fact.task);
  }
  for (const [id, group] of prepared.groups) {
    let count = 0;
    const normal = group.normal.map(lane => {
      const kept = [];
      for (const item of lane) {
        if (!taskOrder.has(item.task.row_ref)) continue;
        if (focus && item.seg && item.seg[focus.kind].ref !== focus.ref) continue;
        const shownItem = focus && !item.seg && item.segments
          ? { ...item, focusedSegments: item.segments.entries.filter(entry => entry.seg[focus.kind].ref === focus.ref).map(entry => entry.segIndex) }
          : item;
        kept.push(shownItem);
        count++;
      }
      return kept;
    });
    const shownPoints = new Set();
    for (const item of group.points) {
      if (taskOrder.has(item.task.row_ref)) { shownPoints.add(item); count++; }
    }
    if (!count) continue;
    groups.set(id, { id: group.id, label: group.label, normal, points: group.points, shownPoints });
  }
  return { ...prepared, groups, tasks, taskOrder };
}
// 唯一调用方（RunBaselineModel.layoutPrepared）把点状工序单独成行：点状行自带 lane 与 laneCount。
function groupRows(group, start, end, width) {
  const points = group.points.length ? PointGanttModel.layoutTracks(group.points, start, end, width).map(lane => lane.filter(item => group.shownPoints.has(item))) : [];
  const laneCount = group.normal.length + points.length, rows = [];
  group.normal.forEach((items, lane) => { if (items.length) rows.push({ id: group.id, key: group.id + ':' + lane, label: group.label,
    items, taskCount: SegmentLaneModel.taskCount(items, item => item.task), height: 56, lane, laneCount, normalLaneCount: group.normal.length, point: false }); });
  points.forEach((items, lane) => { if (items.length) rows.push({ id: group.id,
    key: group.id + ':point:' + lane, label: group.label,
    items, taskCount: SegmentLaneModel.taskCount(items, item => item.task), height: 56, lane, laneCount: points.length, normalLaneCount: group.normal.length, point: true }); });
  return rows;
}
// 一次选中解析成 pick = { baseline, owner, segIndex }：候选条按安排行，原安排叠层按工序（每道工序至多一条原安排行，可展开为多段实占）。
function picks(pick, item, baseline) {
  return !!pick && pick.baseline === baseline && (baseline ? item.comparison.operation_ref : item.task.row_ref) === pick.owner
    && SegmentLaneModel.segmentPicked(pick.segIndex, item.segIndex);
}
const RunCandidateModel = { timeLabel, number, signedChange, visibleRows, matching, prepare, groupPrepared, selectPrepared, groupRows, picks, title, laneLabel, pieceLabel, operationSearchTerms, sideSearchTerms, quantityLabel, resourceLabel, segmentResourceLabel, resourceMatches, kindLabels, executionLabels, executionValue, executionField };
export { RunCandidateModel, timeLabel, number, signedChange, visibleRows, matching, prepare, groupPrepared, selectPrepared, groupRows, picks, title, laneLabel, pieceLabel, operationSearchTerms, sideSearchTerms, quantityLabel, resourceLabel, segmentResourceLabel, resourceMatches, kindLabels, executionLabels, executionValue, executionField };
export default RunCandidateModel;
