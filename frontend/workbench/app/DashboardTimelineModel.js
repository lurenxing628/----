import G, { wire, visibleRows } from './PlanGanttModel.js';
import { instant } from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import { isMachineTask } from './DashboardAnalysisAPI.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

function prepare(data) {
  const tasks = data.tasks.filter(isMachineTask);
  // 设备泳道与停机窗按展开后的甘特条建：有实占段的工序逐段落到各段设备（SegmentLaneModel.pieces），其余落在安排行设备。
  const resourceMap = new Map();
  for (const task of tasks) for (const { seg, segIndex } of SegmentLaneModel.pieces(task)) {
    const machine = segIndex === null ? { ref: task.machine_ref, label: task.machine_label } : seg.machine;
    if (!resourceMap.has(machine.ref)) resourceMap.set(machine.ref, machine);
  }
  const facts = G.prepareTasks({
    tasks, plan_span: { start: data.time_scope.range_start, end: data.time_scope.range_end }, time_scope: data.time_scope,
    resources: Array.from(resourceMap.values())
  });
  const windows = new Map(Array.from(resourceMap.keys(), ref => [ref, []]));
  const stopRows = new Map(data.downtimes.map(row => [row.downtime_ref, row]));
  data.overlaps.forEach(row => row.source.downtimes.forEach(stop => {
    if (!stopRows.has(stop.downtime_ref)) stopRows.set(stop.downtime_ref, { ...stop, machine_ref: row.source.machine_ref });
  }));
  for (const row of stopRows.values()) {
    const list = windows.get(row.machine_ref);
    if (!list) continue;
    const startAt = instant(row.start), endAt = instant(row.end);
    if (endAt > facts.start && startAt < facts.end) list.push({ ...row, startAt, endAt });
  }
  return { facts, windows, deliveries: new Map(data.deliveries.map(row => [row.batch_ref, row])) };
}

function groupPrepared(prepared) {
  return { ...G.selectPrepared(G.groupPrepared(prepared.facts, 'machine')), windows: prepared.windows, deliveries: prepared.deliveries };
}

function layoutPrepared(prepared, width) {
  return { ...G.layoutPrepared(prepared, width), windows: prepared.windows, deliveries: prepared.deliveries };
}

// 实占段条写这一段的起止与设备，并附整道起止；整道条写安排行自己的。
function title(item, labels, risk, deliverySource) {
  const task = item.task, seg = item.seg;
  return [
    task.batch_id + ' · ' + task.sequence + ' ' + task.process_label,
    seg ? SegmentLaneModel.segmentOrdinal(item.segIndex, task.occupied_segments.length) + WorkbenchFormat.compactRange(seg.start, seg.end) : WorkbenchFormat.compactRange(task.start, task.end),
    seg ? '整道工序：' + WorkbenchFormat.compactRange(task.start, task.end) : null, '安排时长 ' + WorkbenchFormat.hours(task.span_hours),
    item.point ? '零工时工序，不占设备人员' : null,
    '设备：' + (labels.get(seg ? seg.machine.ref : task.machine_ref) || '名称未填写'),
    risk ? '批次交付：' + WorkbenchTerms.delivery_risk_label(risk, deliverySource) : null
  ].filter(Boolean).join('\n');
}

const timeLabel = value => WorkbenchFormat.compactDateTime(value);

const DashboardTimelineModel = {
  prepare, groupPrepared, layoutPrepared, title, wire,
  visibleRows, timeLabel
};

export {
  DashboardTimelineModel, prepare, groupPrepared, layoutPrepared, title, wire,
  visibleRows, timeLabel
};
export default DashboardTimelineModel;
