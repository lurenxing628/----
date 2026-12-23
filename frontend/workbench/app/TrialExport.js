import T from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import C from './TrialContract.js';
import { booleanText, csvCell, localTimeText } from './shared/csv.js';
import { DELAY_DIAGNOSIS_EXPORT_HEADERS } from './WorkbenchDelayDiagnosis.jsx';

const headers = [
  '方案',
  '方案状态',
  '约束检查',
  '对比基准方案',
  T.changeover_count + '（次）',
  '批次',
  '产品',
  '数量（件）',
  '优先级',
  '交期（截至日）',
  '对比基准预计完工 / 报工确认完工',
  '试调预计完工 / 报工确认完工',
  '超期（小时）',
  '预计完工提前（小时，负数为延后）',
  '工序调整',
  '换设备',
  '调整工序数',
  '换设备工序数',
  '交付风险',
  '影响档位',
  '交期判定',
  '原工序安排',
  '试调工序安排',
  '原已安排部分预计完工',
  '试调已安排部分预计完工',
  '原其他未安排工序',
  '原缺料未安排工序',
  '试调其他未安排工序',
  '试调缺料未安排工序',
  '草稿编号',
  '试调方案编号',
  '原来源编号',
  '试调方案保存时间',
  '核对提示',
  ...DELAY_DIAGNOSIS_EXPORT_HEADERS,
];

