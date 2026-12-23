import G, { wire, visibleRows } from './PlanGanttModel.js';
import { instant } from './PointGanttModel.js';
import PointContract from './PointContract.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import { isMachineTask } from './DashboardAnalysisAPI.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

// 值班台时间轴读整版当前正式计划（后端不带日期窗，time_scope 是计划跨度，末端零工时点 end_inclusive 也在读取结果里）：与正式计划的
// 完整计划视图同一口径，range 为 null，全部条上轴，时间轴取计划跨度、有零工时点时留白（PlanGanttModel.groupPrepared），末端零工时点
// 不被半开日期窗挡在轴外；scope 是计划跨度这一业务范围，只用来挑出与它相交的停机窗。泳道按展开后的甘特条分组，名称取各条自己冻结的设备名称。
// 时间轴没有搜索：甘特事实只取整道起止、实占段与占用包络（SegmentLaneModel.laneFact），不拼搜索词。
function prepare(data) {
  const tasks = data.tasks.filter(isMachineTask);
  // 设备泳道与停机窗按展开后的甘特条建：有实占段的工序逐段落到各段设备（SegmentLaneModel.pieces），其余落在安排行设备。
  const labels = new Map(),
    directory = new Map();
  for (const task of tasks)
    for (const { seg, segIndex } of SegmentLaneModel.pieces(task)) {
      const machine = segIndex === null ? { ref: task.machine_ref, label: task.machine_label } : seg.machine;
      if (!labels.has(machine.ref)) labels.set(machine.ref, machine.label);
    }
  const scope = { start: instant(data.time_scope.range_start), end: instant(data.time_scope.range_end) };
  const facts = {
    items: tasks.map((task) => SegmentLaneModel.laneFact(task, { task, point: PointContract.isPoint(task) })),
    labels,
    directory,
    occupancy: new Map(),
    start: scope.start,
    end: scope.end,
    range: null,
  };
  const windows = new Map(Array.from(labels.keys(), (ref) => [ref, []]));
  const stopRows = new Map(data.downtimes.map((row) => [row.downtime_ref, row]));
  data.overlaps.forEach((row) =>
    row.source.downtimes.forEach((stop) => {
      if (!stopRows.has(stop.downtime_ref))
        stopRows.set(stop.downtime_ref, { ...stop, machine_ref: row.source.machine_ref });
    }),
  );
  for (const row of stopRows.values()) {
    const list = windows.get(row.machine_ref);
    if (!list) continue;
    const startAt = instant(row.start),
      endAt = instant(row.end);
    if (endAt > scope.start && startAt < scope.end) list.push({ ...row, startAt, endAt });
  }
  return { facts, windows, deliveries: new Map(data.deliveries.map((row) => [row.batch_ref, row])) };
}

function groupPrepared(prepared) {
  return {
    ...G.selectPrepared(G.groupPrepared(prepared.facts, 'machine')),
    windows: prepared.windows,
    deliveries: prepared.deliveries,
  };
}

function layoutPrepared(prepared, width) {
  return { ...G.layoutPrepared(prepared, width), windows: prepared.windows, deliveries: prepared.deliveries };
}

// 实占段条写这一段的起止与设备，并附整道起止；整道条写安排行自己的。
function title(item, risk, deliverySource) {
  const task = item.task,
    seg = item.seg;
  return [
    task.batch_id + ' · ' + task.sequence + ' ' + task.process_label,
    seg
      ? SegmentLaneModel.segmentOrdinal(item.segIndex, task.occupied_segments.length, seg) +
        WorkbenchFormat.compactRange(seg.start, seg.end)
      : WorkbenchFormat.compactRange(task.start, task.end),
    seg ? '整道工序：' + WorkbenchFormat.compactRange(task.start, task.end) : null,
    '安排时长 ' + WorkbenchFormat.hours(task.span_hours),
    item.point ? '零工时工序，不占设备人员' : null,
    // 设备名称读这一段或这道安排自己冻结的名称（A3）；没记下名称写「名称未填写」。
    '设备：' + ((seg ? seg.machine.label : task.machine_label) || '名称未填写'),
    risk ? '批次交付：' + WorkbenchTerms.delivery_risk_label(risk, deliverySource) : null,
  ]
    .filter(Boolean)
    .join('\n');
}

const timeLabel = (value) => WorkbenchFormat.compactDateTime(value);

const DashboardTimelineModel = {
  prepare,
  groupPrepared,
  layoutPrepared,
  title,
  wire,
  visibleRows,
  timeLabel,
};

export { DashboardTimelineModel, prepare, groupPrepared, layoutPrepared, title, wire, visibleRows, timeLabel };
export default DashboardTimelineModel;
