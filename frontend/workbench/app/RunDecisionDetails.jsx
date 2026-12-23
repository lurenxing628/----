import React from './shared/runtime/react.js';
import C from './RunCandidateControls.jsx';
import { Pager, Button } from './ResourceControls.jsx';
import { Export } from './RunDecisionExport.jsx';
import { Reasons } from './RunReasons.jsx';
import M from './RunCandidateModel.js';
import { instant } from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import T from './WorkbenchTerms.js';
import F from './WorkbenchFormat.js';
import RunOperationEffort from './RunOperationEffort.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import RunDecisionAPI from './RunDecisionAPI.js';
import { ImpactSummaryStrip, ImpactBadges } from './WorkbenchPlanImpact.jsx';
import { DelayDiagnosisSummary, DelayDiagnosisPanel } from './WorkbenchDelayDiagnosis.jsx';
import { useQuery } from './shared/session/query.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import APSBatchContract from './BatchContract.js';
import ArrangementExecutor from './ArrangementExecutor.js';

const batchChanges = [
  ['all', '全部'],
  ['changed', '有明确变化'],
  ['earlier', '预计完工提前'],
  ['later', '预计完工推迟'],
  ['new_overdue', '新增超期'],
  ['relieved_overdue', '解除超期'],
  ['completion_improved', '工序安排改善'],
  ['completion_worsened', '工序安排变差'],
  ['operation_changed', '工序安排变化'],
  ['unchanged', '持平'],
  ['unknown', '差值待确认'],
];
const operationChanges = [
  ['all', '全部'],
  ['changed', '有明确变化'],
  ['added', '新增安排'],
  ['removed', '移除安排'],
  ['moved', '时间移动'],
  ['machine_changed', '设备变化'],
  ['operator_changed', '人员变化'],
  ['supplier_changed', '供应商变化'],
  ['source_changed', '内外协变化'],
  ['status_changed', '排产状态变化'],
  ['unchanged', '持平'],
  ['unknown', '差值待确认'],
];
const batchSorts = [
  ['current_priority', '当前风险优先'],
  ['worsened', '恶化优先'],
  ['improved', '改善优先'],
  ['after_delay_hours', '当前拖期'],
  ['delay_delta_hours', '拖期变化'],
  ['finish_delta_hours', '完工变化'],
  ['batch_id', '批次编号'],
];
const changeLabels = Object.fromEntries([...batchChanges, ...operationChanges]);
const deliveryFilters = [
  ['attention', '需关注：超期、待料、未排'],
  ['all', '全部批次'],
  ['overdue', '已确认超期'],
  ['deferred', '待料未排'],
  ['unplanned', '其他未排'],
  ['on_time', '已确认准时'],
];
const detailKeys = [
  'page',
  'size',
  'change_kind',
  'sort',
  'order',
  'batch_ref',
  'resource_ref',
  'snapshot_ref',
  'delivery_filter',
  'color_tier',
];
function slackText(value) {
  if (value === null) return '未记录';
  return F.directionalDelta(value, {
    digits: 2,
    trim: true,
    positive: '余量',
    negative: '超期',
    zero: '刚好到期',
    unit: ' 小时',
  });
}
// 决策页账单 row.is_pinned / row.membership_state 是排产受理时冻结的归档事实，不代表活表状态；
// 钉死/解钉与“钉死该批并重新排产”统一消费实时批次投影按代增量覆盖交付的 live.pin_action。
function PinActions({ row, liveBatchState, onPinBatch, onPinAndReplan, disabled }) {
  const ref = row.batch_ref;
  if (liveBatchState.entries.has(ref)) {
    const entry = liveBatchState.entries.get(ref);
    const live = entry === 'deleted' ? null : entry;
    const currentPinned = live ? Boolean(live.pinned) : false;
    const pinReason = live ? live.pin_action.reason : '该批次已删除，不能钉死。';
    const blocked = Boolean(disabled);
    return (
      <div className="rd-pin-actions">
        <Button
          icon="lock"
          className="mini"
          data-decision-pin={ref}
          disabled={blocked}
          reasonDisplay="tooltip"
          reason={pinReason}
          onClick={() => onPinBatch(row, !currentPinned)}
        >
          {currentPinned ? '解除钉死' : '钉死'}
        </Button>
        {!currentPinned && (
          <Button
            icon="arrow-right"
            className="mini"
            data-decision-pin-replan={ref}
            disabled={blocked}
            reasonDisplay="tooltip"
            reason={pinReason}
            onClick={() => onPinAndReplan(row)}
          >
            钉死该批并重新排产
          </Button>
        )}
      </div>
    );
  }
  if (liveBatchState.errors.has(ref)) {
    const pinReason = '批次实时状态读取失败，请刷新后重试。';
    return (
      <div className="rd-pin-actions">
        <Button
          icon="lock"
          className="mini"
          data-decision-pin={ref}
          disabled
          reasonDisplay="tooltip"
          reason={pinReason}
        >
          钉死
        </Button>
        <Button
          icon="arrow-right"
          className="mini"
          data-decision-pin-replan={ref}
          disabled
          reasonDisplay="tooltip"
          reason={pinReason}
        >
          钉死该批并重新排产
        </Button>
      </div>
    );
  }
  return (
    <div className="rd-pin-actions">
      <Button
        icon="lock"
        className="mini"
        data-decision-pin={ref}
        disabled
        reasonDisplay="tooltip"
        reason="正在读取批次实时状态…"
      >
        钉死
      </Button>
      <Button
        icon="arrow-right"
        className="mini"
        data-decision-pin-replan={ref}
        disabled
        reasonDisplay="tooltip"
        reason="正在读取批次实时状态…"
      >
        钉死该批并重新排产
      </Button>
    </div>
  );
}
function amount(value, suffix = '') {
  return value == null ? '未记录' : M.number(value) + suffix;
}
function deliveryHours(value, suffix = '') {
  return F.magnitude(value, { digits: 2, trim: true }) + suffix;
}
function deliveryDelta(value, negative = '提前', positive = '推迟') {
  return value == null
    ? '差值待确认'
    : F.directionalDelta(value, { digits: 2, trim: true, positive, negative, zero: '持平', unit: ' 小时' });
}
function delta(value, negative = '提前', positive = '推迟', suffix = ' 小时') {
  return value == null
    ? '差值待确认'
    : F.directionalDelta(value, { digits: 3, trim: true, positive, negative, zero: '持平', unit: suffix });
}
// 单位只跟具体数值：本范围未指定交期、待确认都不带单位。
function riskValue(summary, key, unit = '', format = M.number) {
  return summary.state === 'not_applicable'
    ? '本范围未指定交期'
    : summary[key] == null
      ? '待确认'
      : format(summary[key]) + unit;
}
function SummarySide({ summary, label, absent, formal }) {
  const closedOut = absent ? 0 : summary.closed_out_batch_count;
  const schedulableBatches = absent ? null : summary.batch_count - closedOut;
  return (
    <div className="rd-summary-side">
      <strong>{label}</strong>
      {absent ? (
        <p>{formal ? '排产时尚无正式计划，比较基准缺失。' : '请在上方选择比较基准候选。'}</p>
      ) : (
        <>
          <span>
            工序已排齐 {amount(summary.complete_batch_count)} / {amount(schedulableBatches)} 批
          </span>
          {closedOut > 0 && <span>已结案退出 {amount(closedOut)} 批</span>}
          <span>
            {T.overdue_label(T.has_actual_delivery(summary))} {riskValue(summary, 'overdue_count')}
            {summary.overdue_count === null &&
              summary.known_due_count > 0 &&
              '（已知 ' + amount(summary.known_overdue_count, ' 批') + '）'}{' '}
            · 总拖期 {riskValue(summary, 'total_tardiness_hours', ' 小时', deliveryHours)}
            {summary.total_tardiness_hours === null &&
              summary.known_due_count > 0 &&
              '（已知小计 ' + deliveryHours(summary.known_tardiness_hours, ' 小时') + '）'}
          </span>
          <details className="rd-summary-basis">
            <summary>交期计算范围</summary>
            <p>{T.delivery_coverage(summary)}</p>
            {summary.deferred_batch_count > 0 && (
              <p>全部未安排工序均因缺料的批次 {amount(summary.deferred_batch_count, ' 批')}</p>
            )}
          </details>
        </>
      )}
    </div>
  );
}
function Summary({ data }) {
  const summary = data.summary,
    common = summary.common_delivery;
  const commonHasActual = T.has_actual_delivery(common.before) || T.has_actual_delivery(common.after),
    notApplicable = common.state === 'not_applicable';
  return (
    <div className="rd-impact-summary">
      <SummarySide
        summary={summary.before}
        label="比较基准"
        absent={data.baseline.state !== 'available'}
        formal={data.baseline.kind === 'admission_official'}
      />
      <SummarySide summary={summary.after} label="当前方案" />
      <details className="rd-common-delivery">
        <summary>双方都已排齐 · {summary.common_completed_batch_count} 批</summary>
        {summary.common_completed_batch_count === 0 ? (
          <p>{common.reason.message}</p>
        ) : (
          <>
            <span>
              总拖期：{riskValue(common.before, 'total_tardiness_hours', ' 小时', deliveryHours)} →{' '}
              {riskValue(common.after, 'total_tardiness_hours', ' 小时', deliveryHours)} ·{' '}
              {notApplicable ? T.delta_states.not_applicable : deliveryDelta(common.delay_delta_hours, '减少', '增加')}
            </span>
            <span>
              {T.overdue_label(commonHasActual)}：{riskValue(common.before, 'overdue_count', ' 批')} →{' '}
              {riskValue(common.after, 'overdue_count', ' 批')} ·{' '}
              {notApplicable ? T.delta_states.not_applicable : delta(common.overdue_delta_count, '减少', '增加', ' 批')}
            </span>
            <small>{T.delivery_coverage(common.after)}</small>
            {common.reason && <small>{common.reason.message}</small>}
          </>
        )}
      </details>
    </div>
  );
}
function Changes({ values }) {
  return (
    <div className="rd-change-list">
      {values.map((value) => (
        <span key={value} className="rd-badge">
          {changeLabels[value]}
        </span>
      ))}
    </div>
  );
}
// onDrill 为空：明细是过渡展示值，定位按钮保留位置但不可点。
function Locate({ row, onDrill }) {
  return (
    <div className="rd-locate">
      <Button
        icon="chart-gantt"
        className="mini"
        disabled={!onDrill || !row.drill.selected}
        title={!row.drill.selected ? '当前方案不含该已结案工序' : undefined}
        onClick={() => onDrill(row.drill.selected)}
      >
        查看当前甘特
      </Button>
      <Button
        icon="chart-gantt"
        className="mini"
        disabled={!onDrill || !row.drill.reference}
        title={!row.drill.reference ? '对照安排未记录' : undefined}
        onClick={() => onDrill(row.drill.reference)}
      >
        查看对照甘特
      </Button>
      {row.drill.selected &&
        row.after &&
        (row.after.ordinary_unscheduled_operation_count > 0 || row.after.deferred_operation_count > 0) && (
          <Button
            icon="arrow-right"
            disabled={!onDrill}
            onClick={() => onDrill({ ...row.drill.selected, candidate_tab: 'unplanned' })}
          >
            查看未安排工序
          </Button>
        )}
    </div>
  );
}
function BatchDelivery({ value, absent }) {
  if (absent) return <span className="rc-muted">{T.arrangement_states.unavailable}</span>;
  if (T.is_actual_delivery(value)) {
    return (
      <>
        <strong>{T.delivery_completion_label(value) + ' · ' + amount(value.operation_count, ' 道工序')}</strong>
        <span
          title={
            value.planned_finish ? F.dateTime(value.planned_finish, { seconds: true, fractions: true }) : undefined
          }
        >
          {value.planned_finish
            ? '报工确认完工：' + F.compactDateTime(value.planned_finish, { year: true })
            : '报工完工待确认'}
        </span>
        <span>
          {T.delivery_risk_label(value.risk, value.delivery_source)}
          {value.delay_hours !== null && ' · ' + deliveryHours(value.delay_hours, ' 小时')}
        </span>
      </>
    );
  }
  const missing = T.missing_arrangements(value.ordinary_unscheduled_operation_count, value.deferred_operation_count);
  const complete = value.completion_state === 'complete';
  return (
    <>
      <strong>
        {complete
          ? T.delivery_completion_states.complete + ' · ' + amount(value.operation_count, ' 道工序')
          : '已安排 ' + amount(value.scheduled_operation_count) + ' / ' + amount(value.operation_count) + ' 道'}
      </strong>
      {missing && <small>{missing}</small>}
      {value.partial_planned_finish && (
        <small title={F.dateTime(value.partial_planned_finish, { seconds: true, fractions: true })}>
          {T.arrangement_labels.partial_finish} {F.compactDateTime(value.partial_planned_finish, { year: true })}
        </small>
      )}
      <span
        title={value.planned_finish ? F.dateTime(value.planned_finish, { seconds: true, fractions: true }) : undefined}
      >
        {value.planned_finish
          ? T.arrangement_labels.planned_finish + '：' + F.compactDateTime(value.planned_finish, { year: true })
          : '批次完工待确认'}
      </span>
      {(complete || value.risk !== 'unknown' || value.delay_hours !== null) && (
        <span>
          {T.delivery_risks[value.risk]}
          {value.delay_hours !== null && ' · ' + deliveryHours(value.delay_hours, ' 小时')}
        </span>
      )}
    </>
  );
}
function resourceText(codes, ref, label) {
  return F.resourceLabel(codes[ref], label);
}
function resourceNames(row, kind, codes) {
  const resources = RunOperationEffort.occupiedResources(row, kind);
  return resources.length
    ? resources.map((resource) => resourceText(codes, resource.ref, resource.label)).join('、')
    : '未记录';
}
function ArrangementSegment({ row, codes }) {
  const isPoint = row.duration_seconds === 0;
  const range = F.rangeWithTitle(row.start, row.end);
  return (
    <>
      <span title={range.title}>{isPoint ? F.compactDateTime(row.start) + '（零工时工序）' : range.text}</span>
      <small>
        {ArrangementExecutor.isExternal(row.source)
          ? ArrangementExecutor.supplierText(row.supplier && resourceText(codes, row.supplier.ref, row.supplier.label))
          : '设备：' + resourceNames(row, 'machine', codes) + ' · 人员：' + resourceNames(row, 'operator', codes)}
      </small>
      <small>来源：{T.operation_sources[row.source]}</small>
    </>
  );
}
function Arrangement({ row, absent, state, codes }) {
  if (absent) return <span className="rc-muted">{T.arrangement_states.unavailable}</span>;
  if (!row)
    return (
      <>
        <span className="rc-muted">{T.arrangement_states[state.status]}</span>
        {state.reason && <small>{state.reason.message}</small>}
      </>
    );
  return (
    <>
      <ArrangementSegment row={row} codes={codes} />
      <Reasons rows={row.data_gaps} />
    </>
  );
}
function Constraints({ value }) {
  // 保留原因为空表示这一侧没有安排（导出同列留空）。
  const retention = (reason) => (reason === null ? '无安排' : T.retention_reasons[reason]);
  const reported = value.execution_state !== 'unreported';
  return (
    <>
      {value.protected_at_admission && <strong>排产时保留原安排</strong>}
      {reported && (
        <>
          <span>
            {T.execution_states[value.execution_state]}
            {value.data_quality !== 'complete' && ' · ' + T.data_quality[value.data_quality]}
          </span>
          <small>
            已完工 {amount(value.known_completed_quantity, ' 件')} · 剩余 {amount(value.remaining_quantity, ' 件')}
          </small>
        </>
      )}
      {!reported && value.data_quality === 'invalid' && <span>报工资料需复核</span>}
      {value.first_actual_start && (
        <small title={F.dateTime(value.first_actual_start, { seconds: true, fractions: true })}>
          实际开工 {F.compactDateTime(value.first_actual_start)}
        </small>
      )}
      {value.confirmed_finish && (
        <small title={F.dateTime(value.confirmed_finish, { seconds: true, fractions: true })}>
          报工完工 {F.compactDateTime(value.confirmed_finish)}
        </small>
      )}
      <details className="rd-effort-record">
        <summary>报工与保留记录</summary>
        <span>
          报工：{T.execution_states[value.execution_state]} · {T.data_quality[value.data_quality]}
        </span>
        <span>
          已完工 {amount(value.known_completed_quantity, ' 件')} · 剩余 {amount(value.remaining_quantity, ' 件')}
        </span>
        <span>
          排产时保留 {value.protected_at_admission ? '是' : '否'} · 当前方案保留原因{' '}
          {retention(value.selected_retention_reason)} · 固定对照保留原因 {retention(value.reference_retention_reason)}
        </span>
      </details>
      <Reasons rows={value.reasons} />
    </>
  );
}
function CurrentRisk({ row }) {
  const value = row.after,
    actual = T.is_actual_delivery(value);
  const missing = actual
    ? null
    : T.missing_arrangements(value.ordinary_unscheduled_operation_count, value.deferred_operation_count);
  const riskText = T.delivery_risk_label(value.risk, value.delivery_source);
  return (
    <>
      <span className={'rd-batch-risk rd-risk-' + value.risk}>
        {riskText}
        {value.delay_hours !== null && ' · ' + deliveryHours(value.delay_hours, ' 小时')}
      </span>
      {missing && <small>{missing}</small>}
      <small>
        {actual
          ? T.delivery_completion_label(value) + ' · ' + amount(value.operation_count, ' 道工序')
          : amount(value.scheduled_operation_count) + ' / ' + amount(value.operation_count) + ' 道已安排'}
      </small>
    </>
  );
}
// stale：列表是过渡展示值（方案对比页或本面板的读取进行中），选批与钉死按钮保留位置但不可点。
function BatchList({
  data,
  difference,
  selectedRef,
  onSelect,
  onPinBatch,
  onPinAndReplan,
  pinBusy,
  stale,
  liveBatchState,
}) {
  const hasActual = data.items.some((row) => T.is_actual_delivery(row.after));
  return (
    <div className="wb-table-frame rd-master-frame" data-sticky-head aria-busy={Boolean(stale)}>
      <table
        className={'wb-table rd-master-table' + (difference ? ' rd-master-differences' : '')}
        aria-label={difference ? '批次工序安排差异' : '当前方案交期与未排批次'}
      >
        <thead>
          <tr>
            <th scope="col">批次</th>
            <th scope="col">交期</th>
            <th scope="col">{T.finish_label(hasActual)} / 待料</th>
            {difference && <th scope="col">与固定对照的变化</th>}
            <th scope="col">交付状态</th>
          </tr>
        </thead>
        <tbody>
          {data.items.map((row) => (
            <tr
              key={row.batch_ref}
              data-decision-batch={row.batch_ref}
              data-color-tier={row.color_tier}
              aria-selected={row.batch_ref === selectedRef}
            >
              <td>
                <Button
                  className="btn link"
                  data-wb-print-value
                  disabled={Boolean(stale)}
                  aria-label={'查看' + row.batch_id + (difference ? '安排差异' : '工序链')}
                  aria-pressed={row.batch_ref === selectedRef}
                  onClick={() => onSelect(row)}
                >
                  {row.batch_id}
                </Button>
                <small>
                  {row.part_no || '图号未记录'} · {row.part_label || T.name_missing}
                </small>
                <ImpactBadges
                  tier={row.color_tier}
                  priority={row.priority}
                  isPinned={row.is_pinned}
                  stillOverdue={row.still_overdue}
                  dueDateChanged={row.due_date_changed}
                  attributionKind={row.attribution_kind}
                  reasonCode={row.reason_code}
                  machineChangeCount={row.machine_change_count}
                />
              </td>
              <td>
                {T.due_date(row.due_date, row.due_state, row.due_issue)}
                <small data-impact-slack>{slackText(row.slack_hours)}</small>
              </td>
              <td>
                <span
                  title={
                    row.after.planned_finish
                      ? F.dateTime(row.after.planned_finish, { seconds: true, fractions: true })
                      : undefined
                  }
                >
                  {row.after.planned_finish
                    ? F.compactDateTime(row.after.planned_finish)
                    : T.delivery_completion_label(row.after)}
                </span>
                {T.is_actual_delivery(row.after) && row.after.planned_finish && <small>报工确认完工</small>}
                {!row.after.planned_finish && row.after.partial_planned_finish && (
                  <small title={F.dateTime(row.after.partial_planned_finish, { seconds: true, fractions: true })}>
                    已排部分至 {F.compactDateTime(row.after.partial_planned_finish)}
                  </small>
                )}
              </td>
              {difference && (
                <td>
                  <strong>{amount(row.operation_change_count, ' 道工序有变化')}</strong>
                  <small>
                    批次末端{' '}
                    {T.batch_delta_text(
                      row.finish_delta_hours,
                      {
                        baselineAvailable: data.baseline.state === 'available',
                        comparable: row.delivery_comparable,
                        dueMissing: false,
                      },
                      '差值待确认',
                      deliveryDelta,
                    )}
                  </small>
                  {row.operation_unknown_count > 0 && (
                    <small>{amount(row.operation_unknown_count, ' 道工序差值待确认')}</small>
                  )}
                </td>
              )}
              <td>
                <CurrentRisk row={row} />
                <DelayDiagnosisSummary diagnosis={row.after && row.after.delay_diagnosis} />
                <PinActions
                  row={row}
                  liveBatchState={liveBatchState}
                  onPinBatch={onPinBatch}
                  onPinAndReplan={onPinAndReplan}
                  disabled={Boolean(stale || pinBusy)}
                />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
function ChainTimeline({ row, bounds, difference }) {
  if (!bounds) return <span className="rc-muted">安排时间待确认</span>;
  const sides = difference
      ? [
          ['before', '固定对照'],
          ['after', '当前查看'],
        ]
      : [['after', '当前查看']],
    span = bounds.end - bounds.start;
  const rangeText = (bar) =>
    F.dateTime(bar.start, { seconds: true, fractions: true }) +
    ' 至 ' +
    F.dateTime(bar.end, { seconds: true, fractions: true });
  const descriptions = [],
    tracks = sides.map(([key, label]) => {
      const part = row[key],
        status = row[key + '_state'].status;
      // 有分段的安排按各段分别画条与读屏，段间空档不算占用。
      const bars = part ? SegmentLaneModel.pieces(part) : [];
      const describeBar = ({ seg: bar, segIndex }) =>
        (segIndex !== null && bar.role ? SegmentLaneModel.roleLabel(bar) + ' ' : '') + rangeText(bar);
      descriptions.push(label + '：' + (part ? bars.map(describeBar).join('、') : T.arrangement_states[status]));
      return (
        <div key={key} className={'rd-chain-track rd-chain-' + key}>
          <span className="wb-visually-hidden">{label}</span>
          {bars.map(({ seg: bar }, index) => {
            const start = instant(bar.start),
              end = instant(bar.end);
            const rolePrefix = bar.role ? SegmentLaneModel.roleLabel(bar) + ' · ' : '';
            return (
              <span
                key={index}
                className={'rd-chain-bar' + (start === end ? ' rd-chain-point' : '')}
                data-segment-role={bar.role || undefined}
                title={label + ' · ' + rolePrefix + rangeText(bar)}
                style={{
                  left: ((start - bounds.start) / span) * 100 + '%',
                  width: start === end ? undefined : ((end - start) / span) * 100 + '%',
                }}
              />
            );
          })}
        </div>
      );
    });
  return (
    <div className="rd-chain-timeline" role="img" aria-label={descriptions.join('；')}>
      {tracks}
    </div>
  );
}
function OperationFacts({ row, baseline }) {
  return (
    <details className="rd-chain-facts">
      <summary>工时需求、保留与报工</summary>
      <div className="rd-chain-facts-body">
        <div>
          <strong>当前保存的需求</strong>
          <RunOperationEffort.Effort value={row.runtime_effort.after} showStandard={false} />
          <strong>固定对照需求</strong>
          <RunOperationEffort.Effort value={row.runtime_effort.before} absent={baseline.state !== 'available'} />
          <RunOperationEffort.Standard value={row.effort} />
        </div>
        <div>
          <Constraints value={row.constraints} />
          {row.data_gaps.length > 0 && <Reasons rows={row.data_gaps} />}
        </div>
        <WorkbenchReference value={row.operation_ref} />
      </div>
    </details>
  );
}
function OperationChain({ data, difference, onDrill }) {
  const codes = data.resource_business_codes;
  const intervals = data.items.flatMap((row) =>
    (difference ? ['before', 'after'] : ['after'])
      .filter((side) => row[side])
      .flatMap((side) =>
        SegmentLaneModel.pieces(row[side]).map(({ seg }) => ({
          start: instant(seg.start),
          end: instant(seg.end),
          startText: seg.start,
          endText: seg.end,
        })),
      ),
  );
  const low = intervals.length ? intervals.reduce((a, b) => (a.start < b.start ? a : b)) : null,
    high = intervals.length ? intervals.reduce((a, b) => (a.end > b.end ? a : b)) : null;
  const bounds = low && high ? { start: low.start, end: high.end > low.start ? high.end : low.start + 1 } : null;
  return (
    <div className="rd-chain">
      {bounds && (
        <div className="rd-chain-axis">
          <span>本页工序时间轴</span>
          <span>{F.dateTime(low.startText, { seconds: true, fractions: true })}</span>
          <span>{F.dateTime(high.endText, { seconds: true, fractions: true })}</span>
        </div>
      )}
      {data.items.map((row) => (
        <article className="rd-chain-operation" key={row.operation_ref} data-decision-operation={row.operation_ref}>
          <div className="rd-chain-row">
            <div className="rd-chain-label">
              <strong>
                {amount(row.sequence)} · {row.process_label}
              </strong>
              <small>
                {M.pieceLabel(row)} · {amount(row.quantity, ' 件')}
              </small>
            </div>
            <ChainTimeline row={row} bounds={bounds} difference={difference} />
            <div className="rd-chain-arrangements">
              {difference && (
                <div>
                  <small>固定对照</small>
                  <Arrangement
                    row={row.before}
                    absent={data.baseline.state !== 'available'}
                    state={row.before_state}
                    codes={codes}
                  />
                </div>
              )}
              <div>
                {difference && <small>当前查看</small>}
                <Arrangement row={row.after} state={row.after_state} codes={codes} />
              </div>
            </div>
            {difference && (
              <div className="rd-chain-changes">
                <Changes values={row.change_kinds} />
                <small>开始 {delta(row.start_delta_hours)}</small>
                <small>结束 {delta(row.end_delta_hours)}</small>
              </div>
            )}
            <Locate row={row} onDrill={onDrill} />
          </div>
          <OperationFacts row={row} baseline={data.baseline} />
        </article>
      ))}
    </div>
  );
}
// defaultChangeKind：差异页未选工序变化时的默认筛选；在排工序零调整时取“全部”，结案退出工序不进“有明确变化”。
function BatchChain({
  result,
  stale,
  batch,
  difference,
  defaultChangeKind,
  query,
  onQuery,
  onDrill,
  batchDrill,
  onDiagnosisTarget,
  onPinBatch,
  onPinAndReplan,
  pinBusy,
  liveBatchState,
  onRefreshPinActions,
  headingRef,
  enabled,
}) {
  const scope = result.data.scope,
    runRef = result.data.run.run_ref;
  const stored = Object.fromEntries(
    Object.entries(query).filter(
      ([key]) => detailKeys.includes(key) && !['delivery_filter', 'color_tier', 'batch_ref'].includes(key),
    ),
  );
  const q = RunDecisionAPI.detailScope(
    runRef,
    {
      ...stored,
      comparison_mode: scope.comparison_mode,
      resource_view: scope.resource_view,
      selected_candidate_ref: scope.selected_candidate_ref,
      ...(scope.comparison_mode === 'candidates' ? { reference_candidate_ref: scope.reference.candidate_ref } : {}),
      range_start: scope.range_start,
      range_end: scope.range_end,
      batch_ref: batch.batch_ref,
      change_kind: difference ? stored.change_kind || defaultChangeKind : 'all',
      sort: stored.sort || 'sequence',
      order: stored.order || 'asc',
    },
    'operations',
  );
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const key = JSON.stringify(q),
    queryDeps = [runRef, key, result.meta.snapshot_ref];
  const queryIdentity = React.useMemo(() => ({}), queryDeps);
  const [pausedIdentity, setPausedIdentity] = React.useState(null);
  const paused = pausedIdentity === queryIdentity;
  // 同一批次、同一筛选（变化类型、资源）下翻页、排序、改每页条数，以及同一比较刷新换首屏票的读取进行中，继续显示上一页工序链（read.shown）；
  // 首屏票只在读取依赖里触发重读，不进保留身份。
  const facetKey = JSON.stringify([runRef, q.change_kind, q.resource_ref || null]);
  const read = useQuery((signal) => RunDecisionAPI.decisionDetails(runRef, q, 'operations', signal), queryDeps, {
      enabled: enabled && !stale && !paused,
      keep: facetKey,
    }),
    detailResult = read.result;
  const shownResult = read.shown,
    data = shownResult && shownResult.data;
  // 工序行的定位、导出、翻页和续票只认本面板当前身份的结果 liveDetail；批次头的定位认当前比较与时间窗一致的 batchDrill。
  const liveDetail = stale ? null : detailResult,
    drill = liveDetail ? onDrill : null;
  function apply(change, paging = false) {
    const next = { ...stored, batch_ref: batch.batch_ref, ...change, page: paging ? change.page : 1 };
    delete next.snapshot_ref;
    if (paging && liveDetail) next.snapshot_ref = liveDetail.meta.snapshot_ref;
    setPausedIdentity(null);
    onQuery(next);
  }
  // 用户改工序链筛选、翻页或每页条数：明细条件随方案对比页进侧栏记忆，解开侧栏锁；刷新只回第 1 页重读，不解锁。
  function update(change, paging = false) {
    unlockSidebar();
    apply(change, paging);
  }
  function refreshChain() {
    apply({});
    read.reload();
    onRefreshPinActions();
  }
  return (
    <section
      className="rd-batch-detail"
      aria-label={difference ? '选中批次的工序安排差异' : '选中批次的完整当前工序链'}
      aria-busy={read.loading || undefined}
    >
      <div className="rd-batch-detail-heading">
        <div>
          <h3 tabIndex={-1} ref={headingRef}>
            {batch.batch_id} · {difference ? '工序安排差异' : '完整工序链'}
          </h3>
          <p>
            {batch.part_no || '图号未记录'} · {batch.part_label || T.name_missing} · {amount(batch.quantity, ' 件')} ·
            优先级 {APSBatchContract.label('priority', batch.priority)}
          </p>
          <small>
            {T.due_date(batch.due_date, batch.due_state, batch.due_issue)} · {slackText(batch.slack_hours)}
          </small>
          <ImpactBadges
            tier={batch.color_tier}
            priority={batch.priority}
            isPinned={batch.is_pinned}
            stillOverdue={batch.still_overdue}
            dueDateChanged={batch.due_date_changed}
            attributionKind={batch.attribution_kind}
            reasonCode={batch.reason_code}
            machineChangeCount={batch.machine_change_count}
          />
        </div>
        <div className="rc-tools">
          <PinActions
            row={batch}
            liveBatchState={liveBatchState}
            onPinBatch={onPinBatch}
            onPinAndReplan={onPinAndReplan}
            disabled={stale || Boolean(pinBusy)}
          />
          <Locate row={batch} onDrill={batchDrill} />
          <Button
            icon="refresh-cw"
            aria-label="刷新选中批次工序链"
            disabled={stale || read.loading}
            onClick={refreshChain}
          />
        </div>
      </div>
      <div className="rd-batch-detail-status">
        <CurrentRisk row={batch} />
        {difference && (
          <>
            {batch.operation_change_count > 0 && (
              <span>{amount(batch.operation_change_count, ' 道工序有明确变化')}</span>
            )}
            {batch.operation_unknown_count > 0 && (
              <span>{amount(batch.operation_unknown_count, ' 道工序差值待确认')}</span>
            )}
          </>
        )}
      </div>
      <details className="rd-batch-source">
        <summary>批次交付与记录依据</summary>
        <div className="rd-batch-source-sides">
          <div>
            <strong>固定对照</strong>
            <BatchDelivery value={batch.before} absent={result.data.baseline.state !== 'available'} />
          </div>
          <div>
            <strong>当前查看</strong>
            <BatchDelivery value={batch.after} />
          </div>
          <div>
            <strong>批次末端与拖期</strong>
            <span>
              {T.finish_label(
                (result.data.baseline.state === 'available' && batch.before && T.is_actual_delivery(batch.before)) ||
                  T.is_actual_delivery(batch.after),
              )}{' '}
              {T.batch_delta_text(
                batch.finish_delta_hours,
                {
                  baselineAvailable: result.data.baseline.state === 'available',
                  comparable: batch.delivery_comparable,
                  dueMissing: false,
                },
                '差值待确认',
                deliveryDelta,
              )}
            </span>
            <span>
              拖期{' '}
              {batch.due_state === 'unspecified'
                ? '未指定交期'
                : T.batch_delta_text(
                    batch.delay_delta_hours,
                    {
                      baselineAvailable: result.data.baseline.state === 'available',
                      comparable: batch.delivery_comparable,
                      dueMissing: batch.due_issue === 'due_date_missing',
                    },
                    '差值待确认',
                    (value) => deliveryDelta(value, '减少', '增加'),
                  )}
            </span>
            <Changes values={batch.change_kinds} />
          </div>
        </div>
        {batch.after && batch.after.delay_diagnosis && (
          <DelayDiagnosisPanel
            title="当前查看超期核对"
            diagnosis={batch.after.delay_diagnosis}
            onNavigateTarget={onDiagnosisTarget}
            disabled={stale || !onDiagnosisTarget}
          />
        )}
        {result.data.baseline.state === 'available' && batch.before && batch.before.delay_diagnosis && (
          <DelayDiagnosisPanel
            title="固定对照超期核对"
            diagnosis={batch.before.delay_diagnosis}
            onNavigateTarget={onDiagnosisTarget}
            disabled={stale || !onDiagnosisTarget}
          />
        )}
        <WorkbenchReference value={batch.batch_ref} />
      </details>
      <div className="rd-detail-filters">
        {difference && (
          <label>
            工序变化
            <select
              aria-label="选中批次工序变化类型"
              value={q.change_kind}
              disabled={stale || read.loading}
              onChange={(event) => update({ change_kind: event.target.value })}
            >
              {operationChanges.map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
        )}
        {difference && data && (
          <label>
            资源
            <select
              aria-label="选中批次变化资源"
              value={q.resource_ref || ''}
              disabled={stale || read.loading}
              onChange={(event) => update({ resource_ref: event.target.value || undefined })}
            >
              <option value="">全部设备 / 人员</option>
              {data.filter_options.resources.map((row) => (
                <option key={row.ref} value={row.ref}>
                  {row.kind === 'machine' ? '设备' : '人员'} ·{' '}
                  {resourceText(data.resource_business_codes, row.ref, row.label)}
                </option>
              ))}
            </select>
          </label>
        )}
        {shownResult && (
          <Export
            key={liveDetail ? liveDetail.meta.snapshot_ref : 'unavailable'}
            result={liveDetail}
            initialSection="operations"
            filterQuery={q}
            onRefresh={refreshChain}
          />
        )}
      </div>
      <C.ErrorBox error={read.error} />
      {read.loading && (
        <div className="rc-tools">
          <span role="status">正在读取选中批次的工序安排。</span>
          <Button icon="x" onClick={() => setPausedIdentity(queryIdentity)}>
            取消读取
          </Button>
        </div>
      )}
      {paused && (
        <p className="rc-muted" role="status">
          工序链读取已取消，点击刷新继续。
        </p>
      )}
      {data && (
        <>
          <Reasons rows={shownResult.warnings} />
          {data.items.length ? (
            <OperationChain data={data} difference={difference} onDrill={drill} />
          ) : (
            <div className="rc-empty">
              <p>
                {data.page.total > 0
                  ? '当前页没有工序。'
                  : difference
                    ? '没有符合筛选的变化。'
                    : '当前筛选下没有工序资料。'}
              </p>
              <Button
                disabled={!liveDetail}
                onClick={() =>
                  data.page.total > 0
                    ? update({ page: 1 }, true)
                    : update({ change_kind: 'all', resource_ref: undefined })
                }
              >
                {data.page.total > 0 ? '返回第 1 页' : '清除工序筛选'}
              </Button>
            </div>
          )}
        </>
      )}
      {(!data || data.items.length > 0) && (
        <div className="rc-heading rd-detail-pages">
          {data && (
            <span className="rc-muted">
              当前工序筛选 {data.page.total} 道 · 本页 {data.items.length} 道
            </span>
          )}
          <label>
            每页
            <select
              aria-label="工序链每页条数"
              value={q.size}
              disabled={!liveDetail}
              onChange={(event) => update({ size: Number(event.target.value) })}
            >
              <option value="20">20 条</option>
              <option value="50">50 条</option>
            </select>
          </label>
          <Pager
            label="选中批次工序链"
            page={data ? data.page.number : q.page}
            pages={data ? data.page.pages : undefined}
            disabled={!liveDetail}
            onPage={(page) => update({ page }, true)}
          />
        </div>
      )}
    </section>
  );
}
function isArrangementsEqual(summary, difference, sameCandidate) {
  const changed = summary && summary.operation_changes.changed_operation_count;
  return Boolean(
    difference &&
      !sameCandidate &&
      changed &&
      changed.scope === 'full_admission' &&
      changed.state === 'complete' &&
      changed.value === 0,
  );
}
// 未结案工序安排一致时，没有选中批次就先选结案退出的批次：这页要看的是它，排在第一行的往往是零调整的在排批次。
function pickDefaultBatch(nextData, difference, sameCandidate) {
  const equal = isArrangementsEqual(nextData.summary, difference, sameCandidate);
  const closedOut = nextData.summary.after.closed_out_batch_count;
  return (
    (equal && closedOut > 0 && nextData.items.find((row) => row.after.delivery_source === 'closed_out_actual')) ||
    nextData.items[0] ||
    null
  );
}
// stale：result 是方案对比页读取进行中的过渡展示值（见 RunDecisionComparison.Workspace）；subjectSwitching：这次读取换了比较主体（候选或对照），
// result 属于上一个主体。
function Pane({
  result,
  stale,
  subjectSwitching,
  section,
  query,
  onQuery,
  selectedBatchRef,
  selectedBatch,
  selectedBatchWindowMatch,
  onSelectBatch,
  onHydrateBatch,
  closedOutIntent,
  pairSummary,
  onResolvePairSummary,
  chainQuery,
  onChainQuery,
  onDrill,
  onDiagnosisTarget,
  onPinBatch,
  onPinAndReplan,
  pinBusy,
  liveBatchState,
  pinRevision,
  onReportPinRefs,
  onRefreshPinActions,
  onChooseReference,
  enabled,
}) {
  const overview = result.data,
    scope = overview.scope,
    runRef = overview.run.run_ref,
    difference = section === 'differences';
  const sameCandidate =
    difference &&
    scope.comparison_mode === 'candidates' &&
    scope.selected_candidate_ref === scope.reference.candidate_ref;
  const shared = {
    comparison_mode: scope.comparison_mode,
    resource_view: scope.resource_view,
    selected_candidate_ref: scope.selected_candidate_ref,
    range_start: scope.range_start,
    range_end: scope.range_end,
    ...(scope.comparison_mode === 'candidates' ? { reference_candidate_ref: scope.reference.candidate_ref } : {}),
  };
  const buildBatchScope = (values) =>
    RunDecisionAPI.detailScope(
      runRef,
      {
        delivery_filter: difference ? 'all' : 'attention',
        change_kind: difference ? 'changed' : 'all',
        sort: 'current_priority',
        order: 'asc',
        ...values,
        ...shared,
      },
      'batches',
    );
  const stored = Object.fromEntries(Object.entries(query).filter(([name]) => detailKeys.includes(name)));
  const q = buildBatchScope(stored),
    key = JSON.stringify(q);
  // 五档汇总条的分面身份（不含 color_tier / page / size / sort / order / 本面板与首屏的快照票 / selected_batch_ref）：
  // 仅切换单个档位或翻页排序时经 useQuery.keep 保留同分面五档计数；改筛选或对照时换分面身份，新计数到达前为 null，绝不误显 0。
  const facetKey = JSON.stringify([
    runRef,
    section,
    scope.comparison_mode,
    scope.resource_view,
    scope.selected_candidate_ref,
    scope.comparison_mode === 'candidates' ? scope.reference.candidate_ref : scope.reference.baseline_ref,
    scope.range_start,
    scope.range_end,
    q.batch_ref || null,
    q.delivery_filter,
    q.change_kind,
  ]);
  const needsAnchorResolve = Boolean(selectedBatchRef && (!selectedBatch || !selectedBatchWindowMatch));
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const queryDeps = [runRef, key, section, result.meta.snapshot_ref];
  const queryIdentity = React.useMemo(() => ({}), queryDeps);
  const [pausedIdentity, setPausedIdentity] = React.useState(null);
  const paused = pausedIdentity === queryIdentity;
  const headingRef = React.useRef(null),
    focusRequested = React.useRef(false);
  const read = useQuery(
    (signal) =>
      RunDecisionAPI.decisionDetails(
        runRef,
        needsAnchorResolve ? { ...q, selected_batch_ref: selectedBatchRef } : q,
        'batches',
        signal,
      ),
    queryDeps,
    { enabled: enabled && !stale && !paused && !sameCandidate, keep: facetKey },
  );
  // 批次列表、筛选选项、汇总与数据来源显示 read.shown：同分面翻页、排序、切档位的读取进行中继续显示上一页，不卸载列表。
  const detailResult = read.result,
    shownResult = read.shown,
    data = shownResult && shownResult.data,
    options = data && data.filter_options;
  // 五档计数跟着 read.shown 走：同一主体的方案对比读取进行中照常显示上一次计数；换比较主体时撤下，不把上一个主体的计数挂在新选择名下。
  const impactSummary = !subjectSwitching && data && data.impact_summary ? data.impact_summary : null;
  // 选批、钉死、定位甘特、导出、翻页和续票只认 liveDetail：方案对比页过渡展示（stale）或本面板读取进行中时是 null。
  const liveDetail = stale ? null : detailResult;
  const activeSummary = (data && data.summary) || pairSummary;
  const changed = activeSummary && activeSummary.operation_changes.changed_operation_count;
  const arrangementsEqual = isArrangementsEqual(activeSummary, difference, sameCandidate);
  // 整批结案退出是受理时定下的：各候选同一组，正式计划一侧不标结案，所以当前方案一侧的批次数就是调整计数排除的结案批次。
  const closedOut = activeSummary && activeSummary.after.closed_out_batch_count;
  const selected = selectedBatchRef
    ? (data &&
        (data.items.find((row) => row.batch_ref === selectedBatchRef) ||
          (data.selected_batch && data.selected_batch.batch_ref === selectedBatchRef ? data.selected_batch : null))) ||
      selectedBatch
    : data && pickDefaultBatch(data, difference, sameCandidate);
  const selectedRef = selected && selected.batch_ref;
  const retained = Boolean(selected && data && !data.items.some((row) => row.batch_ref === selectedRef));
  const visibleBatchRefs = React.useMemo(() => {
    if (!enabled || stale || sameCandidate) return [];
    if (paused || read.error) return selectedRef ? [selectedRef] : [];
    if (read.loading || !liveDetail) return [];
    const refs = liveDetail.data.items.map((row) => row.batch_ref);
    if (selectedRef) refs.push(selectedRef);
    return Array.from(new Set(refs)).sort();
  }, [enabled, stale, sameCandidate, paused, read.error, read.loading, liveDetail, selectedRef]);
  const visibleBatchKey = visibleBatchRefs.join('\n');
  React.useEffect(() => {
    onReportPinRefs(section, pinRevision, visibleBatchRefs);
  }, [section, pinRevision, visibleBatchKey, onReportPinRefs]);
  React.useEffect(() => () => onReportPinRefs(section, -1, []), [section, onReportPinRefs]);
  React.useEffect(() => {
    if (difference && read.error) closedOutIntent.cancel();
  }, [difference, read.error]);
  React.useEffect(() => {
    if (!enabled || !liveDetail) return;
    const nextData = liveDetail.data;
    onResolvePairSummary(nextData.summary);
    if (difference && closedOutIntent.consume(result.meta.snapshot_ref, key, nextData.items)) return;
    if (!selectedBatchRef) {
      const picked = pickDefaultBatch(nextData, difference, sameCandidate);
      if (picked) onSelectBatch(picked);
      return;
    }
    const resolved =
      nextData.items.find((row) => row.batch_ref === selectedBatchRef) ||
      (nextData.selected_batch && nextData.selected_batch.batch_ref === selectedBatchRef
        ? nextData.selected_batch
        : null);
    if (resolved && (!selectedBatch || !selectedBatchWindowMatch || selectedBatch !== resolved)) {
      onHydrateBatch(resolved);
    }
  }, [enabled, liveDetail, selectedBatchRef, difference, sameCandidate]);
  React.useEffect(() => {
    if (enabled && focusRequested.current && headingRef.current) {
      headingRef.current.focus();
      focusRequested.current = false;
    }
  }, [enabled, selectedRef, chainQuery.batch_ref, chainQuery.change_kind]);
  function selectBatch(row) {
    if (stale) return;
    const ref = row.batch_ref;
    focusRequested.current = true;
    // 点选批次本身是 entry（selected_batch_ref）；工序链条件跟着换批次时改的是侧栏记忆里的明细条件，随这次点选解锁。
    if (chainQuery.batch_ref !== ref || (arrangementsEqual && chainQuery.change_kind !== 'all')) {
      unlockSidebar();
      onChainQuery({
        ...chainQuery,
        batch_ref: ref,
        ...(arrangementsEqual ? { change_kind: 'all' } : {}),
        page: 1,
        snapshot_ref: undefined,
      });
    }
    onSelectBatch(row);
    if (ref === selectedRef && headingRef.current) {
      headingRef.current.focus();
      focusRequested.current = false;
    }
  }
  function apply(change, paging = false, preferClosedOut = false) {
    const next = { ...q, ...change, page: paging ? change.page : 1 };
    delete next.snapshot_ref;
    if (paging && liveDetail) next.snapshot_ref = liveDetail.meta.snapshot_ref;
    const nextStored = Object.fromEntries(Object.entries(next).filter(([name]) => detailKeys.includes(name)));
    if (difference) {
      if (preferClosedOut) closedOutIntent.arm(result.meta.snapshot_ref, JSON.stringify(buildBatchScope(nextStored)));
      else closedOutIntent.cancel();
    }
    setPausedIdentity(null);
    onQuery(nextStored);
  }
  // 用户改批次筛选、档位、排序、翻页或每页条数：明细条件随方案对比页进侧栏记忆，解开侧栏锁；刷新只回第 1 页重读，不解锁。
  function update(change, paging = false, preferClosedOut = false) {
    unlockSidebar();
    apply(change, paging, preferClosedOut);
  }
  function reload() {
    apply({});
    read.reload();
    onRefreshPinActions();
  }
  const missingChanges =
    difference &&
    changed &&
    changed.value === null &&
    changed.unknown_count > 0 &&
    !q.batch_ref &&
    q.change_kind === 'changed';
  const batchExportQuery = selectedRef ? { ...q, selected_batch_ref: selectedRef } : q;
  const batchHeaderDrill = !stale && (liveDetail || selectedBatchWindowMatch) ? onDrill : null;
  const chainReady = !difference || Boolean(activeSummary) || chainQuery.change_kind !== undefined;
  return (
    <section
      className="rd-impact rd-batch-workspace"
      aria-label={difference ? '方案差异与选中批次详情' : '当前交期与未排批次'}
      aria-busy={stale || read.loading || undefined}
    >
      <div className="rd-pane-intro">
        <h3>{difference ? '方案差异' : '交期与未排'}</h3>
      </div>
      {sameCandidate ? (
        <div className="rc-empty">
          <p>正在查看同一个方案。</p>
          <Button onClick={onChooseReference}>选择对照</Button>
        </div>
      ) : (
        <>
          <div className="rd-detail-filters">
            <label>
              批次
              <select
                aria-label="影响明细批次"
                value={q.batch_ref || ''}
                disabled={stale || read.loading || !data}
                onChange={(event) => update({ batch_ref: event.target.value || undefined })}
              >
                <option value="">全部批次</option>
                {options &&
                  options.batches.map((row) => (
                    <option key={row.ref} value={row.ref}>
                      {row.label}
                    </option>
                  ))}
              </select>
            </label>
            {!difference && (
              <label>
                当前状态
                <select
                  aria-label="当前交期与未排筛选"
                  value={q.delivery_filter}
                  disabled={stale || read.loading}
                  onChange={(event) => update({ delivery_filter: event.target.value })}
                >
                  {deliveryFilters.map(([value, label]) => (
                    <option key={value} value={value}>
                      {label}
                    </option>
                  ))}
                </select>
              </label>
            )}
            {difference && (
              <label>
                变化
                <select
                  aria-label="影响明细变化类型"
                  value={q.change_kind}
                  disabled={stale || read.loading}
                  onChange={(event) => update({ change_kind: event.target.value })}
                >
                  {batchChanges.map(([value, label]) => (
                    <option key={value} value={value}>
                      {label}
                    </option>
                  ))}
                </select>
              </label>
            )}
            <details className="rd-detail-more">
              <summary>更多显示</summary>
              <div className="rd-detail-filters">
                <label>
                  排序
                  <select
                    aria-label="影响明细排序"
                    value={q.sort}
                    disabled={stale || read.loading}
                    onChange={(event) => update({ sort: event.target.value })}
                  >
                    {batchSorts.map(([value, label]) => (
                      <option key={value} value={value}>
                        {label}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  顺序
                  <select
                    aria-label="影响明细排序顺序"
                    value={q.order}
                    disabled={stale || read.loading}
                    onChange={(event) => update({ order: event.target.value })}
                  >
                    <option value="desc">降序</option>
                    <option value="asc">升序</option>
                  </select>
                </label>
              </div>
            </details>
            <div className="rc-tools rd-detail-actions">
              {data && (
                <Export
                  key={liveDetail ? liveDetail.meta.snapshot_ref : 'unavailable'}
                  result={liveDetail}
                  initialSection="batches"
                  filterQuery={batchExportQuery}
                  onRefresh={reload}
                />
              )}
              <Button icon="refresh-cw" aria-label="刷新影响明细" disabled={stale || read.loading} onClick={reload} />
            </div>
          </div>
          <ImpactSummaryStrip
            summary={impactSummary}
            activeTier={q.color_tier}
            onSelectTier={(tier) => update({ color_tier: tier })}
            disabled={stale || read.loading}
            ariaLabel={difference ? '方案差异影响档位统计' : '交期与未排影响档位统计'}
          />
        </>
      )}
      <C.ErrorBox error={read.error} />
      {read.loading && (
        <div className="rc-tools">
          <span role="status">正在读取{difference ? '方案差异' : '当前交期与未排'}批次。</span>
          <Button
            icon="x"
            onClick={() => {
              if (difference) closedOutIntent.cancel();
              setPausedIdentity(queryIdentity);
            }}
          >
            取消读取
          </Button>
        </div>
      )}
      {paused && (
        <p className="rc-muted" role="status">
          明细读取已取消，点击刷新继续。
        </p>
      )}
      {data && (
        <>
          <Reasons rows={shownResult.warnings} />
          {!sameCandidate && (
            <>
              {arrangementsEqual && (
                <div className="rc-empty">
                  <p>
                    {closedOut > 0
                      ? '未结案工序安排一致（已结案退出 ' + amount(closedOut, ' 批') + '）。'
                      : '工序安排一致。'}
                  </p>
                  {data.items.length === 0 && (
                    <Button
                      disabled={!liveDetail}
                      onClick={() => {
                        const preferClosedOut = Boolean(
                          closedOut > 0 && (!selected || selected.after.delivery_source !== 'closed_out_actual'),
                        );
                        if (!selected) {
                          onSelectBatch(null);
                          onChainQuery({
                            ...chainQuery,
                            batch_ref: undefined,
                            resource_ref: undefined,
                            change_kind: 'all',
                            page: 1,
                            snapshot_ref: undefined,
                          });
                        }
                        update(
                          { batch_ref: undefined, change_kind: 'all', delivery_filter: 'all', color_tier: 'all' },
                          false,
                          preferClosedOut,
                        );
                      }}
                    >
                      查看全部批次
                    </Button>
                  )}
                </div>
              )}
              {data.items.length ? (
                <BatchList
                  data={data}
                  difference={difference}
                  selectedRef={selectedRef}
                  onSelect={selectBatch}
                  onPinBatch={onPinBatch}
                  onPinAndReplan={onPinAndReplan}
                  pinBusy={pinBusy}
                  stale={!liveDetail}
                  liveBatchState={liveBatchState}
                />
              ) : (
                !arrangementsEqual && (
                  <div className="rc-empty">
                    <p>
                      {data.page.total > 0
                        ? '当前页没有批次。'
                        : missingChanges
                          ? changed.reason.message
                          : difference
                            ? '没有符合筛选的变化。'
                            : '没有符合筛选的批次。'}
                    </p>
                    <Button
                      disabled={!liveDetail}
                      onClick={() =>
                        data.page.total > 0
                          ? update({ page: 1 }, true)
                          : update({
                              batch_ref: undefined,
                              change_kind: missingChanges ? 'all' : difference ? 'changed' : 'all',
                              delivery_filter: 'all',
                              color_tier: 'all',
                            })
                      }
                    >
                      {data.page.total > 0 ? '返回第 1 页' : missingChanges ? '查看全部批次' : '清除筛选'}
                    </Button>
                  </div>
                )
              )}
            </>
          )}
        </>
      )}
      {!sameCandidate && (!data || data.items.length > 0) && (
        <div className="rc-heading rd-detail-pages">
          {data && (
            <span className="rc-muted">
              当前筛选 {data.page.total} 批 · 本页 {data.items.length} 批
            </span>
          )}
          <label>
            每页
            <select
              aria-label="影响明细每页条数"
              value={q.size}
              disabled={!liveDetail}
              onChange={(event) => update({ size: Number(event.target.value) })}
            >
              <option value="20">20 条</option>
              <option value="50">50 条</option>
            </select>
          </label>
          <Pager
            label={difference ? '方案差异批次' : '当前交期与未排'}
            page={data ? data.page.number : q.page}
            pages={data ? data.page.pages : undefined}
            disabled={!liveDetail}
            onPage={(page) => update({ page }, true)}
          />
        </div>
      )}
      {selected && !sameCandidate && (
        <>
          {retained && (
            <div className="rd-retained-batch">
              <Button
                className="btn link"
                data-wb-print-value
                disabled={!liveDetail}
                onClick={() => selectBatch(selected)}
              >
                当前查看：{selected.batch_id}
              </Button>
            </div>
          )}
          <BatchChain
            key={(difference ? 'difference:' : 'delivery:') + selected.batch_ref}
            result={result}
            stale={stale}
            batch={selected}
            batchDrill={batchHeaderDrill}
            onDiagnosisTarget={stale ? null : onDiagnosisTarget}
            difference={difference}
            defaultChangeKind={arrangementsEqual ? 'all' : 'changed'}
            query={
              chainQuery.batch_ref && chainQuery.batch_ref !== selected.batch_ref
                ? { ...chainQuery, page: 1, snapshot_ref: undefined }
                : chainQuery
            }
            onQuery={onChainQuery}
            onDrill={stale ? null : onDrill}
            onPinBatch={onPinBatch}
            onPinAndReplan={onPinAndReplan}
            pinBusy={pinBusy}
            liveBatchState={liveBatchState}
            onRefreshPinActions={onRefreshPinActions}
            headingRef={headingRef}
            enabled={enabled && chainReady}
          />
        </>
      )}
      <details className="rd-delivery-source">
        <summary>数据来源</summary>
        {data && <Summary data={data} />}
      </details>
    </section>
  );
}
const RunDecisionDetails = {
  Pane,
  BatchList,
  BatchChain,
  OperationChain,
  ChainTimeline,
  CurrentRisk,
  Arrangement,
  Summary,
  delta,
};
export {
  RunDecisionDetails,
  Pane,
  BatchList,
  BatchChain,
  OperationChain,
  ChainTimeline,
  CurrentRisk,
  Arrangement,
  Summary,
  delta,
};
export default RunDecisionDetails;