function note(data) {
  return (
    '对比方案：' +
    T.trial_source_label(data.base_identity) +
    '；更新时间：' +
    localTimeText(data.scenario_ref ? data.saved_at : data.updated_at) +
    '；导出 ' +
    data.impacts.length +
    ' 批次、' +
    data.task_count +
    ' 道安排、' +
    data.unplanned_operations.length +
    ' 道未安排工序。'
  );
}
// 每一格在组行时已经写成最终的样子（代号写中文、是否写“是 / 否”、时刻写空格），这里只按 csvCell 写出。
function document(filename, columns, rows) {
  return {
    filename,
    mime: 'text/csv;charset=utf-8',
    text:
      '\uFEFF' +
      columns.map((header) => csvCell(header)).join(',') +
      '\r\n' +
      rows.map((row) => row.map((value) => csvCell(value)).join(',')).join('\r\n') +
      '\r\n',
  };
}
function baseRefLabel(base) {
  if (base.plan_ref) return '计划：' + base.plan_ref;
  if (base.candidate_ref) return '排产候选：' + base.candidate_ref;
  return '试调方案：' + base.scenario_ref;
}
function csv(data) {
  const c = data.comparison;
  const constraints =
    '约束检查：' +
    T.trial_constraint_status(data.validation.constraints_status) +
    '；问题 ' +
    data.validation.issues.length +
    ' 项';
  const statusLabel = data.scenario_ref ? T.trial_scenario_status : T.trial_draft_status(data.status);
  const common = [
    data.name || '未命名试调草稿',
    statusLabel,
    constraints,
    T.trial_source_label(data.base_identity),
    c.changeovers,
  ];
  const evidence = [
    data.draft_ref,
    data.scenario_ref,
    baseRefLabel(data.base),
    data.scenario_ref ? localTimeText(data.saved_at) : undefined,
    note(data),
  ];
  const finishText = (side, value) =>
    T.is_actual_delivery(side) && value ? '报工确认完工：' + localTimeText(value) : localTimeText(value);
  const rows = data.impacts.map((batch) => {
    const after = batch.after;
    const opComplete = batch.op_changes_state === 'complete';
    const improvement = batch.shift_hours === null ? null : -batch.shift_hours;
    const diagnosis = after && after.delay_diagnosis;
    const diagnosisCells = diagnosis
      ? [diagnosis.summary, diagnosis.explanation, diagnosis.gap_text, diagnosis.suggestion]
      : [null, null, null, null];
    return common.concat(
      [
        batch.batch_id,
        batch.part_name,
        batch.quantity,
        T.batch_priorities[batch.priority],
        batch.due_date,
        finishText(batch.before, batch.old_finish_at),
        after ? finishText(after, batch.new_finish_at) : null,
        after ? after.delay_hours : null,
        improvement,
        opComplete ? booleanText(batch.op_changed > 0) : null,
        batch.machine_change_count === null ? null : booleanText(batch.machine_change_count > 0),
        opComplete ? batch.op_changed : null,
        batch.machine_change_count,
        after ? T.delivery_risk_label(after.risk, after.delivery_source) : '已退出本次试调',
        T.plan_impact_color_tiers[batch.color_tier],
        T.due_date(batch.due_date, batch.due_state, batch.due_issue),
        T.delivery_completion_label(batch.before),
        after ? T.delivery_completion_label(after) : '已退出本次试调',
        localTimeText(batch.before.partial_planned_finish),
        after ? localTimeText(after.partial_planned_finish) : null,
        batch.before.ordinary_unscheduled_operation_count,
        batch.before.deferred_operation_count,
        after ? after.ordinary_unscheduled_operation_count : null,
        after ? after.deferred_operation_count : null,
      ],
      evidence,
      diagnosisCells,
    );
  });
  return document('方案试调对比.csv', headers, rows);
}
function preparation(data) {
  const columns = [
    '方案',
    '安排侧',
    '批次',
    '工序',
    '顺序',
    '分件',
    '工序安排',
    '准备状态',
    '工序类别',
    '原需求目标量',
    '原需求数量依据',
    '本次执行目标量',
    '本次执行数量依据',
    '本次执行剩余',
    '准备标准工时（小时）',
    '加工标准工时（小时）',
    '所需标准工时（小时）',
    '归档标准准备（小时）',
    '归档单件标准（小时）',
    '归档标准总需求（小时）',
    '外协周期（天）',
    '外协组',
    '外协合并规则',
    '完整性',
    '缺项说明',
    '工序编号',
    '批次编号',
    '任务编号',
    '草稿编号',
    '试调方案编号',
    '需求来源',
    '源排产编号',
    '源候选编号',
    '源正式计划编号',
    '源试调方案编号',
    '当前汇总口径',
  ];
  const allRows = [
    ...data.tasks,
    ...data.unplanned_operations,
    ...data.comparison.preparation_common.closed_out_operations,
  ];
  const rows = [];
  allRows.forEach((row) =>
    ['before', 'after'].forEach((side) => {
      const value = row.operation_effort[side],
        standard = value.standard,
        source = value.evidence_source;
      const summaryScope =
        side === 'before'
          ? '计入原安排汇总'
          : row.operation_effort.frozen_reason
            ? row.operation_effort.frozen_reason.message
            : '计入当前汇总';
      rows.push([
        data.name || '未命名试调草稿',
        side === 'before' ? '原安排' : '当前试调',
        row.batch_id,
        row.process_label,
        row.sequence,
        row.piece_id,
        T.preparation_allocations[value.allocation_state],
        T.setup_states[value.setup_state],
        T.effort_roles[value.requirement_role],
        value.target_quantity,
        T.effort_quantity_bases[value.quantity_basis],
        value.execution_target_quantity,
        T.effort_quantity_bases[value.execution_quantity_basis],
        value.remaining_quantity,
        value.setup_standard_hours,
        value.processing_standard_hours,
        value.required_standard_hours,
        standard.setup_standard_hours,
        standard.unit_standard_hours,
        standard.standard_total_hours,
        // 外协合并规则写中文；自制工序或外协没有合并规则时留空。
        value.external_cycle_days,
        value.external_group_id,
        T.merge_modes[value.external_merge_mode],
        T.effort_states[value.state],
        WorkbenchFormat.issueText(value.data_gaps.map((item) => item.message)),
        row.operation_ref,
        row.batch_ref,
        row.task_ref || null,
        data.draft_ref,
        data.scenario_ref,
        T.effort_basis_labels[value.effort_basis],
        source.run_ref,
        source.candidate_ref,
        source.plan_ref,
        source.scenario_ref,
        summaryScope,
      ]);
    }),
  );
  return document('试调准备需求.csv', columns, rows);
}
// 汇总行的缺项说明：设备重叠逐对写出设备与两端，同机多段重叠各成一条。每端按这一侧的安排索引（arrangements，
// TrialContract.sideArrangements）定位，写工序编号与所属安排编号（背景实绩写统一的背景端说明）和起止，再附设备编号：
// 同机同起止但工序对不同的两条冲突也能分开核对。
function overlapEnd(row, prefix, label, arrangements) {
  const { operationRef, rowRef, task } = C.resolveTrialChangeoverEndpoint(row, prefix, arrangements);
  return (
    label +
    (task ? '工序 ' + operationRef + '（安排 ' + rowRef + '）' : C.backgroundEndpointLabel(operationRef)) +
    ' ' +
    localTimeText(row[prefix + '_start']) +
    ' 至 ' +
    localTimeText(row[prefix + '_end'])
  );
}
function changeoverIssueText(row, arrangements) {
  if (row.code !== 'arrangement_conflict') return row.message;
  return (
    row.message +
    '（设备 ' +
    (row.machine_label || T.changeover_name_missing.machine) +
    '，设备编号 ' +
    row.machine_ref +
    '：' +
    overlapEnd(row, 'previous', '前序', arrangements) +
    '；' +
    overlapEnd(row, 'next', '后序', arrangements) +
    '）'
  );
}
function changeovers(data) {
  const columns = [
    '方案',
    '安排侧',
    '记录类型',
    '工种切换次数（次）',
    '已知切换（次）',
    '未知工序数',
    '冲突数',
    '设备',
    '前工种',
    '后工种',
    '前序开工',
    '前序完工',
    '后序开工',
    '后序完工',
    '重叠',
    '缺项说明',
    '设备编号',
    '前工序编号',
    '后工序编号',
    '前安排编号',
    '后安排编号',
    '草稿编号',
    '试调方案编号',
  ];
  const common = data.comparison.changeover_common,
    rows = [];
  ['before', 'after'].forEach((side) => {
    const value = common[side],
      identity = [data.name || '未命名试调草稿', side === 'before' ? '原安排' : '当前试调'];
    const arrangements = C.sideArrangements(data.tasks, side);
    rows.push([
      ...identity,
      '汇总',
      value.count,
      value.known_count,
      value.unknown_count,
      value.conflict_count,
      null,
      null,
      null,
      null,
      null,
      null,
      null,
      null,
      WorkbenchFormat.issueText(value.issues.map((issue) => changeoverIssueText(issue, arrangements))),
      null,
      null,
      null,
      null,
      null,
      data.draft_ref,
      data.scenario_ref,
    ]);
    value.events.forEach((event) =>
      rows.push([
        ...identity,
        '切换事件',
        null,
        null,
        null,
        null,
        event.machine_label,
        event.previous_type,
        event.next_type,
        localTimeText(event.previous_start),
        localTimeText(event.previous_end),
        localTimeText(event.next_start),
        localTimeText(event.next_end),
        booleanText(event.overlap),
        event.conflict ? '此设备的实际安排存在重叠。' : '无',
        event.machine_ref,
        event.previous_operation_ref,
        event.next_operation_ref,
        event.previous_row_ref,
        event.next_row_ref,
        data.draft_ref,
        data.scenario_ref,
      ]),
    );
  });
  return document('试调工种切换.csv', columns, rows);
}
function raw(data) {
  return {
    filename: '试调原始数据.json',
    mime: 'application/json;charset=utf-8',
    text: JSON.stringify(data, (key, value) => (key === 'write_context' ? undefined : value), 2),
  };
}
const TrialExport = { csv, preparation, changeovers, raw };
export { TrialExport, csv, preparation, changeovers, raw };
export default TrialExport;
