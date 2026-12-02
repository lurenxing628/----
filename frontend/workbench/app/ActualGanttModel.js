import PlanGanttModel from './PlanGanttModel.js';
import GanttGraph from './GanttGraph.js';
// 报工状态只有 FieldContract 那一份词表，本页不再另起一套叫法。
import FieldContract, { quantityReasons, states } from './FieldContract.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import PointContract from './PointContract.js';
import PointGanttModel, { instant } from './PointGanttModel.js';
import Hours from './shared/hours.js';

const HOUR = 3600000;
const wire = value => new Date(value).toISOString().slice(0, 19);
// Same label rule as the field records: minute precision, seconds shown only when they are not :00.
const time = value => FieldContract.date(value);
// Readable file stamp for downloads: 2026-09-21_1646 instead of the raw wire time.
const number = value => WorkbenchFormat.number(value, { digits: 2 });
const hours = value => WorkbenchFormat.hours(value, { digits: 2 });
const pieceLabel = task => task.piece_id === null ? '共同工序' : '分件 ' + task.piece_id;
const taskLabel = task => task.batch_id + ' · ' + task.sequence + ' ' + task.process_label + ' · ' + pieceLabel(task);
const views = { machine: '设备', operator: '人员', batch: '批次' };
const lateLabels = { all: '全部工序', finishLate: '已晚完成', unclosed: '到期未确认完成' };
const names = data => new Map(data.resources.map(row => [row.ref, row.label || row.business_code]));
function finishDeviation(item) {
  const value = item.deviation;
  if (!value.complete) return null;
  const minutes = value.finish_deviation_minutes;
  if (minutes === null) return '缺少确认完工时间，请核对现场完工记录';
  return minutes === 0 ? '按计划完成' : (minutes < 0 ? '提前 ' : '延后 ') + WorkbenchFormat.number(Math.abs(minutes), { digits: 2, trim: true }) + ' 分钟';
}
function deadlines(item) {
  const value = item.deviation;
  return { finishLate: value.finish_late, unclosed: value.unclosed };
}
function fieldSearchText(item, labels) {
  const t = item.task, e = item.execution;
  const text = [t.batch_id, t.sequence, t.process_label, t.piece_id, labels.get(t.machine_ref), labels.get(t.operator_ref)];
  e.reports.forEach(r => text.push(r.report_no, labels.get(r.actual_machine_ref), labels.get(r.actual_operator_ref)));
  return text.map(value => value == null ? '' : value).join(' ').toLowerCase();
}
function filter(prepared, view) {
  const query = view.query.trim().toLowerCase();
  return prepared.facts.filter(fact => (!query || fact.search.includes(query)) &&
    (view.late === 'all' || fact.deadlines[view.late]) && (!view.onlySelected || fact.item.task.task_ref === view.selected));
}
function push(heap, item) {
  let at = heap.length; heap.push(item);
  while (at) { const parent = (at - 1) >> 1; if (heap[parent].end <= item.end) break; heap[at] = heap[parent]; at = parent; }
  heap[at] = item;
}
function pop(heap) {
  const first = heap[0], last = heap.pop(); if (!heap.length) return first;
  let at = 0;
  while (at * 2 + 1 < heap.length) {
    let child = at * 2 + 1; if (child + 1 < heap.length && heap[child + 1].end < heap[child].end) child++;
    if (heap[child].end >= last.end) break; heap[at] = heap[child]; at = child;
  }
  heap[at] = last; return first;
}
function tracks(segments) {
  const owners = new Map(), result = [];
  segments.sort((a, b) => a.start - b.start || a.key.localeCompare(b.key)).forEach(fact => {
    if (!Number.isFinite(fact.start) || !Number.isFinite(fact.end) || fact.start === fact.end) { result.push([fact]); return; }
    const key = JSON.stringify([fact.actual_machine_ref, fact.actual_operator_ref]);
    if (!owners.has(key)) owners.set(key, []);
    const heap = owners.get(key), index = heap.length && heap[0].end <= fact.start ? pop(heap).index : result.length;
    if (!result[index]) result[index] = [];
    result[index].push(fact); push(heap, { end: fact.end, index });
  });
  return result;
}
// 连线端点在准备时按条的 key 定一次：入边落在最早开工的一条报工（同时开工取报工顺序在前的），出边从最晚结束的一条报工引出
// （同时结束取顺序在后的），即整道工序确认完工的那一条；没有报工时两端都在原计划细基线上。端点所在分组折叠时对应连线省略。
function anchorKeys(baseline, reports) {
  let entry = null, exit = null;
  for (const { mark } of reports) {
    if (!mark) continue;
    if (!entry || mark.start < entry.start) entry = mark;
    if (!exit || mark.end >= exit.end) exit = mark;
  }
  return entry ? { entry: entry.key, exit: exit.key } : { entry: baseline.key, exit: baseline.key };
}
function prepare(data, asOf) {
  const labels = names(data), taskIndex = new Map(), facts = [], planRange = { start: Infinity, end: -Infinity };
  const include = value => { if (Number.isFinite(value)) { planRange.start = Math.min(planRange.start, value); planRange.end = Math.max(planRange.end, value); } };
  for (const item of data.items) {
    const task = item.task, e = item.execution, point = PointContract.isPoint(task);
    const baseline = { key: 'plan', kind: point ? 'plan-point' : 'plan', start: instant(task.start), end: instant(task.end), y: point ? 64 : 74, height: point ? 24 : 7 };
    const reports = e.reports.map(report => {
      const start = instant(report.actual_start), end = instant(report.actual_end || report.actual_start), point = !report.actual_end || start === end;
      return { key: report.report_ref, report, start, end, actual_machine_ref: report.actual_machine_ref, actual_operator_ref: report.actual_operator_ref,
        mark: report.actual_start ? { key: report.report_ref, kind: point ? 'point' : 'actual', report, start, end, y: point ? 20 : 14, height: point ? 24 : 38 } : null };
    });
    const gapRefs = new Set(e.data_gaps.map(gap => gap.report_ref).filter(Boolean));
    const gapReports = gapRefs.size ? e.reports.filter(row => gapRefs.has(row.report_ref)) : [];
    include(baseline.start); include(baseline.end);
    const fact = { item, baseline, reports, anchors: anchorKeys(baseline, reports), reportIndex: new Map(reports.map(report => [report.report.report_ref, report])), gapReports, search: fieldSearchText(item, labels), deadlines: deadlines(item) };
    facts.push(fact); taskIndex.set(task.task_ref, fact);
  }
  const hasPoints = facts.some(fact => fact.baseline.kind === 'plan-point' || fact.reports.some(report => report.mark && report.mark.kind === 'point'));
  const axis = PointGanttModel.bounds(instant(data.axis_span.start), instant(data.axis_span.end), hasPoints);
  const dataRange = Number.isFinite(planRange.start) ? planRange : null;
  return { labels, facts, taskIndex, dataRange, start: axis.start, end: axis.end, asOf: instant(asOf) };
}
function groupPrepared(prepared, mode) {
  const groups = new Map(), { labels } = prepared;
  function group(fact, owner) {
    const ref = mode === 'batch' ? fact.item.task.batch_id : owner[mode + '_ref'] || 'unbound';
    if (!groups.has(ref)) groups.set(ref, { id: ref, label: mode === 'batch' ? ref : labels.get(ref) || views[mode] + '未填写', members: new Map() });
    const members = groups.get(ref).members, key = fact.item.task.task_ref;
    if (!members.has(key)) members.set(key, { fact, item: fact.item, baseline: false, reports: [], remaining: false });
    return members.get(key);
  }
  for (const fact of prepared.facts) {
    const item = fact.item, e = item.execution;
    group(fact, item.task).baseline = true;
    fact.reports.forEach(report => group(fact, { machine_ref: report.report.actual_machine_ref, operator_ref: report.report.actual_operator_ref }).reports.push(report));
    if (e.execution_state !== 'complete' && e.remaining_quantity !== 0) group(fact, item.task).remaining = true;
  }
  for (const g of groups.values()) for (const member of g.members.values()) {
    const ts = tracks(member.reports); if (!ts.length) ts.push([]);
    member.reportCount = member.reports.length;
    member.hours = Hours.sumHours(member.reports.map(({ report }) => report.effective_processing_hours_exact));
    member.rows = ts.map((segments, i) => ({ key: g.id + ':' + member.item.task.task_ref + ':' + i, item: member.item,
      reports: segments.map(fact => fact.report), baseline: i === 0 && member.baseline, kind: 'actual', height: 88,
      track: i + 1, trackCount: ts.length, planEnd: member.fact.baseline.end,
      marks: (i === 0 && member.baseline ? [member.fact.baseline] : []).concat(segments.map(fact => fact.mark).filter(Boolean)) }));
    if (member.remaining) member.rows.push({ key: g.id + ':' + member.item.task.task_ref + ':remaining', item: member.item,
      reports: [], baseline: false, kind: 'remaining', height: 64, marks: [] });
  }
  return { ...prepared, mode, groups: Array.from(groups.values()) };
}
function selectPrepared(prepared, view) {
  const selected = filter(prepared, view), shown = new Set(selected.map(fact => fact.item.task.task_ref)), groups = [];
  for (const source of prepared.groups) {
    const members = new Map(Array.from(source.members).filter(([ref]) => shown.has(ref)));
    if (!members.size) continue;
    const shownMembers = Array.from(members.values());
    groups.push({ ...source, members, reportCount: shownMembers.reduce((count, member) => count + member.reportCount, 0),
      hours: Hours.combineHours(shownMembers.map(member => member.hours)) });
  }
  return { ...prepared, items: selected.map(fact => fact.item), shownRefs: shown, groups };
}
function layoutPrepared(prepared, collapsed) {
  const rows = [], locations = new Map(), reportLocations = new Map(); let top = 0;
  function append(row) { const placed = { ...row, top }; rows.push(placed); top += row.height; return placed; }
  for (const group of prepared.groups) {
    append({ key: 'group:' + group.id, group, kind: 'group', height: 56 });
    if (collapsed[group.id]) continue;
    for (const member of group.members.values()) for (const template of member.rows) {
      const row = append({ ...template, group });
      if (row.kind !== 'actual') continue;
      const ref = row.item.task.task_ref;
      if (!locations.has(ref) || row.baseline) locations.set(ref, row);
      row.reports.forEach(report => reportLocations.set(report.report_ref, row));
    }
  }
  return { mode: prepared.mode, labels: prepared.labels, taskIndex: prepared.taskIndex, dataRange: prepared.dataRange, items: prepared.items,
    shownRefs: prepared.shownRefs,
    groups: prepared.groups, rows, height: top, locations, reportLocations,
    start: prepared.start, end: prepared.end, asOf: prepared.asOf };
}
function visibleRows(rows, top, bottom) {
  let low = 0, high = rows.length;
  while (low < high) { const mid = (low + high) >> 1; if (rows[mid].top + rows[mid].height <= top) low = mid + 1; else high = mid; }
  const result = []; for (let at = low; at < rows.length && rows[at].top < bottom; at++) result.push(rows[at]); return result;
}
function visibleMarks(marks, modelStart, scale, left, viewport) {
  if (!marks.length || !(scale > 0) || !(viewport >= 0)) return marks;
  const minX = left - 12, maxX = left + viewport + 12, result = [];
  let startIndex = 0;
  if (marks[0].kind === 'plan' || marks[0].kind === 'plan-point') {
    startIndex = 1;
    if ((marks[0].end - modelStart) * scale >= minX && (marks[0].start - modelStart) * scale <= maxX) result.push(marks[0]);
  }
  let low = startIndex, high = marks.length;
  while (low < high) {
    const mid = (low + high) >> 1;
    if ((marks[mid].end - modelStart) * scale < minX) low = mid + 1;
    else high = mid;
  }
  for (let at = low; at < marks.length && (marks[at].start - modelStart) * scale <= maxX; at++) {
    if ((marks[at].end - modelStart) * scale >= minX) result.push(marks[at]);
  }
  return result;
}
// 与 GanttGraph.locations 同一份端点结构，彻底解耦两类连线：
// - related（工艺路线）：走实时报工整道首尾 in / out（fact.anchors，无报工落原计划条），保持 split: false, segments: null；
// - critical（所选正式版本关键链）：先按 (task_ref, report_ref) 建立 O(1) 画布标记索引，再按 graph 节点的冻结事实
//   （basis_kind / segments / entry_report_ref / exit_report_ref / start / end）定位 criticalIn / criticalOut /
//   criticalSplit / criticalSegments：自制正时长 execution_seed 按冻结 seg.report_ref 精确命中 actual 报工条；外协正时长与
//   零时长点事件 execution_seed 按冻结 entry_report_ref / exit_report_ref 命中对应 actual / point 报工标记；非 execution_seed
//   （planned 等）严格绑定与 node.start / node.end 一致的 plan / plan-point 基线条，绝不连向计划落库后新产生的报工条。
function graphLocations(model, graph) {
  const result = new Map(), reportBoxes = new Map(), planBoxes = new Map();
  for (const row of model.rows) {
    if (row.kind !== 'actual') continue;
    const ref = row.item.task.task_ref, anchors = model.taskIndex.get(ref).anchors;
    for (const mark of row.marks) {
      // 点标记的 24px 高是点击命中框；画布以 mark.y + 12 为中心画上下各 7px 的菱形，端点取实绘的菱形上下沿。
      const box = mark.kind === 'point' || mark.kind === 'plan-point'
        ? GanttGraph.anchorPoint(row, mark.start, mark.end, row.top + mark.y + 5, 14)
        : GanttGraph.anchorPoint(row, mark.start, mark.end, row.top + mark.y, mark.height);
      let point = result.get(ref);
      if (!point) {
        result.set(ref, point = {
          in: null, out: null, split: false, segments: null,
          criticalIn: null, criticalOut: null,
          criticalSplit: false, criticalSegments: null,
          boxes: [],
        });
      }
      point.boxes.push(box);
      if (mark.key === anchors.entry) point.in = box;
      if (mark.key === anchors.exit) point.out = box;
      if (mark.key === 'plan') {
        planBoxes.set(ref, { mark, box });
      } else {
        let byReport = reportBoxes.get(ref);
        if (!byReport) reportBoxes.set(ref, byReport = new Map());
        byReport.set(mark.key, { mark, box });
      }
    }
  }
  const graphNodes = graph.nodes;
  for (const [ref, point] of result) {
    const node = graphNodes.get(ref);
    if (!node) continue;
    if (node.basis_kind === 'execution_seed') {
      const byReport = reportBoxes.get(ref);
      if (!byReport) continue;
      if (node.segments && node.segments.length > 0) {
        const criticalSplit = node.segments.length > 1;
        if (criticalSplit) {
          point.criticalSplit = true;
          point.criticalSegments = new Map();
        }
        const lastIndex = node.segments.length - 1;
        for (let segIndex = 0; segIndex < node.segments.length; segIndex++) {
          const found = byReport.get(node.segments[segIndex].report_ref);
          if (found && found.mark.kind === 'actual') {
            if (criticalSplit) point.criticalSegments.set(segIndex, found.box);
            if (segIndex === 0) point.criticalIn = found.box;
            if (segIndex === lastIndex) point.criticalOut = found.box;
          }
        }
      } else {
        const expectedKind = node.start === node.end ? 'point' : 'actual';
        const entry = byReport.get(node.entry_report_ref);
        const exit = byReport.get(node.exit_report_ref);
        if (entry && entry.mark.kind === expectedKind) point.criticalIn = entry.box;
        if (exit && exit.mark.kind === expectedKind) point.criticalOut = exit.box;
      }
    } else {
      const planned = planBoxes.get(ref);
      if (planned && planned.mark.start === instant(node.start) && planned.mark.end === instant(node.end)) {
        point.criticalIn = planned.box;
        point.criticalOut = planned.box;
      }
    }
  }
  return result;
}
function tickStep(model, width) {
  return PlanGanttModel.tickStep(model.start, model.end, width);
}
function tickLabel(step) {
  const unit = [[24 * HOUR, '天'], [HOUR, '小时'], [60000, '分钟'], [1000, '秒']].find(([size]) => step % size === 0);
  return step / unit[0] + ' ' + unit[1];
}
function ticks(model, width, left, viewport) {
  return PlanGanttModel.ticks(model.start, model.end, width, left, viewport);
}
const baseDescriptions = new WeakMap(), markTitles = new WeakMap();
function describeBase(item, labels) {
  let byItem = baseDescriptions.get(labels);
  if (!byItem) baseDescriptions.set(labels, byItem = new WeakMap());
  let result = byItem.get(item);
  if (result) return result;
  const t = item.task, e = item.execution;
  result = [taskLabel(t), '计划应做：' + FieldContract.quantity(t.quantity, { digits: 2 }) + ' 件 · 批次：' + FieldContract.quantity(t.batch_quantity, { digits: 2 }) + ' 件',
    '原计划：' + time(t.start) + ' 至 ' + time(t.end),
    '计划资源：' + (labels.get(t.machine_ref) || '设备未填写') + ' / ' + (labels.get(t.operator_ref) || '人员未填写')];
  if (PointContract.isPoint(t)) result.push('零工时工序，无资源占用。');
  if (t.quantity_reason) result.push(quantityReasons[t.quantity_reason]);
  result.push(states[e.execution_state] + ' · 已知完成 ' + number(e.known_completed_quantity) + ' 件',
    '整道实际完工：' + (e.confirmed_finish ? time(e.confirmed_finish) : e.execution_state === 'complete' ? '已标记完工，确认完工时间缺失' : '尚未确认整道完工'),
    '剩余数量：' + (e.remaining_quantity === null ? '当前记录无法计算，见记录问题' : number(e.remaining_quantity)));
  if (e.completion_basis) result.push('完成依据：逐次报工记录');
  const deviation = finishDeviation(item);
  result.push('整道完工偏差：' + (deviation || '未完工，不计算完成偏差'));
  e.data_gaps.forEach(gap => result.push('记录问题：' + gap.message));
  byItem.set(item, result); return result;
}
function describe(item, labels, report) {
  const result = describeBase(item, labels);
  if (!report) return result;
  return result.concat(['本次报工：' + report.report_no, '实际：' + (report.actual_start ? time(report.actual_start) : '本次开工未填写') + ' 至 ' + (report.actual_end ? time(report.actual_end) : '本次结束未填写'),
    '本次数量：' + (report.completed_quantity === null ? '本条报工未填写完成数量' : number(report.completed_quantity) + ' 件') + ' · 有效工时：' + (report.effective_processing_hours === null ? '本条报工未填写有效工时' : hours(report.effective_processing_hours)),
    '实际资源：' + (labels.get(report.actual_machine_ref) || '设备未填写') + ' / ' + (labels.get(report.actual_operator_ref) || '人员未填写'), '备注：' + (report.remark || '未填写')]);
}
function markTitle(mark, item, labels) {
  let byItem = markTitles.get(labels);
  if (!byItem) markTitles.set(labels, byItem = new WeakMap());
  let byMark = byItem.get(item);
  if (!byMark) byItem.set(item, byMark = new WeakMap());
  let title = byMark.get(mark);
  if (title !== undefined) return title;
  const heading = mark.kind === 'plan-point' ? '原计划 · 零工时工序' : mark.kind === 'plan' ? '原计划' : mark.kind === 'point' ? (mark.report.actual_end ? '报工时刻' : '报工开工时刻 · 结束未填写') : '实际报工时段';
  title = [heading].concat(describe(item, labels, mark.report)).join('\n');
  byMark.set(mark, title); return title;
}
function metrics(data) {
  const value = data.execution_summary;
  return { complete: value.complete, reported: value.reported, pending: value.pending, average: value.average_finish_deviation_minutes };
}
const ActualGanttModel = { wire, time, number, hours, pieceLabel, taskLabel, states, views, lateLabels, names, finishDeviation, deadlines, fieldSearchText, filter, tracks, prepare, groupPrepared, selectPrepared, layoutPrepared, visibleRows, visibleMarks, graphLocations, tickStep, tickLabel, ticks, describe, markTitle, metrics };
export { ActualGanttModel, wire, time, number, hours, pieceLabel, taskLabel, states, views, lateLabels, names, finishDeviation, deadlines, fieldSearchText, filter, tracks, prepare, groupPrepared, selectPrepared, layoutPrepared, visibleRows, visibleMarks, graphLocations, tickStep, tickLabel, ticks, describe, markTitle, metrics };
export default ActualGanttModel;
