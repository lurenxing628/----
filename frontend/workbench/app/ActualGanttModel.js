import PlanGanttModel from './PlanGanttModel.js';
import GanttGraph from './GanttGraph.js';
import SegmentLaneModel from './SegmentLaneModel.js';
// 报工状态只有 FieldContract 那一份词表，本页不再另起一套叫法。
import FieldContract, { quantityReasons, states } from './FieldContract.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import PointContract from './PointContract.js';
import PointGanttModel, { instant } from './PointGanttModel.js';
import Hours from './shared/hours.js';
import ArrangementExecutor from './ArrangementExecutor.js';

const HOUR = 3600000;
const wire = (value) => new Date(value).toISOString().slice(0, 19);
// Same label rule as the field records: minute precision, seconds shown only when they are not :00.
const time = (value) => FieldContract.date(value);
// Readable file stamp for downloads: 2026-09-21_1646 instead of the raw wire time.
const number = (value) => WorkbenchFormat.number(value, { digits: 2 });
const hours = (value) => WorkbenchFormat.hours(value, { digits: 2 });
const pieceLabel = (task) => (task.piece_id === null ? '共同工序' : '分件 ' + task.piece_id);
const taskLabel = (task) => task.batch_id + ' · ' + task.sequence + ' ' + task.process_label + ' · ' + pieceLabel(task);
const views = { machine: '设备', operator: '人员', batch: '批次' };
const lateLabels = { all: '全部工序', finishLate: '已晚完成', unclosed: '到期未确认完成' };
const feedbackLabels = { all: '全部工序', reported: '有报工', unreported: '待报工' };
// 这条工序的报工计不计有效工时：外协工序不填有效工时，与后端 processing_hours_apply 同一口径（来源取这一版排程行冻结的工作）。
const isExternal = (item) => ArrangementExecutor.isExternal(item.task.source);
const processingHoursApply = (item) => !isExternal(item);
function laneId(mode, batchId, resourceRef, external, zero = false) {
  return SegmentLaneModel.laneGroup(mode, { batchId, resourceRef, external, zero });
}
function taskLaneId(fact, mode, owner = fact.item.task) {
  const ref =
    mode === 'batch' ? null : owner === fact.item.task ? owner[mode + '_ref'] : owner['actual_' + mode + '_ref'];
  return laneId(mode, fact.item.task.batch_id, ref, isExternal(fact.item), fact.baseline.kind === 'plan-point');
}
function finishDeviation(item) {
  const value = item.deviation;
  if (!value.complete) return null;
  const minutes = value.finish_deviation_minutes;
  if (minutes === null) return '缺少确认完工时间，请核对现场完工记录';
  return minutes === 0
    ? '按计划完成'
    : (minutes < 0 ? '提前 ' : '延后 ') +
        WorkbenchFormat.number(Math.abs(minutes), { digits: 2, trim: true }) +
        ' 分钟';
}
function deadlines(item) {
  const value = item.deviation;
  return { finishLate: value.finish_late, unclosed: value.unclosed };
}
function fieldSearchText(item, labels) {
  const t = item.task,
    e = item.execution;
  const text = [
    t.batch_id,
    t.sequence,
    t.process_label,
    t.piece_id,
    ...ArrangementExecutor.searchWords(t.source, {
      supplier: t.supplier_label,
      machine: labels.get(t.machine_ref),
      operator: labels.get(t.operator_ref),
    }),
  ];
  e.reports.forEach((r) => text.push(r.report_no, labels.get(r.actual_machine_ref), labels.get(r.actual_operator_ref)));
  return text
    .map((value) => (value == null ? '' : value))
    .join(' ')
    .toLowerCase();
}
function matchesFeedback(fact, feedback) {
  return (
    feedback === 'all' ||
    (feedback === 'reported'
      ? fact.item.execution.execution_state !== 'unreported'
      : fact.item.execution.execution_state === 'unreported')
  );
}
function filter(prepared, view) {
  const query = view.query.trim().toLowerCase();
  return prepared.facts.filter(
    (fact) =>
      (!query || fact.search.includes(query)) &&
      (view.late === 'all' || fact.deadlines[view.late]) &&
      matchesFeedback(fact, view.feedback) &&
      (!view.onlySelected || fact.item.task.task_ref === view.selected),
  );
}
function relaxFilters(fact, view) {
  const relax = {};
  const query = view.query.trim().toLowerCase();
  if (query && !fact.search.includes(query)) relax.query = '';
  if (view.late !== 'all' && !fact.deadlines[view.late]) relax.late = 'all';
  if (!matchesFeedback(fact, view.feedback)) relax.feedback = 'all';
  return relax;
}
function tracks(segments) {
  return SegmentLaneModel.packLanes(segments, {
    tieBreak: (a, b) => a.key.localeCompare(b.key),
    partitionKey: (fact) => JSON.stringify([fact.actual_machine_ref, fact.actual_operator_ref]),
  });
}
// 连线端点在准备时按条的 key 定一次：入边落在最早开工的一条报工（同时开工取报工顺序在前的），出边从最晚结束的一条报工引出
// （同时结束取顺序在后的），即整道工序确认完工的那一条；没有报工时两端都在原计划细基线上。端点所在分组折叠时对应连线省略。
function anchorKeys(baseline, reports) {
  let entry = null,
    exit = null;
  for (const { mark } of reports) {
    if (!mark) continue;
    if (!entry || mark.start < entry.start) entry = mark;
    if (!exit || mark.end >= exit.end) exit = mark;
  }
  return entry ? { entry: entry.key, exit: exit.key } : { entry: baseline.key, exit: baseline.key };
}
function prepare(data, asOf) {
  const labels = new Map(),
    searchLabels = new Map(),
    taskIndex = new Map(),
    facts = [],
    planRange = { start: Infinity, end: -Infinity };
  for (const row of data.resources) {
    labels.set(row.ref, WorkbenchFormat.resourceLabel(row.business_code, row.label));
    searchLabels.set(row.ref, PlanGanttModel.resourceSearchText(row.business_code, row.label));
  }
  const include = (value) => {
    if (Number.isFinite(value)) {
      planRange.start = Math.min(planRange.start, value);
      planRange.end = Math.max(planRange.end, value);
    }
  };
  let finishLateCount = 0,
    unclosedCount = 0;
  for (const item of data.items) {
    const task = item.task,
      e = item.execution,
      point = PointContract.isPoint(task);
    const baseline = {
      key: 'plan',
      kind: point ? 'plan-point' : 'plan',
      start: instant(task.start),
      end: instant(task.end),
      y: point ? 64 : 74,
      height: point ? 24 : 7,
    };
    let factLatest = null;
    const reports = e.reports.map((report) => {
      const start = instant(report.actual_start),
        end = instant(report.actual_end || report.actual_start),
        isPoint = !report.actual_end || start === end;
      const mark = report.actual_start
        ? {
            key: report.report_ref,
            kind: isPoint ? 'point' : 'actual',
            report,
            start,
            end,
            y: isPoint ? 20 : 14,
            height: isPoint ? 24 : 38,
          }
        : null;
      if (mark && Number.isFinite(start) && Number.isFinite(end)) {
        if (!factLatest || end > factLatest.end || (end === factLatest.end && start > factLatest.start)) {
          factLatest = { start, end, taskRef: task.task_ref, reportRef: report.report_ref, report };
        }
      }
      return {
        key: report.report_ref,
        report,
        start,
        end,
        actual_machine_ref: report.actual_machine_ref,
        actual_operator_ref: report.actual_operator_ref,
        mark,
      };
    });
    const gapRefs = new Set(e.data_gaps.map((gap) => gap.report_ref).filter(Boolean));
    const gapReports = gapRefs.size ? e.reports.filter((row) => gapRefs.has(row.report_ref)) : [];
    include(baseline.start);
    include(baseline.end);
    const itemDeadlines = deadlines(item);
    if (itemDeadlines.finishLate) finishLateCount++;
    if (itemDeadlines.unclosed) unclosedCount++;
    const fact = {
      item,
      baseline,
      reports,
      latestReport: factLatest,
      anchors: anchorKeys(baseline, reports),
      reportIndex: new Map(reports.map((report) => [report.report.report_ref, report])),
      gapReports,
      search: fieldSearchText(item, searchLabels),
      deadlines: itemDeadlines,
    };
    facts.push(fact);
    taskIndex.set(task.task_ref, fact);
  }
  const hasPoints = facts.some(
    (fact) =>
      fact.baseline.kind === 'plan-point' || fact.reports.some((report) => report.mark && report.mark.kind === 'point'),
  );
  const axis = PointGanttModel.bounds(instant(data.axis_span.start), instant(data.axis_span.end), hasPoints);
  const dataRange = Number.isFinite(planRange.start) ? planRange : null;
  const counts = { all: data.items.length, finishLate: finishLateCount, unclosed: unclosedCount };
  return { labels, facts, taskIndex, dataRange, counts, start: axis.start, end: axis.end, asOf: instant(asOf) };
}
function groupPrepared(prepared, mode) {
  const groups = new Map(),
    { labels } = prepared;
  function group(fact, owner) {
    const ref = taskLaneId(fact, mode, owner);
    if (!groups.has(ref)) {
      const label =
        mode === 'batch'
          ? ref
          : ref === 'external'
            ? ArrangementExecutor.terms.supplier
            : ref === 'zero'
              ? '零工时工序（不占' + views[mode] + '）'
              : labels.get(ref) || views[mode] + '未填写';
      groups.set(ref, { id: ref, label, members: new Map() });
    }
    const members = groups.get(ref).members,
      key = fact.item.task.task_ref;
    if (!members.has(key)) members.set(key, { fact, item: fact.item, baseline: false, reports: [] });
    return members.get(key);
  }
  for (const fact of prepared.facts) {
    const item = fact.item;
    group(fact, item.task).baseline = true;
    fact.reports.forEach((report) => group(fact, report).reports.push(report));
  }
  for (const g of groups.values())
    for (const member of g.members.values()) {
      const ts = tracks(member.reports);
      if (!ts.length) ts.push([]);
      member.reportCount = member.reports.length;
      member.hours = Hours.sumHours(
        processingHoursApply(member.item)
          ? member.reports.map(({ report }) => report.effective_processing_hours_exact)
          : [],
      );
      member.rows = ts.map((segments, i) => ({
        key: g.id + ':' + member.item.task.task_ref + ':' + i,
        item: member.item,
        reports: segments.map((fact) => fact.report),
        baseline: i === 0 && member.baseline,
        kind: 'actual',
        height: 88,
        track: i + 1,
        trackCount: ts.length,
        planEnd: member.fact.baseline.end,
        marks: (i === 0 && member.baseline ? [member.fact.baseline] : []).concat(
          segments.map((fact) => fact.mark).filter(Boolean),
        ),
      }));
      const e = member.item.execution;
      if (member.baseline && e.remaining_quantity > 0) {
        member.rows.push({
          key: g.id + ':' + member.item.task.task_ref + ':remaining',
          item: member.item,
          reports: [],
          baseline: false,
          kind: 'remaining',
          height: 64,
          marks: [],
        });
      }
    }
  return {
    ...prepared,
    mode,
    groups: SegmentLaneModel.orderLaneGroups(Array.from(groups.values()), mode, (g) => g.id),
  };
}
function selectPrepared(prepared, view) {
  const selected = filter(prepared, view),
    shown = new Set(selected.map((fact) => fact.item.task.task_ref)),
    groups = [];
  let latestReport = null;
  for (const fact of selected) {
    const lr = fact.latestReport;
    if (
      lr &&
      (!latestReport || lr.end > latestReport.end || (lr.end === latestReport.end && lr.start > latestReport.start))
    ) {
      const groupId = taskLaneId(fact, prepared.mode, lr.report);
      latestReport = { start: lr.start, end: lr.end, taskRef: lr.taskRef, reportRef: lr.reportRef, groupId };
    }
  }
  for (const source of prepared.groups) {
    const members = new Map(Array.from(source.members).filter(([ref]) => shown.has(ref)));
    if (!members.size) continue;
    const shownMembers = Array.from(members.values());
    groups.push({
      ...source,
      members,
      reportCount: shownMembers.reduce((count, member) => count + member.reportCount, 0),
      hours: Hours.combineHours(shownMembers.map((member) => member.hours)),
    });
  }
  return { ...prepared, items: selected.map((fact) => fact.item), shownRefs: shown, latestReport, groups };
}
// 泳道名说不出每道工序由谁执行时，工序行（含剩余安排行）带上泳道没说的那部分（row.executor）：批次视图的泳道是批次，打印稿写计划执行主体
// （外协写这一版冻结的外协供应商，自制写计划设备 / 人员），屏幕上照旧靠悬浮说明；设备、人员视图归入「外协供应商」泳道的工序只差具体是哪家，
// 屏幕与打印都写这一版冻结的供应商名。打印时标签多一行，行高随之加一行说明（18px）；屏幕上写进行标题的悬浮说明，行高不变。
function laneExecutor(prepared, group, task, printing) {
  if (prepared.mode === 'batch') return printing ? plannedResource(task, prepared.labels) : undefined;
  return group.id === 'external' ? ArrangementExecutor.supplierName(task.supplier_label) : undefined;
}
function layoutPrepared(prepared, collapsed, { printing = false } = {}) {
  const rows = [],
    groups = [],
    locations = new Map(),
    laneLocations = new Map(),
    reportLocations = new Map();
  let top = 0;
  const groupIds = prepared.groups.map((group) => group.id);
  function append(row) {
    const placed = { ...row, top };
    rows.push(placed);
    top += row.height;
    return placed;
  }
  for (const group of prepared.groups) {
    const isCollapsed = SegmentLaneModel.isGroupCollapsed(group.id, {
      mode: prepared.mode,
      groupIds,
      collapsed,
      printing,
    });
    const laidOutGroup = { ...group, collapsed: isCollapsed };
    groups.push(laidOutGroup);
    append({ key: 'group:' + group.id, group: laidOutGroup, kind: 'group', height: 56 });
    if (isCollapsed) continue;
    for (const member of group.members.values())
      for (const template of member.rows) {
        const executor = laneExecutor(prepared, group, template.item.task, printing);
        const row = append({
          ...template,
          group: laidOutGroup,
          ...(executor === undefined ? {} : { executor, ...(printing ? { height: template.height + 18 } : {}) }),
        });
        if (row.kind !== 'actual') continue;
        const ref = row.item.task.task_ref;
        if (!locations.has(ref) || row.baseline) locations.set(ref, row);
        let byLane = laneLocations.get(ref);
        if (!byLane) laneLocations.set(ref, (byLane = new Map()));
        if (!byLane.has(group.id) || row.baseline) byLane.set(group.id, row);
        row.reports.forEach((report) => reportLocations.set(report.report_ref, row));
      }
  }
  return {
    mode: prepared.mode,
    labels: prepared.labels,
    taskIndex: prepared.taskIndex,
    dataRange: prepared.dataRange,
    latestReport: prepared.latestReport,
    counts: prepared.counts,
    items: prepared.items,
    shownRefs: prepared.shownRefs,
    groups,
    rows,
    height: top,
    locations,
    laneLocations,
    reportLocations,
    start: prepared.start,
    end: prepared.end,
    asOf: prepared.asOf,
  };
}
function visibleRows(rows, top, bottom) {
  let low = 0,
    high = rows.length;
  while (low < high) {
    const mid = (low + high) >> 1;
    if (rows[mid].top + rows[mid].height <= top) low = mid + 1;
    else high = mid;
  }
  const result = [];
  for (let at = low; at < rows.length && rows[at].top < bottom; at++) result.push(rows[at]);
  return result;
}
function visibleMarks(marks, modelStart, scale, left, viewport) {
  if (!marks.length || !(scale > 0) || !(viewport >= 0)) return marks;
  const minX = left - 12,
    maxX = left + viewport + 12,
    result = [];
  let startIndex = 0;
  if (marks[0].kind === 'plan' || marks[0].kind === 'plan-point') {
    startIndex = 1;
    if ((marks[0].end - modelStart) * scale >= minX && (marks[0].start - modelStart) * scale <= maxX)
      result.push(marks[0]);
  }
  let low = startIndex,
    high = marks.length;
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
// 关键链段在当前视图模式下的目标泳道编号，与 groupPrepared 同一口径。
function partLane(part, mode, batchId, external) {
  return laneId(mode, batchId, part[mode + '_ref'], external);
}
// 正式版关键链节点的有序可定位段（graphLocations、关键链详情条与滚动定位共用唯一事实源）：
// - 0..N-1 为冻结历史实绩报工段（node.segments，带各自 report_ref 与实占泳道）；
// - 若本版存在正时长预约尾段（node.reservation），则为下标 N（N 可为 0，report_ref 为 null，起止与泳道严格取本版预约）。
function criticalParts(node) {
  if (!node) return [];
  const parts = (node.segments || []).map((seg, segIndex) => ({
    kind: 'report',
    segIndex,
    report_ref: seg.report_ref,
    start: seg.start,
    end: seg.end,
    startMs: instant(seg.start),
    endMs: instant(seg.end),
    machine_ref: seg.machine_ref,
    operator_ref: seg.operator_ref,
  }));
  if (node.reservation) {
    parts.push({
      kind: 'planned',
      segIndex: parts.length,
      report_ref: null,
      start: node.reservation.start,
      end: node.reservation.end,
      startMs: instant(node.reservation.start),
      endMs: instant(node.reservation.end),
      machine_ref: node.reservation.machine_ref,
      operator_ref: node.reservation.operator_ref,
    });
  }
  return parts;
}
// 与 GanttGraph.locations 同一份端点结构，彻底解耦两类连线：
// - related（工艺路线）：走实时报工整道首尾 in / out（fact.anchors，无报工落原计划条），保持 split: false, segments: null；
// - critical（所选正式版本关键链）：统一经 criticalParts(node) 定位 0..N-1 历史报工段与本版正时长预约段
//   （本版预约段严格锚定本版预约泳道；目标泳道折叠、范围外或报工撤销无真实行时省略，绝不借原计划行或邻行画假边）；
//   无正时长预约的已完工执行种子（外协/点事件）与零时长计划点事件沿用既有实绩/点锚契约。
function graphLocations(model, graph) {
  const graphNodes = graph.nodes,
    hasGraph = graphNodes.size > 0;
  const result = new Map(),
    reportBoxes = new Map(),
    planBoxes = new Map(),
    rowBoxes = new Map();
  for (const row of model.rows) {
    if (row.kind !== 'actual') continue;
    const ref = row.item.task.task_ref,
      anchors = model.taskIndex.get(ref).anchors;
    for (const mark of row.marks) {
      // 点标记的 24px 高是点击命中框；画布以 mark.y + 12 为中心画上下各 7px 的菱形，端点取实绘的菱形上下沿。
      const box =
        mark.kind === 'point' || mark.kind === 'plan-point'
          ? GanttGraph.anchorPoint(row, mark.start, mark.end, row.top + mark.y + 5, 14)
          : GanttGraph.anchorPoint(row, mark.start, mark.end, row.top + mark.y, mark.height);
      let point = result.get(ref);
      if (!point) {
        result.set(
          ref,
          (point = {
            in: null,
            out: null,
            split: false,
            segments: null,
            criticalIn: null,
            criticalOut: null,
            criticalSplit: false,
            criticalSegments: null,
            boxes: [],
          }),
        );
      }
      point.boxes.push(box);
      if (mark.key === anchors.entry) point.in = box;
      if (mark.key === anchors.exit) point.out = box;
      if (!hasGraph) continue;
      let byRow = rowBoxes.get(ref);
      if (!byRow) rowBoxes.set(ref, (byRow = new Map()));
      let list = byRow.get(row);
      if (!list) byRow.set(row, (list = []));
      list.push(box);
      if (mark.key === 'plan') {
        planBoxes.set(ref, { mark, box, row });
      } else {
        let byReport = reportBoxes.get(ref);
        if (!byReport) reportBoxes.set(ref, (byReport = new Map()));
        byReport.set(mark.key, { mark, box, row });
      }
    }
  }
  if (!hasGraph) return result;
  for (const [ref, point] of result) {
    const node = graphNodes.get(ref);
    if (!node) continue;
    const planned = planBoxes.get(ref);
    const parts = criticalParts(node);
    if (parts.length > 0) {
      const byReport = reportBoxes.get(ref);
      const byLane = model.laneLocations.get(ref);
      const external = isExternal(model.taskIndex.get(ref).item);
      const criticalSplit = parts.length > 1;
      if (criticalSplit) {
        point.criticalSplit = true;
        point.criticalSegments = new Map();
      }
      const lastIndex = parts.length - 1;
      for (const part of parts) {
        let box = null;
        if (part.kind === 'report') {
          const found = byReport && byReport.get(part.report_ref);
          if (found) {
            if (found.mark.kind === 'actual' && found.mark.start === part.startMs && found.mark.end === part.endMs) {
              box = found.box;
            } else {
              box = GanttGraph.anchorPoint(found.row, part.startMs, part.endMs, found.row.top + 14, 38);
              box.backingBoxes = [found.box];
            }
          }
        } else {
          const targetRow = byLane && byLane.get(partLane(part, model.mode, node.batch_id, external));
          if (targetRow) {
            if (
              planned &&
              planned.row === targetRow &&
              planned.mark.start === part.startMs &&
              planned.mark.end === part.endMs
            ) {
              box = planned.box;
            } else {
              const backing =
                planned && planned.row === targetRow ? [planned.box] : rowBoxes.get(ref)?.get(targetRow) || [];
              if (backing.length) {
                box = GanttGraph.anchorPoint(targetRow, part.startMs, part.endMs, targetRow.top + 74, 7);
                box.backingBoxes = backing;
              }
            }
          }
        }
        if (box) {
          if (criticalSplit) point.criticalSegments.set(part.segIndex, box);
          if (part.segIndex === 0) point.criticalIn = box;
          if (part.segIndex === lastIndex) point.criticalOut = box;
        }
      }
    } else if (node.basis_kind === 'execution_seed') {
      const byReport = reportBoxes.get(ref);
      if (!byReport) continue;
      const expectedKind = node.start === node.end ? 'point' : 'actual';
      const entry = byReport.get(node.entry_report_ref);
      const exit = byReport.get(node.exit_report_ref);
      if (entry && entry.mark.kind === expectedKind) point.criticalIn = entry.box;
      if (exit && exit.mark.kind === expectedKind) point.criticalOut = exit.box;
    } else if (
      node.basis_kind === 'planned' &&
      node.start === node.end &&
      planned &&
      planned.mark.kind === 'plan-point'
    ) {
      point.criticalIn = planned.box;
      point.criticalOut = planned.box;
    }
  }
  return result;
}
function tickStep(model, width) {
  return PlanGanttModel.tickStep(model.start, model.end, width);
}
function tickLabel(step) {
  const unit = [
    [24 * HOUR, '天'],
    [HOUR, '小时'],
    [60000, '分钟'],
    [1000, '秒'],
  ].find(([size]) => step % size === 0);
  return step / unit[0] + ' ' + unit[1];
}
function ticks(model, width, left, viewport) {
  return PlanGanttModel.ticks(model.start, model.end, width, left, viewport);
}
// 计划执行主体一句话：外协写这一版冻结的外协供应商，自制写计划设备 / 人员。悬浮说明与批次模式打印的工序行标签共用。
const plannedResource = (t, labels) =>
  ArrangementExecutor.summary(
    t.source,
    t.supplier_label,
    '计划资源：' + (labels.get(t.machine_ref) || '设备未填写') + ' / ' + (labels.get(t.operator_ref) || '人员未填写'),
  );
const baseDescriptions = new WeakMap(),
  markTitles = new WeakMap();
function describeBase(item, labels) {
  let byItem = baseDescriptions.get(labels);
  if (!byItem) baseDescriptions.set(labels, (byItem = new WeakMap()));
  let result = byItem.get(item);
  if (result) return result;
  const t = item.task,
    e = item.execution;
  result = [
    taskLabel(t),
    '计划应做：' +
      FieldContract.quantity(t.quantity, { digits: 2 }) +
      ' 件 · 批次：' +
      FieldContract.quantity(t.batch_quantity, { digits: 2 }) +
      ' 件',
    '原计划：' + time(t.start) + ' 至 ' + time(t.end),
    plannedResource(t, labels),
  ];
  if (PointContract.isPoint(t)) result.push('零工时工序，无资源占用。');
  if (t.quantity_reason) result.push(quantityReasons[t.quantity_reason]);
  result.push(
    states[e.execution_state] + ' · 已知完成 ' + number(e.known_completed_quantity) + ' 件',
    '整道实际完工：' +
      (e.confirmed_finish
        ? time(e.confirmed_finish)
        : e.execution_state === 'complete'
          ? '已标记完工，确认完工时间缺失'
          : '尚未确认整道完工'),
    '剩余数量：' + (e.remaining_quantity === null ? '当前记录无法计算，见记录问题' : number(e.remaining_quantity)),
  );
  if (e.completion_basis) result.push('完成依据：逐次报工记录');
  const deviation = finishDeviation(item);
  result.push('整道完工偏差：' + (deviation || '未完工，不计算完成偏差'));
  e.data_gaps.forEach((gap) => result.push('记录问题：' + gap.message));
  byItem.set(item, result);
  return result;
}
function describe(item, labels, report) {
  const result = describeBase(item, labels);
  if (!report) return result;
  const source = item.task.source;
  return result.concat([
    '本次报工：' + report.report_no,
    '实际：' +
      (report.actual_start ? time(report.actual_start) : '本次开工未填写') +
      ' 至 ' +
      (report.actual_end ? time(report.actual_end) : '本次结束未填写'),
    '本次数量：' +
      (report.completed_quantity === null ? '本条报工未填写完成数量' : number(report.completed_quantity) + ' 件') +
      ' · 有效工时：' +
      (!processingHoursApply(item)
        ? '外协工序不填有效工时'
        : report.effective_processing_hours === null
          ? '本条报工未填写有效工时'
          : hours(report.effective_processing_hours)),
    '实际资源：' +
      ArrangementExecutor.slot(source, labels.get(report.actual_machine_ref) || '设备未填写') +
      ' / ' +
      ArrangementExecutor.slot(source, labels.get(report.actual_operator_ref) || '人员未填写'),
    '备注：' + (report.remark || '未填写'),
  ]);
}
function markTitle(mark, item, labels, critical = false) {
  let byItem = markTitles.get(labels);
  if (!byItem) markTitles.set(labels, (byItem = new WeakMap()));
  let byMark = byItem.get(item);
  if (!byMark) byItem.set(item, (byMark = new WeakMap()));
  let title = byMark.get(mark);
  if (title === undefined) {
    const heading =
      mark.kind === 'plan-point'
        ? '原计划 · 零工时工序'
        : mark.kind === 'plan'
          ? '原计划'
          : mark.kind === 'point'
            ? mark.report.actual_end
              ? '报工时刻'
              : '报工开工时刻 · 结束未填写'
            : '实际报工时段';
    title = [heading].concat(describe(item, labels, mark.report)).join('\n');
    byMark.set(mark, title);
  }
  return critical ? '关键工序 · ' + title : title;
}
function metrics(data) {
  const value = data.execution_summary;
  return {
    complete: value.complete,
    reported: value.reported,
    pending: value.pending,
    average: value.average_finish_deviation_minutes,
  };
}
const ActualGanttModel = {
  wire,
  time,
  number,
  hours,
  pieceLabel,
  taskLabel,
  states,
  views,
  lateLabels,
  feedbackLabels,
  isExternal,
  processingHoursApply,
  laneId,
  taskLaneId,
  finishDeviation,
  deadlines,
  fieldSearchText,
  filter,
  relaxFilters,
  tracks,
  prepare,
  groupPrepared,
  selectPrepared,
  layoutPrepared,
  visibleRows,
  visibleMarks,
  partLane,
  criticalParts,
  graphLocations,
  tickStep,
  tickLabel,
  ticks,
  describe,
  markTitle,
  metrics,
};
export {
  ActualGanttModel,
  wire,
  time,
  number,
  hours,
  pieceLabel,
  taskLabel,
  states,
  views,
  lateLabels,
  feedbackLabels,
  isExternal,
  processingHoursApply,
  laneId,
  taskLaneId,
  finishDeviation,
  deadlines,
  fieldSearchText,
  filter,
  relaxFilters,
  tracks,
  prepare,
  groupPrepared,
  selectPrepared,
  layoutPrepared,
  visibleRows,
  visibleMarks,
  partLane,
  criticalParts,
  graphLocations,
  tickStep,
  tickLabel,
  ticks,
  describe,
  markTitle,
  metrics,
};
export default ActualGanttModel;
