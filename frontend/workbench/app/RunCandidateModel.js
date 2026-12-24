import { timeLabel, visibleRows } from './PlanGanttModel.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import PointContract from './PointContract.js';
import PointGanttModel, { instant } from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import ArrangementExecutor from './ArrangementExecutor.js';

// The candidate DTO preserves integers above MAX_SAFE_INTEGER as exact decimal text.
// Comparison metrics keep up to three decimals; a one-decimal summary would make distinct candidates look identical.
const number = (value) =>
  typeof value === 'string'
    ? WorkbenchFormat.integerText(value)
    : WorkbenchFormat.number(value, { digits: 3, trim: true });
// A real change below the three shown decimals must not read as "增加 0".
const signedChange = (value) =>
  WorkbenchFormat.directionalDelta(value, { digits: 3, trim: true, positive: '增加', negative: '减少', zero: '不变' });
const kindLabels = { machine: '设备', operator: '人员', batch: '批次' };
const executionLabels = {
  target_quantity: '目标数量',
  known_completed_quantity: '已知完成数量',
  remaining_quantity: '剩余数量',
  execution_state: '执行状态',
  data_quality: '数据质量',
  target_basis: '数量计算方式',
  first_actual_start: '最早实际开工时间',
  confirmed_finish: '确认完工时间',
  unknown_record_count: '完成数量缺失记录数',
  records_complete: '报工记录资料',
  quantity_complete: '完成数量资料',
  completion_basis: '完成依据',
};
// 生成时的执行记录按项取词：执行状态与现场记录同一套叫法；数据质量的 complete 是“完整”，不能和执行状态的“已完工”混成一个词。
const executionTexts = {
  execution_state: WorkbenchTerms.execution_states,
  data_quality: WorkbenchTerms.data_quality,
  target_basis: { piece: '件', batch: '批' },
  completion_basis: { complete_reports: '逐次报工记录' },
};
// 候选的生成时执行记录读取时已按值域准入（facts/candidate_facts.py 的 _execution_at_generation，读不出记 null 并给缺项）；
// 试调草稿与方案里的执行记录是保存时的副本，读取时不再准入。所以登记过的项遇到词表外的码显示“其他取值”，没有值显示“未知”。
function executionValue(value, key = 'execution_state') {
  const table = executionTexts[key];
  if (table && value != null) return Object.prototype.hasOwnProperty.call(table, value) ? table[value] : '其他取值';
  if (typeof value === 'boolean')
    return ['records_complete', 'quantity_complete'].includes(key) ? (value ? '完整' : '不完整') : value ? '是' : '否';
  return typeof value === 'string' ? value : number(value);
}
function executionMissing(task, key) {
  const problem = task.data_gaps.find(
    (row) => row.field === 'execution_at_generation.' + key || row.field === 'execution_at_generation',
  );
  return problem ? problem.message : '保存时未记录' + executionLabels[key] + '。';
}
function executionField(task, key) {
  const execution = task.execution_at_generation,
    value = execution[key];
  if (value === null || value === undefined) return executionMissing(task, key);
  return executionValue(value, key);
}
function executionRows(task) {
  const execution = task.execution_at_generation;
  const range =
    execution.first_actual_start || execution.confirmed_finish
      ? WorkbenchFormat.rangeParts(execution.first_actual_start, execution.confirmed_finish)
      : null;
  return Object.keys(execution).map((key) => {
    const value = execution[key];
    if (
      value === null ||
      value === undefined ||
      (value === '' && (key === 'first_actual_start' || key === 'confirmed_finish'))
    )
      return { key, label: executionLabels[key], text: executionMissing(task, key) };
    if (key === 'first_actual_start' || key === 'confirmed_finish') {
      const start = key === 'first_actual_start';
      return {
        key,
        label: executionLabels[key],
        text: start ? range.startText : range.endText,
        title: start ? range.startExact : range.endExact,
      };
    }
    return { key, label: executionLabels[key], text: executionValue(value, key) };
  });
}
function quantityLabel(task, key = 'quantity') {
  if (task[key] !== null) return number(task[key]);
  const fields =
    key === 'quantity'
      ? [
          'quantity',
          'execution_at_generation.target_quantity',
          'execution_at_generation.target_basis',
          'execution_at_generation',
          'piece_id',
        ]
      : ['batch_quantity', 'batch'];
  const problem = fields.map((field) => task.data_gaps.find((item) => item.field === field)).find(Boolean);
  return problem ? problem.message : key === 'quantity' ? '生成时工序目标量缺少依据。' : '归档整批量缺少依据。';
}
const pieceLabel = (t) =>
  t.piece_id === null
    ? t.data_gaps.some((g) => g.field === 'piece_id')
      ? '分件未记录'
      : '共同工序'
    : '分件 ' + t.piece_id;
const operationSearchTerms = (row) => [
  row.operation_ref,
  row.batch_ref,
  row.batch_label,
  row.part_label,
  row.sequence,
  row.process_label,
  pieceLabel(row),
];
// 一侧安排（候选或原安排）的搜索词：执行主体经 ArrangementExecutor（外协按这一侧冻结的外协供应商名、自制按设备人员名），另加各实占段的设备人员名。
const sideSearchTerms = (side) =>
  side
    ? [
        side.row_ref,
        ...ArrangementExecutor.searchWords(side.source, {
          supplier: side.supplier && side.supplier.label,
          machine: side.machine && side.machine.label,
          operator: side.operator && side.operator.label,
        }),
        ...side.occupied_segments.flatMap((seg) => [
          seg.machine && seg.machine.label,
          seg.operator && seg.operator.label,
        ]),
      ]
    : [];
const searchText = (t) =>
  [...operationSearchTerms(t), ...sideSearchTerms(t), t.reason && t.reason.message]
    .filter((v) => v != null)
    .join(' ')
    .toLocaleLowerCase();
function matchesQuery(fact, query) {
  return SegmentLaneModel.matchesSearchTerms(fact.search, SegmentLaneModel.normalizeQuery(query));
}
// 一道安排的甘特事实 fact 是否列入：搜索词、只看变化的工序集合 operationRefs（不筛为 null），以及资源焦点 focus 下它在显式日期窗 range
// （完整视图为 null）内占用聚焦资源（occupies）。任务表、泳道与对照列表都按这一个判断，聚焦资源时列出的工序就是泳道上画得出条的工序。
function matches(fact, needle, operationRefs, focus, range) {
  return (
    SegmentLaneModel.matchesSearchTerms(fact.search, needle) &&
    (!operationRefs || operationRefs.has(fact.task.operation_ref)) &&
    (!focus || occupies(fact, fact.task, focus, range))
  );
}
function matching(prepared, query, focus, unplanned) {
  const needle = SegmentLaneModel.normalizeQuery(query);
  if (!unplanned)
    return prepared.items.filter((item) => matches(item, needle, null, focus, prepared.range)).map((item) => item.task);
  // 未安排的工序没有时间与实占段，按它不占用的资源（occupied_*_refs 为空）判断焦点。
  return prepared.unplanned
    .filter(
      (item) =>
        SegmentLaneModel.matchesSearchTerms(item.search, needle) && (!focus || resourceMatches(item.task, focus)),
    )
    .map((item) => item.task);
}
const resource = (t, mode) => (mode === 'batch' ? { ref: t.batch_ref, label: t.batch_label } : t[mode]);
// 安排一侧（候选任务、原安排行或对照的候选一侧）自己占用的资源里有没有聚焦资源 focus：occupied_*_refs 是后端按实占段（没有展开段时是
// 安排行自己的设备、人员；外协与零工时点不占资源）给出的占用。
function resourceMatches(side, focus) {
  const occupied = focus.kind === 'machine' ? side.occupied_machine_refs : side.occupied_operator_refs;
  return occupied.includes(focus.ref);
}
// 资源焦点 focus 下这道安排（甘特事实 fact，side 是它的安排一侧）在显式日期窗 range（完整视图为 null）内是否占用聚焦资源：有实占段的看
// 各段（SegmentLaneModel.entryShown，与泳道上画出的段同一取法；指定段序号 segIndex 时只核验该段）；没有展开段的整道安排看它在窗内且自己占用这台资源（resourceMatches）。
function occupies(fact, side, focus, range, segIndex = null) {
  if (fact.segments) {
    if (segIndex !== null) {
      const entry = fact.segments.entries[segIndex];
      return Boolean(entry && SegmentLaneModel.entryShown(entry, range, focus));
    }
    return fact.segments.entries.some((entry) => SegmentLaneModel.entryShown(entry, range, focus));
  }
  return SegmentLaneModel.inWindow(fact.span, range) && resourceMatches(side, focus);
}
// 当前侧选中的任务（含可选段序号 segIndex）在 mode 维度、显式日期窗内是否存在未筛选甘特条（区分被筛选遮挡与窗外/未排）。
function hasWindowBar(prepared, task, segIndex, mode) {
  const fact = task && task.row_ref !== null ? prepared.taskIndex.get(task.row_ref) : null;
  return Boolean(
    fact &&
      SegmentLaneModel.bars(fact, mode, prepared.range, null).some((item) =>
        SegmentLaneModel.barPicked(segIndex, item),
      ),
  );
}
// 记下的资源都带永久编号和归档名称（候选任务、原安排与实占段同一口径）。工序标签同理，各处直读：候选侧取受理归档的
// 批次、工序与零件（facts/candidate_facts.py 的 base_operation_labels），正式侧取该版本的批次头与 Schedule 行快照（同文件的 baseline_operation_labels）；
// 批次交付行的零件名另取自 Batches.part_name，可以缺（facts/delivery_projection.py 的 part_label_missing）。
// 外协供应商位置与本厂设备、人员位置的说法都经 ArrangementExecutor（supplierSlot / slot）：自制工序没有外协供应商、外协工序不占本厂设备人员，
// 都写“不适用”；外协没记供应商写“未指定外协供应商”。还没安排、也没记资源的一边写“尚未安排”。
function resourceLabelValue(side, kind, value) {
  if (!value && ['unscheduled', 'skipped'].includes(side.status)) return '尚未安排';
  if (kind === 'supplier') return ArrangementExecutor.supplierSlot(side.source, value && value.label);
  if (value) return value.label;
  return ArrangementExecutor.slot(side.source, PointContract.isPoint(side) ? '不占用（零工时工序）' : '未指定');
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
  if (row.baseline) return '原安排' + (row.baselinePoint ? ' · 零工时工序' : '') + suffix;
  if (row.point) return (reference ? '正式归档 · ' : '') + '零工时工序' + suffix;
  return count > 1 ? (reference ? '正式归档 · ' : '') + '重叠子行' + suffix : reference ? '正式归档' : '新安排';
}
// segIndex 为 null 是整道工序；给出段序号时写这一段的起止与资源，并附整道起止。
function title(t, segIndex = null) {
  const seg = segIndex === null ? null : t.occupied_segments[segIndex];
  const start = seg ? seg.start : t.start,
    end = seg ? seg.end : t.end;
  const machine = seg ? segmentResourceLabel(t, seg, 'machine') : resourceLabel(t, 'machine');
  const operator = seg ? segmentResourceLabel(t, seg, 'operator') : resourceLabel(t, 'operator');
  return [
    t.batch_label,
    number(t.sequence) + ' · ' + t.process_label,
    pieceLabel(t),
    '本工序目标量：' + quantityLabel(t) + ' · 归档整批量：' + quantityLabel(t, 'batch_quantity'),
    (seg ? SegmentLaneModel.segmentOrdinal(segIndex, t.occupied_segments.length, seg) : '') +
      WorkbenchFormat.rangeParts(start, end).text,
    seg ? '整道工序：' + WorkbenchFormat.rangeParts(t.start, t.end).text : null,
    PointContract.isPoint(t) ? '零工时工序 · 不占设备人员' : null,
    WorkbenchTerms.is_retained(t) ? '保留原因：' + WorkbenchTerms.retention_reasons[t.retention_reason] : null,
    ArrangementExecutor.summary(t.source, t.supplier && t.supplier.label, '设备：' + machine + '\n人员：' + operator),
  ]
    .filter(Boolean)
    .join('\n');
}
function tracks(items) {
  return SegmentLaneModel.packLanes(items, {
    tieBreak: (a, b) => a.task.row_ref.localeCompare(b.task.row_ref),
  });
}
function specialLaneLabel(id, mode) {
  if (id === 'external') return ArrangementExecutor.terms.supplier;
  if (id === 'zero') return '零工时工序（不占' + kindLabels[mode] + '）';
  return '未指定' + kindLabels[mode];
}
// range 是显式日期窗（time_scope.range_start 非空时的读取范围 [start, end)，完整视图为 null）：带日期窗时时间轴锁定在它上面，
// 不被安排跨度或原安排撑宽，窗外的条与段不上轴（SegmentLaneModel.bars）。span 是安排跨度 task_span（没有安排时为 null），
// hasPoints 记有没有零工时点：完整视图的时间轴由 RunBaselineModel.selectPrepared 并入原安排后统一留白。
function prepare(data) {
  const items = data.tasks.map((task) =>
    SegmentLaneModel.laneFact(task, { task, search: searchText(task), point: PointContract.isPoint(task) }),
  );
  const range =
    data.time_scope.range_start === null
      ? null
      : { start: instant(data.time_scope.range_start), end: instant(data.time_scope.range_end) };
  const span = data.task_span ? { start: instant(data.task_span.start), end: instant(data.task_span.end) } : null;
  return {
    items,
    unplanned: data.unplanned_operations.map((task) => ({ task, search: searchText(task) })),
    taskIndex: new Map(items.map((item) => [item.task.row_ref, item])),
    range,
    span,
    hasPoints: items.some((item) => item.point),
  };
}
// focus 是资源焦点（候选页按资源收窄，不聚焦为 null）：分组时只让在窗内占用聚焦资源的工序（occupies，与 selectPrepared 同一判断）排轨，
// 且只出显示在甘特上的段（SegmentLaneModel.bars）；不占用这台资源的整道条不进泳道，免得把同组工序挤出假重叠子行。焦点记在结果上供
// selectPrepared 按同一焦点筛工序。
function groupPrepared(prepared, mode, focus) {
  const raw = new Map(),
    groups = new Map(),
    G = PointGanttModel;
  function pushItem(id, label, item) {
    if (!raw.has(id)) raw.set(id, { id, label, items: [] });
    raw.get(id).items.push(item);
  }
  // Overlap belongs to this resource grouping, while parsed time/search facts belong to the data.
  // 分段条落到这一段资源的泳道（SegmentLaneModel.bars），整道条落到安排行自己的资源；无资源工序统一按
  // SegmentLaneModel.laneGroup 归入 external / zero / unbound，不再按行号裂变泳道。
  for (const fact of prepared.items) {
    if (focus && !occupies(fact, fact.task, focus, prepared.range)) continue;
    for (const item of SegmentLaneModel.bars(fact, mode, prepared.range, focus)) {
      const task = item.task;
      const r = item.seg ? item.seg[mode] : resource(task, mode);
      const id = SegmentLaneModel.laneGroup(mode, {
        batchId: task.batch_ref,
        resourceRef: mode === 'batch' ? null : r && r.ref,
        external: task.source === 'external',
        zero: item.point,
      });
      const label = mode === 'batch' ? task.batch_label : r ? r.label : specialLaneLabel(id, mode);
      pushItem(id, label, item);
    }
  }
  for (const [id, group] of SegmentLaneModel.orderLaneGroups(raw, mode)) {
    groups.set(id, {
      id: group.id,
      label: group.label,
      normal: tracks(group.items.filter((item) => !item.point)),
      points: G.prepareTracks(group.items.filter((item) => item.point)),
    });
  }
  return { ...prepared, mode, focus, groups };
}
// 条已按资源焦点分好（groupPrepared），这里只按入选的工序（matches）留条。
function selectPrepared(prepared, query, operationRefs) {
  const needle = SegmentLaneModel.normalizeQuery(query),
    groups = new Map(),
    tasks = [],
    taskOrder = new Map();
  for (const fact of prepared.items)
    if (matches(fact, needle, operationRefs, prepared.focus, prepared.range)) {
      taskOrder.set(fact.task.row_ref, tasks.length);
      tasks.push(fact.task);
    }
  for (const [id, group] of prepared.groups) {
    const normal = group.normal.map((lane) => lane.filter((item) => taskOrder.has(item.task.row_ref)));
    let count = 0;
    for (const lane of normal) count += lane.length;
    const shownPoints = new Set();
    for (const item of group.points) {
      if (taskOrder.has(item.task.row_ref)) {
        shownPoints.add(item);
        count++;
      }
    }
    if (!count) continue;
    groups.set(id, { id: group.id, label: group.label, normal, points: group.points, shownPoints });
  }
  return { ...prepared, groups, tasks, taskOrder };
}
// 唯一调用方（RunBaselineModel.layoutPrepared）把点状工序单独成行：点状行自带 lane 与 laneCount。
function groupRows(group, start, end, width) {
  const points = group.points.length
    ? PointGanttModel.layoutTracks(group.points, start, end, width).map((lane) =>
        lane.filter((item) => group.shownPoints.has(item)),
      )
    : [];
  const laneCount = group.normal.length + points.length,
    rows = [];
  group.normal.forEach((items, lane) => {
    if (items.length)
      rows.push({
        id: group.id,
        key: group.id + ':' + lane,
        label: group.label,
        items,
        taskCount: SegmentLaneModel.taskCount(items, (item) => item.task),
        height: 56,
        lane,
        laneCount,
        normalLaneCount: group.normal.length,
        point: false,
      });
  });
  points.forEach((items, lane) => {
    if (items.length)
      rows.push({
        id: group.id,
        key: group.id + ':point:' + lane,
        label: group.label,
        items,
        taskCount: SegmentLaneModel.taskCount(items, (item) => item.task),
        height: 56,
        lane,
        laneCount: points.length,
        normalLaneCount: group.normal.length,
        point: true,
      });
  });
  return rows;
}
// 一次选中解析成 pick = { baseline, owner, segIndex }：候选条按安排行，原安排叠层按工序（每道工序至多一条原安排行，可展开为多段实占）。
function picks(pick, item, baseline) {
  return (
    !!pick &&
    pick.baseline === baseline &&
    (baseline ? item.comparison.operation_ref : item.task.row_ref) === pick.owner &&
    SegmentLaneModel.barPicked(pick.segIndex, item)
  );
}
const RunCandidateModel = {
  timeLabel,
  number,
  signedChange,
  visibleRows,
  matchesQuery,
  matching,
  prepare,
  groupPrepared,
  selectPrepared,
  groupRows,
  picks,
  title,
  laneLabel,
  specialLaneLabel,
  pieceLabel,
  operationSearchTerms,
  sideSearchTerms,
  quantityLabel,
  resourceLabel,
  segmentResourceLabel,
  resourceMatches,
  occupies,
  hasWindowBar,
  kindLabels,
  executionLabels,
  executionValue,
  executionField,
  executionRows,
};
export {
  RunCandidateModel,
  timeLabel,
  number,
  signedChange,
  visibleRows,
  matchesQuery,
  matching,
  prepare,
  groupPrepared,
  selectPrepared,
  groupRows,
  picks,
  title,
  laneLabel,
  specialLaneLabel,
  pieceLabel,
  operationSearchTerms,
  sideSearchTerms,
  quantityLabel,
  resourceLabel,
  segmentResourceLabel,
  resourceMatches,
  occupies,
  hasWindowBar,
  kindLabels,
  executionLabels,
  executionValue,
  executionField,
  executionRows,
};
export default RunCandidateModel;
