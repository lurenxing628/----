import React from './shared/runtime/react.js';
import A from './RunCandidateAPI.js';
import D from './RunDecisionAPI.js';
import C from './RunCandidateControls.jsx';
import { Button } from './ResourceControls.jsx';
import M from './RunCandidateModel.js';
import { instant } from './PointGanttModel.js';
import G from './RunGenerationContract.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { useQuery } from './shared/session/query.js';
import { useIntentKey } from './shared/session/command-session.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import RunPresentation from './RunPresentation.js';
import { Reasons } from './RunReasons.jsx';
import { Export } from './RunDecisionExport.jsx';
import {
  Metric,
  deltaDirectionText,
  formatMetricNumber,
  formatMetricValue,
  metricCoverage,
  referenceNotice,
} from './RunDecisionMetrics.jsx';
import RunDecisionRecommendation from './RunDecisionRecommendation.jsx';
import RunDecisionProcess from './RunDecisionProcess.jsx';
import RunDecisionCompletion from './RunDecisionCompletion.jsx';
import RunDecisionResources from './RunDecisionResources.jsx';
import RunDecisionPreparation from './RunDecisionPreparation.jsx';
import RunDecisionDetails from './RunDecisionDetails.jsx';
import RunCandidateAnalysis from './RunCandidateAnalysis.jsx';
import APSBatchAPI from './BatchAPI.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { ref48 } from './shared/contract/kit.js';

const EMPTY_PIN_ENTRIES = new Map();
const EMPTY_PIN_ERRORS = new Set();
const groups = {
  completeness: '工序安排',
  delivery: '批次交付',
  time: '时间与目标',
  preparation: '准备与工种切换',
  resources: '设备与人员',
  stability: '安排变化',
};
const metricSources = {
  archived_delivery: '保存的交付计算',
  saved_algorithm: '计算时保存的统计',
  candidate_comparison: '保存的安排对照',
  archived_resource_calendar: '排产时的班表',
  runtime_operation_effort: '排产时保存的工时需求',
  archived_changeover_events: '设备工种切换记录',
  admission: '本次选中的工序',
  candidate_tasks: '保存的候选安排',
};
const countText = (value) => (value === null || value === undefined ? '资料未记录' : M.number(value));
// RunDecisionAPI.scope 只保留非空的范围键；未设置范围时输入框显示为空。
const rangeDraft = (value) => ({
  start: value.range_start === undefined ? '' : value.range_start,
  end: value.range_end === undefined ? '' : value.range_end,
});
const comparisonTabs = [
  ['delivery', '交期与未排'],
  ['differences', '方案差异'],
  ['resources', '资源占用'],
  ['process', '计算过程'],
  ['preparation', '准备与切换'],
];
const secondaryTabs = [
  ['metrics', '全部指标'],
  ['completion', '工序安排'],
];
// 后端甘特/明细定位用 batches、operations 命名页签，这里换成本页的交付与差异页签。
const tabAliases = { batches: 'delivery', operations: 'differences' };
// 明细面板所属的页签：工种切换在准备与切换页签下，其余面板各有同名页签（全部指标、工序安排是「更多结果」里的同名按钮）。
const panelTab = (panel) => (panel === 'changeovers' ? 'preparation' : panel);
function CandidateBasis({ candidate, definitions, onCompletion, onProcess, disabled }) {
  return (
    <details className="rd-candidate-basis">
      <summary aria-label={candidate.label + '指标依据'}>指标依据</summary>
      <div>
        <Button
          className="btn link"
          aria-label={candidate.label + '批次工序安排'}
          disabled={disabled}
          onClick={() => onCompletion(candidate)}
        >
          查看批次工序安排
        </Button>
        <Button
          className="btn link"
          aria-label={candidate.label + '优化过程'}
          disabled={disabled}
          onClick={() => onProcess(candidate)}
        >
          优化过程
        </Button>
        {definitions.map((definition) => (
          <div key={definition.key}>
            <strong>{definition.label}</strong>
            <Metric
              metric={candidate.metrics[definition.key]}
              definition={definition}
              delta={candidate.deltas[definition.key]}
            />
          </div>
        ))}
      </div>
    </details>
  );
}
function Coverage({ candidate }) {
  const { schedulable, delivery } = candidate.coverage;
  const missing = WorkbenchTerms.missing_arrangements(schedulable.missing_count, schedulable.deferred_count);
  const closedOut = delivery.closed_out_batch_count;
  const schedulableBatches = delivery.batch_count - closedOut;
  return (
    <div className="rd-coverage">
      <span>
        已安排{' '}
        <strong>
          {countText(schedulable.scheduled_count)} / {countText(schedulable.expected_count)}
        </strong>{' '}
        道
      </span>
      {missing && <span>{missing}</span>}
      <span>
        工序已排齐{' '}
        <strong>
          {countText(delivery.complete_batch_count)} / {countText(schedulableBatches)}
        </strong>{' '}
        批
      </span>
      {closedOut > 0 && (
        <span>
          已结案退出 <strong>{countText(closedOut)}</strong> 批
        </span>
      )}
    </div>
  );
}
function RunCoverage({ data }) {
  return data.candidates.length ? (
    <span className="rd-run-coverage">共保存 {countText(data.candidates.length)} 个候选方案</span>
  ) : null;
}
function CandidateTable({ data, selectedRef, referenceRef, comparisonMode, onSelect, busy }) {
  const activeMode = comparisonMode || data.scope.comparison_mode;
  const weighted = data.selection_basis.primary_objective === 'min_weighted_tardiness';
  const definitions = (
    weighted
      ? ['weighted_tardiness_hours', 'overdue_count', 'total_tardiness_hours']
      : ['overdue_count', 'total_tardiness_hours']
  ).map((key) => data.metric_definitions.find((row) => row.key === key));
  const strategyCards = data.selection_basis.strategy_cards;
  const insertOnly = strategyCards && strategyCards.insert_only;
  const insertOnlyUnavailable = Boolean(insertOnly && insertOnly.available === false);
  const visibleSlots = data.candidates.length + (insertOnlyUnavailable ? 1 : 0);
  const rushCard = strategyCards && strategyCards.rush_minimal_shift;
  const globalCard = strategyCards && strategyCards.global_reoptimize;
  return (
    <div className="rd-candidate-grid" data-strategy-slots={visibleSlots} aria-label="本次全部候选方案">
      {insertOnlyUnavailable && (
        <section
          className="rd-candidate-card rd-candidate-unavailable"
          data-strategy-insert-only-unavailable
          aria-label="A 方案不可行说明"
        >
          <div className="rd-candidate-choice-heading">
            <strong>{WorkbenchTerms.strategy_roles.insert_only}</strong>
            <span className="rd-badge rd-unavailable">不可行</span>
          </div>
          <p className="rd-strategy-reason">{insertOnly.reason}</p>
          {insertOnly.conflicts.length > 0 && (
            <details className="rd-card-disclosure">
              <summary>{'共 ' + countText(insertOnly.conflicts.length) + ' 道原正式计划工序原安排冲突'}</summary>
              <ul className="rd-strategy-conflicts" aria-label="原计划不动冲突工序">
                {insertOnly.conflicts.map((item) => (
                  <li key={item.operation_ref} data-insert-only-conflict={item.operation_ref}>
                    {item.batch_id + ' · ' + item.operation_code + '：' + item.message}
                  </li>
                ))}
              </ul>
            </details>
          )}
        </section>
      )}
      {data.candidates.map((candidate) => {
        const { schedulable } = candidate.coverage,
          missing = WorkbenchTerms.missing_arrangements(schedulable.missing_count, schedulable.deferred_count);
        const cardMetrics = definitions.map((definition) => {
          const metric = candidate.metrics[definition.key];
          return { definition, metric, coverage: metricCoverage(metric, definition) };
        });
        const pending = [
          ...new Set(
            cardMetrics
              .filter(({ metric }) => metric.value === null && metric.state !== 'not_applicable')
              .map(({ coverage }) => coverage.pending),
          ),
        ].join('；');
        const fixed = activeMode === 'candidates' && candidate.candidate_ref === referenceRef,
          recommended = candidate.selection_role.includes('recommended');
        const showRecommendedBadge = recommended && !candidate.label.includes('（推荐）');
        const reusedLabel =
          candidate.strategy_role === 'global_reoptimize' && globalCard && globalCard.reused_label
            ? globalCard.reused_label
            : candidate.strategy_role === 'rush_minimal_shift' &&
                rushCard &&
                rushCard.reused_from_role === 'insert_only'
              ? '沿用见缝插针方案'
              : null;
        const rushSummary = [],
          rushDetails = [];
        if (candidate.strategy_role === 'rush_minimal_shift' && rushCard) {
          const { overdueIds, unknownIds } = RunDecisionRecommendation.splitRushUnmet(rushCard);
          if (overdueIds.length > 0) {
            rushSummary.push('仍有 ' + countText(overdueIds.length) + ' 批急单超期');
            rushDetails.push({ key: 'overdue', label: '仍有急单超期', ids: overdueIds });
          }
          if (unknownIds.length > 0) {
            rushSummary.push(countText(unknownIds.length) + ' 批急单交付待确认');
            rushDetails.push({ key: 'unknown', label: '急单交付待确认', ids: unknownIds });
          }
        }
        const rushDetailCount = rushDetails.reduce((sum, group) => sum + group.ids.length, 0);
        const title = candidate.strategy_role
          ? candidate.label
          : candidate.representative_objectives.length
            ? candidate.representative_objectives.map(G.objectiveLabel).join(' · ')
            : candidate.label;
        const knownPending = cardMetrics.some(
          ({ metric }) => metric.value === null && metric.known_count > 0 && metric.unknown_count > 0,
        );
        const completion =
          '已排 ' +
          countText(schedulable.scheduled_count) +
          ' / ' +
          countText(schedulable.expected_count) +
          ' 道' +
          (missing ? ' · ' + missing : '') +
          (pending ? ' · ' + (knownPending ? '另有 ' : '') + pending : '');
        return (
          <section
            className="rd-candidate-card"
            key={candidate.candidate_ref}
            data-decision-candidate={candidate.candidate_ref}
            data-strategy-role={candidate.strategy_role || undefined}
            data-selected={candidate.candidate_ref === selectedRef || undefined}
          >
            <Button
              className="rd-candidate-choice"
              aria-label={'查看' + candidate.label}
              aria-pressed={candidate.candidate_ref === selectedRef}
              disabled={busy}
              onClick={() => onSelect(candidate)}
            >
              <span className="rd-candidate-choice-heading">
                <strong>{title}</strong>
                {(fixed || showRecommendedBadge || reusedLabel) && (
                  <span className="rd-candidate-identities">
                    {fixed && <span className="rd-badge rd-reference">对照</span>}
                    {showRecommendedBadge && <span className="rd-badge rd-recommended">推荐</span>}
                    {reusedLabel && (
                      <span className="rd-badge rd-reused" data-strategy-reused>
                        {reusedLabel}
                      </span>
                    )}
                  </span>
                )}
              </span>
              <span className="rd-candidate-card-metrics">
                {cardMetrics.map(({ definition, metric, coverage }) => {
                  const known = metric.value === null && metric.known_count > 0 && metric.known_subtotal !== null;
                  const label = known
                    ? definition.key === 'overdue_count'
                      ? '已知超期'
                      : definition.key === 'weighted_tardiness_hours'
                        ? '已知加权拖期'
                        : '已知总拖期'
                    : definition.label;
                  const value = known ? metric.known_subtotal : metric.value;
                  return (
                    <span key={definition.key} data-card-metric={definition.key}>
                      <span className="rd-candidate-metric-label">{label}</span>
                      <span className="rd-card-metric-value" data-metric-state={metric.state}>
                        <strong
                          title={
                            coverage.title + '；保存小计 ' + (coverage.subtotal === null ? '未记录' : coverage.subtotal)
                          }
                        >
                          {value === null ? (
                            metric.state === 'not_applicable' ? (
                              '不适用'
                            ) : (
                              '未知'
                            )
                          ) : (
                            <>
                              {formatMetricNumber(value, definition)}
                              <span className="rd-card-unit">{definition.unit}</span>
                            </>
                          )}
                        </strong>
                      </span>
                      {weighted && definition.key === 'weighted_tardiness_hours' && (
                        <small className="rd-weighted-basis">
                          按计算时保存的批次优先级加权 · 已知 {countText(metric.known_count)} /{' '}
                          {countText(metric.total_count)} 批
                          {metric.unknown_count > 0 && ' · ' + countText(metric.unknown_count) + ' 批待确认'}
                        </small>
                      )}
                    </span>
                  );
                })}
              </span>
              {rushSummary.length > 0 && (
                <span className="rd-strategy-note" data-unmet-rush>
                  {rushSummary.join('；')}
                </span>
              )}
              <span className="rd-card-completion">{completion}</span>
            </Button>
            {rushDetails.length > 0 && (
              <details className="rd-card-disclosure" data-unmet-rush-details>
                <summary>查看涉及急单编号（{countText(rushDetailCount)} 批）</summary>
                <div className="rd-strategy-rush-list">
                  {rushDetails.map((group) => (
                    <div key={group.key}>{group.label + '：' + group.ids.join('、')}</div>
                  ))}
                </div>
              </details>
            )}
          </section>
        );
      })}
    </div>
  );
}
// disabled：完整读取或方案对比读取进行中，事实是上一次的展示值，跳转按钮保留位置但不可点。
function CandidateFacts({ data, candidate, onCompletion, onProcess, disabled }) {
  return candidate ? (
    <section className="rd-candidate-facts" aria-label="当前候选的完整保存依据">
      <h3>{candidate.label} · 保存依据</h3>
      <p>
        {candidate.selection_role
          .map((role) => (role === 'recommended' ? '计算时推荐' : G.objectiveLabel(role) + '代表方案'))
          .join(' · ')}
      </p>
      <C.GenerationMetadata value={candidate} runRef={data.run.run_ref} />
      <Coverage candidate={candidate} />
      {candidate.representative_objectives.map((name) => (
        <div key={name} className="rd-saved-score-scope">
          <strong>{G.objectiveLabel(name)}的保存评价范围</strong>
          <C.ScoringScope value={candidate.evaluations[name].scoring_scope} />
        </div>
      ))}
      <CandidateBasis
        candidate={candidate}
        definitions={data.metric_definitions}
        onCompletion={onCompletion}
        onProcess={onProcess}
        disabled={disabled}
      />
    </section>
  ) : null;
}
function MetricTableBody({ definitions, candidates, selectedRef }) {
  return (
    <tbody>
      {definitions.map((definition, index) => (
        <tr
          key={definition.key}
          data-metric-key={definition.key}
          className={index === 0 || definitions[index - 1].group !== definition.group ? 'rd-group-start' : ''}
        >
          <th scope="row" className="wb-col-key">
            <strong>{definition.label}</strong>
            <details>
              <summary>指标说明</summary>
              <small>
                {groups[definition.group]} · {metricSources[definition.source]}
              </small>
              <small>{WorkbenchTerms.metric_scopes[definition.scope]}</small>
            </details>
          </th>
          {candidates.map((candidate) => (
            <td key={candidate.candidate_ref} data-selected={candidate.candidate_ref === selectedRef || undefined}>
              <Metric
                metric={candidate.metrics[definition.key]}
                definition={definition}
                delta={candidate.deltas[definition.key]}
              />
            </td>
          ))}
        </tr>
      ))}
    </tbody>
  );
}
// 指标名列按表框标准左固定（data-sticky-actions + wb-col-key）：候选多时横滚仍看得到指标名，中区不够读时壳层释放固定。
function Details({ data, selectedRef }) {
  const coreDefs = data.metric_definitions.filter((definition) => definition.common);
  const moreDefs = data.metric_definitions.filter((definition) => !definition.common);
  const head = (
    <thead>
      <tr>
        <th scope="col" className="wb-col-key">
          指标
        </th>
        {data.candidates.map((candidate) => (
          <th
            scope="col"
            key={candidate.candidate_ref}
            data-selected={candidate.candidate_ref === selectedRef || undefined}
          >
            {candidate.label}
            {candidate.selection_role.includes('recommended') && <small>计算时推荐</small>}
            {candidate.candidate_ref === data.scope.reference.candidate_ref && <small>对比基准</small>}
          </th>
        ))}
      </tr>
    </thead>
  );
  return (
    <section aria-label="全部候选详细指标比较" className="rd-details">
      <div className="rc-heading">
        <h3>详细比较</h3>
        <span className="rc-muted">差值 = 各方案 − 对比基准</span>
      </div>
      <div className="rc-table wb-table-frame" data-sticky-head data-sticky-actions>
        <table className="wb-table rd-metric-table" aria-label="全部候选核心指标比较">
          <caption className="wb-visually-hidden">同次全部候选的核心决策指标</caption>
          {head}
          <MetricTableBody definitions={coreDefs} candidates={data.candidates} selectedRef={selectedRef} />
        </table>
      </div>
      {moreDefs.length > 0 && (
        <details className="rd-more-metrics" data-rd-more-metrics>
          <summary>更多指标 · {moreDefs.length} 项</summary>
          <div className="rc-table wb-table-frame" data-sticky-head data-sticky-actions>
            <table className="wb-table rd-metric-table" aria-label="全部候选更多指标比较">
              <caption className="wb-visually-hidden">同次全部候选的补充细项指标</caption>
              {head}
              <MetricTableBody definitions={moreDefs} candidates={data.candidates} selectedRef={selectedRef} />
            </table>
          </div>
        </details>
      )}
    </section>
  );
}
function PartialReasonBanner({ candidate, onAdjustEndDate, disabled }) {
  if (!candidate || candidate.status !== 'partial') return null;
  const summary = candidate.unplanned_reason_summary;
  if (!summary.items.length) return null;
  return (
    <div className="rc-notice rd-partial-banner" role="status" data-partial-reason-banner>
      <div>
        <strong>{candidate.label} 有工序未排齐：</strong>
        {summary.items.map((item, idx) => (
          <span key={item.code} data-unplanned-reason={item.code}>
            {idx > 0 ? '；' : ''}
            {item.label}（{countText(item.operation_count)} 道）
          </span>
        ))}
      </div>
      {summary.has_window_truncation && (
        <Button
          icon="calendar-days"
          className="mini primary"
          data-adjust-end-date
          disabled={disabled}
          onClick={onAdjustEndDate}
        >
          调整结束日期重新排产
        </Button>
      )}
    </div>
  );
}
// parentBusy：方案对比首屏读取进行中；刷新与顶栏刷新同一个 reload，读取期间一并锁住。
function FullReadStatus({ read, parentBusy, paused, onCancel, onReload }) {
  return (
    <>
      <div className="rc-tools">
        <Button
          icon="refresh-cw"
          aria-label="刷新全部方案指标"
          disabled={parentBusy || read.loading}
          onClick={onReload}
        />
        {read.loading && (
          <>
            <span role="status">正在读取全部方案指标。</span>
            <Button icon="x" onClick={onCancel}>
              取消读取
            </Button>
          </>
        )}
      </div>
      <C.ErrorBox error={read.error} />
      {paused && (
        <p className="rc-muted" role="status">
          全部方案指标读取已取消，点击刷新继续。
        </p>
      )}
    </>
  );
}
// 方案对比页状态总带本次 run_ref；返回链接指回它时，候选甘特显示「返回方案对比」，方案对比显示「返回原比较」。
function comparisonReturn(context) {
  const back = context.return_to;
  return back !== undefined &&
    back.view === 'analysis' &&
    back.context !== undefined &&
    back.context.run_ref !== undefined
    ? back
    : null;
}
function comparisonContext(data, original = {}) {
  const value = {
    ...original,
    run_ref: data.run.run_ref,
    candidate_ref: data.scope.selected_candidate_ref,
    comparison_mode: data.scope.comparison_mode,
    resource_view: data.scope.resource_view,
  };
  delete value.batch_ref;
  delete value.selected_row_ref;
  delete value.selected_segment_index;
  ['reference_candidate_ref', 'range_start', 'range_end'].forEach((key) => delete value[key]);
  if (data.scope.comparison_mode === 'candidates' && data.scope.reference_state === 'available')
    value.reference_candidate_ref = data.scope.reference.candidate_ref;
  if (data.scope.range_start && data.scope.range_end) {
    value.range_start = data.scope.range_start;
    value.range_end = data.scope.range_end;
  }
  for (const key of Object.keys(value)) if (value[key] === undefined) delete value[key];
  return value;
}
// 分区明细条件去掉快照票：票 15 分钟就过期，只留在页内内存的 detailQueries 里给同票翻页用。
function withoutTicket(key, value) {
  const next = { ...value };
  delete next.snapshot_ref;
  if (key === 'resources') delete next.day_snapshot_ref;
  return next;
}
// 页面记忆（历史条目、侧栏记忆与返回链）里的明细条件：保留页码、筛选和排序，不存快照票，隔一阵或重启后回来按最新结果读同一页。
function rememberedDetailQueries(values) {
  return Object.fromEntries(Object.entries(values).map(([key, value]) => [key, withoutTicket(key, value)]));
}
// 比较条件变了或刷新后，明细条件去票回第 1 页（换对照还清掉依赖旧对照的资源与设备筛选）。
function freshLeaf(key, value, resetComparisonResources = false) {
  const next = withoutTicket(key, value);
  next.page = 1;
  if (key === 'resources') {
    next.heatmap_page = 1;
    next.day_page = 1;
  }
  if (resetComparisonResources) {
    if (key === 'difference-chain') delete next.resource_ref;
    if (key === 'preparation' || key === 'changeovers') delete next.machine_ref;
  }
  return next;
}
function freshDetailQueries(values, resetComparisonResources = false) {
  return Object.fromEntries(
    Object.entries(values).map(([key, value]) => [key, freshLeaf(key, value, resetComparisonResources)]),
  );
}
// 对照下拉归因直接消费后端概览传入的 reference_attributions[refKey]。
function referenceOptionSuffix(data, refKey) {
  const kind = data.reference_attributions[refKey];
  return kind ? '（' + WorkbenchTerms.plan_impact_attributions[kind] + '）' : '';
}
// busy：同一比较主体的读取进行中，摘要是上一次结果的展示值。
function DifferenceSummary({ data, busy }) {
  const summary = data.difference_summary;
  if (summary.items.every((item) => item.value === 0)) return null;
  // 没有差值时主值按共同状态词表写；卡片内不重复打印状态词，各卡非空 reason.message 去重后集中展示一次；展开明细的两侧各读自己的覆盖状态。
  const sideMissing = (state) => (state === 'not_applicable' ? WorkbenchTerms.delta_states.not_applicable : '待确认');
  const mainMissing = (state) => WorkbenchTerms.delta_states[state];
  const numeric = (item) =>
    item.value === null
      ? mainMissing(item.state)
      : WorkbenchFormat.signedDelta(item.value, { digits: item.precision, trim: true, compact: true });
  const sharedReasons = [...new Set(summary.items.map((item) => item.reason && item.reason.message).filter(Boolean))];
  return (
    <div className="rd-difference-summary" aria-label="所选方案相对对比基准的三项变化" aria-busy={busy || undefined}>
      {summary.items.map((item) => {
        const mainText = numeric(item);
        const directionText = deltaDirectionText(item);
        const subText = item.value !== null ? directionText : directionText !== mainText ? directionText : null;
        const title = item.value !== null ? String(item.value) : mainMissing(item.state);
        return (
          <div key={item.key} data-summary-metric={item.key} className={'rd-summary-metric rd-' + item.direction}>
            <span>{item.label}</span>
            <strong title={title}>
              {mainText}
              <small>{item.value === null ? '' : item.unit}</small>
            </strong>
            {subText && <span>{subText}</span>}
            <details>
              <summary>数值与范围</summary>
              <small>{WorkbenchTerms.metric_scopes[item.scope]}</small>
              <small>
                对比基准{' '}
                {item.reference_value === null
                  ? sideMissing(item.reference_coverage.state)
                  : formatMetricValue(item.reference_value, item)}{' '}
                → 所选方案{' '}
                {item.selected_value === null
                  ? sideMissing(item.selected_coverage.state)
                  : formatMetricValue(item.selected_value, item)}
              </small>
              {[
                ['reference_coverage', '对比基准'],
                ['selected_coverage', '所选方案'],
              ].map(([key, label]) => (
                <small key={key}>
                  {label}：已知 {countText(item[key].known_count)} / {countText(item[key].total_count)}；待确认{' '}
                  {countText(item[key].unknown_count)}
                  {item[key].known_subtotal !== null &&
                    '；保存小计 ' + formatMetricValue(item[key].known_subtotal, item)}
                </small>
              ))}
            </details>
          </div>
        );
      })}
      {sharedReasons.length > 0 && (
        <div className="rd-difference-summary-reasons">
          {sharedReasons.map((message) => (
            <small key={message}>{message}</small>
          ))}
        </div>
      )}
    </div>
  );
}
function Workspace({
  initialContext,
  onNavigate,
  renderAdoption,
  renderTrial,
  navigation,
  runHistoryReturn,
  headerTitle = '方案对比',
  runStatus,
  runTiming,
}) {
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const [runRef, setRunRef] = React.useState(initialContext.run_ref === undefined ? null : initialContext.run_ref),
    [query, setQuery] = React.useState(() => {
      const value = {
        resource_view: initialContext.resource_view === 'full_candidate' ? 'full_candidate' : 'selected_batches',
      };
      if (initialContext.comparison_mode === 'admission_official' || initialContext.comparison_mode === 'candidates')
        value.comparison_mode = initialContext.comparison_mode;
      else if (initialContext.reference_candidate_ref) value.comparison_mode = 'candidates';
      [
        'range_start',
        'range_end',
        ...(value.comparison_mode !== 'admission_official' ? ['reference_candidate_ref'] : []),
      ].forEach((key) => {
        if (initialContext[key]) value[key] = initialContext[key];
      });
      if (initialContext.candidate_ref) value.selected_candidate_ref = initialContext.candidate_ref;
      return value;
    });
  const [revision, refresh] = React.useReducer((value) => value + 1, 0),
    [rangeOpen, setRangeOpen] = React.useState(false),
    [range, setRange] = React.useState(() => rangeDraft(query));
  const [rangeError, setRangeError] = React.useState(null),
    [historyOpen, setHistoryOpen] = React.useState(false);
  const [sourceOpen, setSourceOpen] = React.useState(false),
    [fullPaused, setFullPaused] = React.useState(false);
  const [pinBusy, setPinBusy] = React.useState(false),
    [pinError, setPinError] = React.useState(null);
  const [pinNotice, setPinNotice] = React.useState(null),
    [pinRevision, bumpPinRevision] = React.useReducer((value) => value + 1, 0);
  const [pinCache, setPinCache] = React.useState(() => ({ gen: pinRevision, entries: new Map(), errors: new Set() }));
  const pinInFlightRef = React.useRef({ gen: pinRevision, refs: new Set(), controllers: new Set() });
  const [panePinRefs, setPanePinRefs] = React.useState(() => ({
    delivery: { gen: -1, refs: [] },
    differences: { gen: -1, refs: [] },
  }));
  const [adoptionLocked, setAdoptionLocked] = React.useState(false),
    adoptionLockedRef = React.useRef(false);
  function handleAdoptionLock(locked) {
    adoptionLockedRef.current = locked;
    setAdoptionLocked(locked);
  }
  const pinKey = useIntentKey('decision-pin'),
    pinRunningRef = React.useRef(false);
  const pinExpired = pinKey.replayExpired();
  const pinLocked = pinBusy || pinKey.unconfirmed;
  const pinActionLocked = pinLocked || adoptionLocked;
  WorkbenchGuards.useDirtyGuard({
    dirty: pinLocked,
    message: pinExpired
      ? '上次批次钉死操作尚未确认且已超过 24 小时，离开前请先刷新核对或放弃本次未确认操作。'
      : '上次批次钉死操作结果尚未确认，离开前请先重试核对或放弃本次重试。',
  });
  const aliveRef = React.useRef(true);
  React.useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);
  const workspaceRef = React.useRef(null),
    rangeReturnFocus = React.useRef(null),
    referenceChoice = React.useRef(null),
    focusOwner = React.useRef(null);
  const initialDetails = initialContext.detail_queries === undefined ? {} : initialContext.detail_queries;
  const [tab, updateTab] = React.useState(() => {
    const requested = tabAliases[initialContext.comparison_tab] || initialContext.comparison_tab;
    return [...comparisonTabs, ...secondaryTabs, ['changeovers']].some((row) => row[0] === requested)
      ? requested
      : 'delivery';
  });
  const [visitedPanels, setVisitedPanels] = React.useState(() => [tab]);
  // 页签只由用户切换（页签按钮与方向键、「更多结果」、依据入口）：换了页签就解开回看或钻取进入时锁住的侧栏记忆。
  function chooseTab(value) {
    if (value !== tab) unlockSidebar();
    updateTab(value);
    setVisitedPanels((current) => (current.includes(value) ? current : [...current, value]));
  }
  const [selectedBatchRef, setSelectedBatchRef] = React.useState(
    initialContext.selected_batch_ref !== undefined
      ? initialContext.selected_batch_ref
      : initialContext.batch_ref !== undefined
        ? initialContext.batch_ref
        : null,
  );
  const [resolvedAnchor, setResolvedAnchor] = React.useState(null);
  const pendingClosedOutRef = React.useRef(null);
  const [pairSummary, setPairSummary] = React.useState(null);
  const [detailQueries, setDetailQueries] = React.useState(() => {
    const initial = initialDetails,
      resources = {
        ...(initialContext.resource_kind ? { resource_kind: initialContext.resource_kind } : {}),
        ...(initialContext.resource_ref ? { resource_ref: initialContext.resource_ref } : {}),
        ...initial.resources,
      };
    const machine =
      initialContext.resource_kind === 'machine' && initialContext.resource_ref
        ? { machine_ref: initialContext.resource_ref }
        : {};
    return {
      ...initial,
      ...(Object.keys(resources).length ? { resources } : {}),
      ...(Object.keys(machine).length
        ? { preparation: { ...machine, ...initial.preparation }, changeovers: { ...machine, ...initial.changeovers } }
        : {}),
    };
  });
  // 同一比较主体换条件（刷新、换时间窗、换统计对象）的交接：记下发起时屏上的首屏（from）和明细当时用的条件（details），见 handingOff。
  const [handoff, setHandoff] = React.useState(null);
  const canLookup = !runRef && ref48(initialContext.candidate_ref);
  const lookup = useQuery(
    (signal) => A.identity(initialContext.candidate_ref, signal),
    [initialContext.candidate_ref],
    {
      enabled: canLookup,
    },
  );
  React.useEffect(() => {
    if (lookup.result) setRunRef(lookup.result.data.run_ref);
  }, [lookup.result]);
  // 父请求（资源页签顺带读资源结果）按 detailQueries 发出：刷新时它已是去票回第 1 页的新条件。
  const read = useQuery(
    (signal) =>
      tab === 'resources'
        ? D.resourceWorkspace(
            runRef,
            query,
            detailQueries.resources === undefined ? {} : detailQueries.resources,
            signal,
          )
        : D.decisionSummary(runRef, query, signal),
    [runRef, query, revision],
    { enabled: ref48(runRef), keep: runRef },
  );
  // result、data、selected 是展示值（read.shown）：换候选、对照、时间窗或刷新的读取进行中继续显示上一次结果，免得整页闪空。
  // 跳转、导出、新读取和新发起的采用只认当前读取的结果 liveData / liveSelected：read.result 在读取身份一变时就是 null，新结果到了才有值，
  // 有值时它就是 read.shown，直接沿用同一次查找。
  const result = read.shown,
    data = result && result.data,
    selected = data && data.candidates.find((row) => row.candidate_ref === data.scope.selected_candidate_ref);
  const liveData = read.result && data,
    liveSelected = read.result && selected;
  // 交给各明细：为真时明细拿到的 result 只是过渡展示值，明细不发起新读取，导出、翻页沿用快照和定位甘特都不可用。
  const stale = !liveData;
  const intendedSelectedRef =
    query.selected_candidate_ref !== undefined
      ? query.selected_candidate_ref
      : data
        ? data.scope.selected_candidate_ref
        : null;
  const intendedComparisonMode =
    query.comparison_mode !== undefined ? query.comparison_mode : data ? data.scope.comparison_mode : undefined;
  const shownReferenceRef =
    data && data.scope.comparison_mode === 'candidates' && data.scope.reference_state === 'available'
      ? data.scope.reference.candidate_ref
      : null;
  const intendedReferenceRef =
    intendedComparisonMode === 'admission_official'
      ? null
      : query.reference_candidate_ref !== undefined
        ? query.reference_candidate_ref
        : shownReferenceRef;
  // 比较主体是当前查看的候选和比较基准。换候选、换对照或比较方式的读取进行中，屏上结果属于上一个主体：
  // 交接作废、明细条件去票回第 1 页，差异摘要、方案差异面板与交期五档汇总条随之撤下，不把上一个主体的差异挂在新选择名下；
  // 同一主体的读取进行中（刷新、换时间窗或统计对象）它们照常显示上一次结果并标忙，依赖当前结果的动作仍由 stale 锁住。
  const subjectSwitching =
    stale &&
    Boolean(data) &&
    (intendedSelectedRef !== data.scope.selected_candidate_ref ||
      intendedComparisonMode !== data.scope.comparison_mode ||
      intendedReferenceRef !== shownReferenceRef);
  // 同一比较主体的新首屏还没到：已挂载的明细继续拿交接时屏上的首屏（result）和当时用的条件，读取身份不变、照常显示已读结果；
  // 新首屏落定的那一帧一并换成新首屏与去票回第 1 页的 detailQueries，各明细只按新票读一次。换了比较主体或新首屏已到（result 换了），交接即作废。
  const handingOff = stale && !subjectSwitching && handoff !== null && handoff.from === result;
  const shownDetails = handingOff ? handoff.details : detailQueries;
  // 各明细分区的查询条件按需出现；还没打开过的分区按空条件读取。
  const leafQuery = (key) => (shownDetails[key] === undefined ? {} : shownDetails[key]);
  // 完整读取与各明细同一套交接规则：读取身份绑展示中的首屏（范围与快照票 result.meta.snapshot_ref）和比较主体，
  // 同一主体刷新、换时间窗或统计对象时父读取进行中身份不变、已读完整结果原样保留，新首屏到了换新票再读，读取进行中经 keep 继续显示上一次完整结果；
  // 换候选、对照或比较方式（比较主体变了）同一渲染即清空，不把旧主体的完整结果混进新比较。
  const fullQuery = data && {
    comparison_mode: data.scope.comparison_mode,
    resource_view: data.scope.resource_view,
    selected_candidate_ref: data.scope.selected_candidate_ref,
    range_start: data.scope.range_start,
    range_end: data.scope.range_end,
    snapshot_ref: result.meta.snapshot_ref,
    ...(data.scope.comparison_mode === 'candidates'
      ? { reference_candidate_ref: data.scope.reference.candidate_ref }
      : {}),
  };
  const subjectKey = JSON.stringify([intendedSelectedRef, intendedComparisonMode, intendedReferenceRef]);
  const fullRead = useQuery(
    (signal) => D.decision(runRef, fullQuery, signal),
    [runRef, subjectKey, JSON.stringify(fullQuery)],
    { enabled: !!liveData && (tab === 'metrics' || sourceOpen) && !fullPaused, keep: subjectKey },
  );
  const fullData = fullRead.shown && fullRead.shown.data,
    fullSelected =
      fullData && fullData.candidates.find((row) => row.candidate_ref === data.scope.selected_candidate_ref);
  const fullLocked = stale || !fullRead.result;
  React.useLayoutEffect(() => {
    const root = workspaceRef.current;
    if (!root) return undefined;
    // focusOwner 记工作区里最后获得焦点的元素，焦点移到工作区外或用户主动点击其他区域就清空。focusin 落到 body 是控件暂置 disabled 让焦点丢了、不是主动移走：不改写 focusOwner，也不取消时间窗回焦。
    const moved = (event) => {
      if (event.type === 'focusin') {
        if (event.target === root.ownerDocument.body) return;
        focusOwner.current = root.contains(event.target) ? event.target : null;
      } else if (
        event.type === 'pointerdown' &&
        focusOwner.current &&
        (!root.contains(event.target) || !focusOwner.current.contains(event.target))
      ) {
        focusOwner.current = null;
      }
      const intent = rangeReturnFocus.current;
      if (intent && event.target !== intent.entry) rangeReturnFocus.current = null;
    };
    root.ownerDocument.addEventListener('focusin', moved);
    root.ownerDocument.addEventListener('pointerdown', moved);
    return () => {
      root.ownerDocument.removeEventListener('focusin', moved);
      root.ownerDocument.removeEventListener('pointerdown', moved);
    };
  }, []);
  React.useEffect(() => {
    const intent = rangeReturnFocus.current;
    if (!intent) return;
    if (intent.tab !== tab || read.error) {
      rangeReturnFocus.current = null;
      return;
    }
    if (data && workspaceRef.current) {
      const entry = workspaceRef.current.querySelector('[data-resource-range-entry]');
      rangeReturnFocus.current = null;
      if (entry) entry.focus();
    }
  }, [data, read.error, tab]);
  const processQuery = leafQuery('process');
  // 采用记录同样绑展示中的首屏快照票：同一候选刷新时父读取进行中保留已读记录，新首屏到了再读；换候选同一渲染即清空。
  // 父读取进行中（stale）停用后 history.result 仍是上一次的记录，但返回上下文 back 只在 liveData 落定后才带当前页签、所选批次和明细筛选，
  // 所以「打开原计划」同时认 stale：父刷新期间锁住，免得跳走后返回丢掉当前页签。
  const history = useQuery(
    (signal) => A.adoptions(liveSelected.candidate_ref, signal),
    [intendedSelectedRef, result && result.meta.snapshot_ref],
    { enabled: !!liveSelected && historyOpen, keep: intendedSelectedRef },
  );
  const intendedSelected = data && data.candidates.find((row) => row.candidate_ref === intendedSelectedRef);
  const intendedSameCandidate = Boolean(
    data &&
      data.candidates.length > 0 &&
      intendedComparisonMode === 'candidates' &&
      intendedSelectedRef !== null &&
      intendedSelectedRef === intendedReferenceRef,
  );
  // 返回上下文只发布已确认范围（liveData），过渡态不把未确认切换与旧范围拼在一起。
  const remembered = liveData
    ? comparisonContext(liveData, {
        ...initialContext,
        comparison_tab: tab,
        ...(selectedBatchRef !== undefined ? { selected_batch_ref: selectedBatchRef } : {}),
        detail_queries: rememberedDetailQueries(detailQueries),
      })
    : initialContext;
  WorkbenchPageContext.useSnapshot(remembered, !!liveData);
  WorkbenchCaption.useCaption(
    data && selected
      ? {
          reference: runRef,
          label: '当前比较',
          name: selected.label,
          status: '同次候选 · ' + data.candidates.length + ' 项',
        }
      : null,
  );
  function resetDetailQueries(resetComparisonResources = false) {
    pendingClosedOutRef.current = null;
    setDetailQueries((values) => freshDetailQueries(values, resetComparisonResources));
    setFullPaused(false);
  }
  function choose(candidate) {
    if (pinLocked) return;
    const nextRef = candidate.candidate_ref;
    if (intendedSelectedRef === nextRef) return;
    unlockSidebar();
    setQuery((value) => ({ ...value, selected_candidate_ref: nextRef }));
    setRangeOpen(false);
    setRangeError(null);
    setHistoryOpen(false);
    resetDetailQueries();
  }
  // 换对照、比较方式与统计对象都是用户改了比较条件：解开侧栏锁。
  function reference(candidate) {
    unlockSidebar();
    setQuery((value) => ({
      ...value,
      comparison_mode: 'candidates',
      reference_candidate_ref: candidate.candidate_ref,
    }));
    resetDetailQueries(true);
  }
  function mode(value) {
    unlockSidebar();
    setQuery((current) => {
      const next = { ...current, comparison_mode: value };
      delete next.reference_candidate_ref;
      return next;
    });
    resetDetailQueries(true);
  }
  function resourceView(value) {
    unlockSidebar();
    handOff();
    setQuery((current) => ({ ...current, resource_view: value }));
    resetDetailQueries();
  }
  // 从本页打开的页面都以本页当前状态为返回链接；历史走势这类根返回入口沿返回链往上找。
  const back = { view: 'analysis', context: remembered },
    comparison = comparisonReturn(initialContext);
  function gantt() {
    const scope = liveData.scope;
    onNavigate('gantt', {
      run_ref: runRef,
      candidate_ref: liveSelected.candidate_ref,
      comparison_mode: scope.comparison_mode,
      resource_view: scope.resource_view,
      ...(scope.comparison_mode === 'candidates' ? { reference_candidate_ref: scope.reference.candidate_ref } : {}),
      ...(scope.range_start ? { range_start: scope.range_start, range_end: scope.range_end } : {}),
      return_to: back,
    });
  }
  // 定位甘特和依据跳转都带当前结果的范围；推荐说明和各明细在过渡展示期间不交出定位与依据链接（见 stale）。
  function drill(context) {
    const next = { resource_view: liveData.scope.resource_view, ...context, return_to: back };
    if (context.selected_row_ref || context.operation_ref) onNavigate('gantt', next, { locateBoard: true });
    else onNavigate('gantt', next);
  }
  function navigateDiagnosisTarget(target) {
    const ctx = target.context;
    if (target.view === 'gantt' && (ctx.run_ref || ctx.candidate_ref)) {
      drill(ctx);
      return;
    }
    onNavigate(target.view, { ...ctx, return_to: back }, target.locate_board ? { locateBoard: true } : undefined);
  }
  function support(target) {
    if (pinLocked) return;
    const context = target.drill,
      pane = tabAliases[context.comparison_tab] || context.comparison_tab;
    if (!pane) {
      drill(context);
      return;
    }
    // 带页签的目标都来自后端明细依据（detail_drill），恒带 detail_query；精确批次目标定位到该批，集合目标交 null 由目标页自选首行。
    const targetBatch = context.batch_ref || context.detail_query.batch_ref || null;
    const detail =
      pane === 'differences' && context.comparison_tab === 'operations'
        ? {
            batch_ref: targetBatch,
            change_kind: 'changed',
            delivery_filter: 'all',
            sort: 'current_priority',
            order: 'asc',
            page: 1,
          }
        : { ...context.detail_query, page: 1 };
    onNavigate('analysis', {
      ...comparisonContext(liveData),
      ...context,
      comparison_tab: pane,
      selected_batch_ref: targetBatch,
      detail_queries: {
        ...freshDetailQueries(detailQueries),
        [pane]: detail,
        ...(context.comparison_tab === 'operations'
          ? { 'difference-chain': { ...context.detail_query, page: 1 } }
          : {}),
      },
      return_to: back,
    });
  }
  // 明细面板的身份：当前查看的候选和比较基准（同次候选按候选编号，正式计划按基线编号）；任一变了，面板整块重建。
  const panelIdentity =
    data &&
    [
      data.scope.selected_candidate_ref,
      data.scope.comparison_mode,
      data.scope.comparison_mode === 'candidates'
        ? data.scope.reference.candidate_ref
        : data.scope.reference.baseline_ref,
    ].join(':');
  const anchorWindowKey = data && [data.scope.resource_view, data.scope.range_start, data.scope.range_end].join('|');
  const currentAnchor =
    resolvedAnchor &&
    panelIdentity &&
    resolvedAnchor.identity === panelIdentity &&
    resolvedAnchor.batch.batch_ref === selectedBatchRef
      ? resolvedAnchor
      : null;
  const currentAnchorBatch = currentAnchor ? currentAnchor.batch : null;
  const anchorWindowMatch = Boolean(currentAnchor && currentAnchor.windowKey === anchorWindowKey);
  const currentPairSummary =
    pairSummary && panelIdentity && pairSummary.identity === panelIdentity ? pairSummary.summary : null;
  function selectBatch(batchRow) {
    if (stale) return;
    pendingClosedOutRef.current = null;
    if (batchRow === null) {
      setSelectedBatchRef(null);
      setResolvedAnchor(null);
      return;
    }
    setSelectedBatchRef(batchRow.batch_ref);
    setResolvedAnchor({ identity: panelIdentity, windowKey: anchorWindowKey, batch: batchRow });
  }
  function hydrateBatch(batchRow) {
    if (stale) return;
    setResolvedAnchor({ identity: panelIdentity, windowKey: anchorWindowKey, batch: batchRow });
  }
  const closedOutIntent = {
    arm: (snapshotRef, queryKey) => {
      if (stale) return;
      pendingClosedOutRef.current = { identity: panelIdentity, snapshotRef, queryKey };
    },
    cancel: () => {
      pendingClosedOutRef.current = null;
    },
    consume: (snapshotRef, queryKey, items) => {
      const intent = pendingClosedOutRef.current;
      if (!intent) return false;
      pendingClosedOutRef.current = null;
      if (
        stale ||
        intent.identity !== panelIdentity ||
        intent.snapshotRef !== snapshotRef ||
        intent.queryKey !== queryKey
      )
        return false;
      const closedRow = items.find((row) => row.after.delivery_source === 'closed_out_actual');
      if (!closedRow) return false;
      setSelectedBatchRef(closedRow.batch_ref);
      setResolvedAnchor({ identity: panelIdentity, windowKey: anchorWindowKey, batch: closedRow });
      setDetailQueries((queries) => ({
        ...queries,
        'difference-chain': {
          ...queries['difference-chain'],
          batch_ref: closedRow.batch_ref,
          resource_ref: undefined,
          change_kind: 'all',
          page: 1,
          snapshot_ref: undefined,
        },
      }));
      return true;
    },
  };
  function resolvePairSummary(summary) {
    if (!liveData) return;
    setPairSummary((current) =>
      current && current.identity === panelIdentity && current.summary === summary
        ? current
        : { identity: panelIdentity, summary },
    );
  }
  // 明细改自己的条件：交接期间屏上按改后的条件显示，请求侧照刷新规则去票回第 1 页，新首屏到了再按它读。
  function leafChange(key, value) {
    if (handingOff) setHandoff((current) => ({ ...current, details: { ...current.details, [key]: value } }));
    setDetailQueries((queries) => ({ ...queries, [key]: handingOff ? freshLeaf(key, value) : value }));
  }
  function chainQuery(section, value) {
    leafChange(section === 'differences' ? 'difference-chain' : 'delivery-chain', value);
  }
  const completionQuery = leafQuery('completion-batches');
  // 依据入口带着候选、明细条件和页签打开工序安排或优化过程：都是用户改了比较条件。
  function openCompletion(candidate, filter) {
    unlockSidebar();
    choose(candidate);
    setDetailQueries((queries) => {
      const next = { ...queries['completion-batches'] };
      if (filter && filter !== next.completion_filter) {
        next.completion_filter = filter;
        next.page = 1;
        delete next.snapshot_ref;
      }
      return { ...queries, 'completion-batches': next };
    });
    chooseTab('completion');
  }
  function openProcess(candidate) {
    unlockSidebar();
    setDetailQueries((queries) => {
      const next = { ...queries.process, page: 1, process_candidate_ref: candidate.candidate_ref };
      delete next.snapshot_ref;
      return { ...queries, process: next };
    });
    chooseTab('process');
  }
  function handleAdopted() {
    history.reload();
    bumpPinRevision();
  }
  // 同一比较主体换条件时登记交接：屏上有首屏才交接，交的是它和明细当时用的条件（交接期间再换条件就接着交同一份）。
  function handOff() {
    setHandoff(result && { from: result, details: shownDetails });
  }
  function reload() {
    if (canLookup) {
      lookup.reload();
      return;
    }
    handOff();
    resetDetailQueries();
    refresh();
    bumpPinRevision();
  }
  const reportPinRefs = React.useMemo(
    () => (section, gen, refs) => {
      setPanePinRefs((current) => {
        const prev = current[section];
        if (
          prev.gen === gen &&
          prev.refs.length === refs.length &&
          prev.refs.every((ref, index) => ref === refs[index])
        )
          return current;
        return { ...current, [section]: { gen, refs } };
      });
    },
    [],
  );
  async function executePin(entry) {
    if (pinRunningRef.current) return;
    pinRunningRef.current = true;
    setPinBusy(true);
    setPinError(null);
    setPinNotice(null);
    const { batchRef, pinned } = entry.payload;
    try {
      await APSBatchAPI.pin(batchRef, pinned, entry.requestKey);
      pinKey.settle(null);
      if (!aliveRef.current) return;
      if (entry.meta.replanAfter) {
        onNavigate('run', {});
      } else {
        bumpPinRevision();
        setPinNotice(
          entry.meta.batchId + (pinned ? ' 已钉死，下次排产将保持原安排。' : ' 已解除钉死，下次排产可重新安排。'),
        );
      }
    } catch (problem) {
      pinKey.settle(problem);
      if (aliveRef.current) {
        setPinError(problem);
        if (problem.confirmedUncommitted) bumpPinRevision();
      }
    } finally {
      pinRunningRef.current = false;
      if (aliveRef.current) setPinBusy(false);
    }
  }
  async function pinBatch(row, nextPinned) {
    if (
      pinRunningRef.current ||
      pinBusy ||
      pinKey.isUnconfirmed() ||
      adoptionLockedRef.current ||
      adoptionLocked ||
      !row
    )
      return;
    const pinned = Boolean(nextPinned);
    const entry = pinKey.acquire(
      null,
      { batchRef: row.batch_ref, pinned },
      { batchId: row.batch_id, replanAfter: false },
    );
    await executePin(entry);
  }
  async function pinAndReplan(row) {
    if (
      pinRunningRef.current ||
      pinBusy ||
      pinKey.isUnconfirmed() ||
      adoptionLockedRef.current ||
      adoptionLocked ||
      !row
    )
      return;
    const entry = pinKey.acquire(
      null,
      { batchRef: row.batch_ref, pinned: true },
      { batchId: row.batch_id, replanAfter: true },
    );
    await executePin(entry);
  }
  async function replayPin() {
    if (pinRunningRef.current || pinBusy || !pinKey.isUnconfirmed()) return;
    await pinKey.runReplay(executePin, (problem) => setPinError(problem));
  }
  function abandonPin() {
    if (pinRunningRef.current || pinBusy) return;
    pinKey.abandon();
    setPinError(null);
    bumpPinRevision();
  }
  // 时间窗由用户在页头或资源页签里应用：改了比较范围，解开侧栏锁。
  function changeRange(nextRange) {
    unlockSidebar();
    const root = workspaceRef.current,
      entry = root && root.ownerDocument.activeElement;
    if (entry && entry.matches('[data-resource-range-entry]')) rangeReturnFocus.current = { tab, entry };
    handOff();
    setQuery((current) => {
      const next = { ...current, ...nextRange };
      if (next.range_start === undefined) delete next.range_start;
      if (next.range_end === undefined) delete next.range_end;
      return next;
    });
    setRange(rangeDraft(nextRange));
    setRangeError(null);
    pendingClosedOutRef.current = null;
    setFullPaused(false);
    setDetailQueries((values) => {
      const next = freshDetailQueries(values),
        resource = next.resources;
      if (resource) {
        const start = instant(nextRange.range_start),
          end = instant(nextRange.range_end),
          focus = resource.heatmap_focus;
        if (
          !nextRange.range_start ||
          !nextRange.range_end ||
          (resource.display_start && instant(resource.display_start) < start) ||
          (resource.display_end && instant(resource.display_end) > end) ||
          (focus && (instant(focus.start) < start || instant(focus.end) > end))
        ) {
          ['display_start', 'display_end', 'day_bucket_start', 'day_bucket_end', 'day_grain', 'heatmap_focus'].forEach(
            (key) => delete resource[key],
          );
        }
      }
      return next;
    });
  }
  function applyRange(event, useDefault = false) {
    event.preventDefault();
    try {
      const time = WorkbenchDatePickerModel.factoryTime;
      let next = { range_start: undefined, range_end: undefined };
      if (!useDefault) {
        const range_start = time(range.start),
          range_end = time(range.end);
        if (range_start || range_end) {
          A.check(
            Boolean(range_start && range_end) && range_start < range_end,
            '请同时填写开始和结束时间，结束须晚于开始。',
          );
          next = { range_start, range_end };
        }
      }
      const entry = workspaceRef.current && workspaceRef.current.querySelector('[data-resource-range-entry]');
      if (entry) entry.focus();
      changeRange(next);
      setRangeOpen(false);
    } catch (problem) {
      setRangeError(problem);
    }
  }
  const windowRange = data && WorkbenchFormat.rangeParts(data.scope.range_start, data.scope.range_end);
  const windowTitle = windowRange && '统计时间：' + windowRange.startExact + ' 至 ' + windowRange.endExact;
  const runRange = data && WorkbenchFormat.rangeParts(data.run.accepted_at, data.run.finished_at);
  const primaryTab = panelTab(tab);
  const sameCandidate =
    data &&
    data.candidates.length > 0 &&
    data.scope.comparison_mode === 'candidates' &&
    data.scope.selected_candidate_ref !== null &&
    data.scope.selected_candidate_ref === data.scope.reference.candidate_ref;
  // 交期与未排 / 方案差异两个常驻页签共享同一代次实时批次钉死资格缓存与在途去重；只消费与当前 pinRevision 同代上报的批次集合。
  const requestedPinRefs = React.useMemo(() => {
    if (stale) return [];
    const entry =
      tab === 'delivery'
        ? panePinRefs.delivery
        : tab === 'differences' && !sameCandidate
          ? panePinRefs.differences
          : null;
    return entry && entry.gen === pinRevision ? entry.refs : [];
  }, [stale, tab, sameCandidate, panePinRefs, pinRevision]);
  const activePinEntries = pinCache.gen === pinRevision ? pinCache.entries : EMPTY_PIN_ENTRIES;
  const activePinErrors = pinCache.gen === pinRevision ? pinCache.errors : EMPTY_PIN_ERRORS;
  const missingPinRefs = React.useMemo(
    () => requestedPinRefs.filter((ref) => !activePinEntries.has(ref) && !activePinErrors.has(ref)),
    [requestedPinRefs, activePinEntries, activePinErrors],
  );
  const missingPinKey = missingPinRefs.join('\n');
  React.useEffect(() => {
    pinInFlightRef.current = { gen: pinRevision, refs: new Set(), controllers: new Set() };
    setPinCache((current) =>
      current.gen === pinRevision ? current : { gen: pinRevision, entries: new Map(), errors: new Set() },
    );
    return () => {
      for (const controller of pinInFlightRef.current.controllers) controller.abort();
      pinInFlightRef.current.controllers.clear();
      pinInFlightRef.current.refs.clear();
    };
  }, [pinRevision]);
  React.useEffect(() => {
    if (stale || !missingPinRefs.length) return;
    const flight = pinInFlightRef.current;
    if (flight.gen !== pinRevision) return;
    const toFetch = missingPinRefs.filter((ref) => !flight.refs.has(ref));
    if (!toFetch.length) return;
    const controller = new AbortController();
    for (const ref of toFetch) flight.refs.add(ref);
    flight.controllers.add(controller);
    Promise.resolve()
      .then(() => APSBatchAPI.pinActions(toFetch, controller.signal))
      .then(
        (response) => {
          flight.controllers.delete(controller);
          for (const ref of toFetch) flight.refs.delete(ref);
          if (controller.signal.aborted || pinInFlightRef.current !== flight) return;
          const byRef = new Map(response.data.items.map((entity) => [entity.ref, entity]));
          setPinCache((current) => {
            const baseEntries = current.gen === pinRevision ? current.entries : EMPTY_PIN_ENTRIES;
            const baseErrors = current.gen === pinRevision ? current.errors : EMPTY_PIN_ERRORS;
            const nextEntries = new Map(baseEntries);
            for (const ref of toFetch) nextEntries.set(ref, byRef.has(ref) ? byRef.get(ref) : 'deleted');
            return { gen: pinRevision, entries: nextEntries, errors: baseErrors };
          });
        },
        (error) => {
          flight.controllers.delete(controller);
          for (const ref of toFetch) flight.refs.delete(ref);
          if (controller.signal.aborted || pinInFlightRef.current !== flight || (error && error.name === 'AbortError'))
            return;
          setPinCache((current) => {
            const baseEntries = current.gen === pinRevision ? current.entries : EMPTY_PIN_ENTRIES;
            const baseErrors = current.gen === pinRevision ? current.errors : EMPTY_PIN_ERRORS;
            const nextErrors = new Set(baseErrors);
            for (const ref of toFetch) nextErrors.add(ref);
            return { gen: pinRevision, entries: baseEntries, errors: nextErrors };
          });
        },
      );
  }, [stale, pinRevision, missingPinKey]);
  const liveBatchState = React.useMemo(
    () => ({ entries: activePinEntries, errors: activePinErrors }),
    [activePinEntries, activePinErrors],
  );
  // 面板身份变了，旧面板整块重建；方案差异在换比较主体的过渡期撤下旧面板，导出入口在过渡期按快照重建；读取失败时比较区随 data 整块卸载，时间窗按钮、候选卡片、比较基准、页签与面板一起摘掉。
  // 焦点所在的元素若已随旧内容摘掉（摘掉元素不发 focusin，focusOwner 仍指着它），浏览器只会把焦点丢到页面开头：
  // 比较区还在就交给当前明细页签，比较区卸载了就交给顶栏常驻的刷新按钮；焦点在留下的元素上或工作区外时不动。
  React.useLayoutEffect(() => {
    const owner = focusOwner.current;
    if (owner && !owner.isConnected)
      owner.ownerDocument.getElementById(data ? 'rd-tab-' + primaryTab : 'rd-refresh').focus({ preventScroll: true });
  }, [panelIdentity, stale, subjectSwitching]);
  // 键盘在刷新按钮、候选卡片等读取期间暂置 disabled 的控件上触发读取时，浏览器会把焦点暂落回 body；
  // 读取结束且该控件仍留在工作区并恢复可点时，把焦点归还给它。
  React.useLayoutEffect(() => {
    if (lookup.loading || read.loading) return;
    const owner = focusOwner.current;
    if (
      owner &&
      owner.isConnected &&
      !owner.disabled &&
      owner.ownerDocument.activeElement === owner.ownerDocument.body
    ) {
      owner.focus({ preventScroll: true });
    }
  }, [lookup.loading, read.loading]);
  return (
    <div className="plana run-candidate-workspace rd-workspace" ref={workspaceRef} data-run-decision-workspace>
      <div className="rc-heading rd-heading scheduling-page-tools">
        <div className="rd-page-heading">
          <h2 className="rd-page-title">{headerTitle}</h2>
          {(runStatus || (data && data.run.state)) && (
            <span className="rd-run-state">{WorkbenchTerms.run_status(runStatus || data.run.state)}</span>
          )}
          {runTiming && <span className="rd-run-state">处理用时 {RunPresentation.elapsed(runTiming)}</span>}
        </div>
        <div className="rc-tools rd-header-tools">
          {navigation}
          <div className="rc-tools rd-return-tools">
            <Button
              icon="chevron-left"
              className="btn link"
              disabled={pinLocked}
              onClick={() => onNavigate(runHistoryReturn.view, runHistoryReturn.context, runHistoryReturn.options)}
            >
              返回排产记录
            </Button>
            {comparison && (
              <Button
                icon="chevron-left"
                className="btn link"
                disabled={pinLocked}
                onClick={() => onNavigate(comparison.view, comparison.context)}
              >
                返回原比较
              </Button>
            )}
          </div>
          <div className="rc-tools rd-scope-tools">
            {data && (
              <Export
                key={read.result ? read.result.meta.snapshot_ref : 'unavailable'}
                result={read.result}
                initialSection="overview"
                filterQuery={{}}
                onRefresh={reload}
              />
            )}
            <Button
              icon="refresh-cw"
              id="rd-refresh"
              aria-label="刷新方案对比"
              disabled={(!runRef && !canLookup) || pinLocked}
              busy={lookup.loading || read.loading}
              onClick={reload}
            />
          </div>
        </div>
      </div>
      <C.ErrorBox error={lookup.error || read.error} />
      {(read.loading || lookup.loading) && (
        <p className="rc-muted" role="status">
          正在读取本次全部候选及推荐依据。
        </p>
      )}
      {!runRef && !initialContext.candidate_ref && <p className="rc-empty">请从排产记录打开需要比较的候选方案。</p>}
      <C.ErrorBox error={pinError} />
      {pinKey.unconfirmed &&
        (() => {
          const pending = pinKey.frozen();
          const label = pending.meta.replanAfter ? '钉死并重新排产' : pending.payload.pinned ? '钉死' : '解除钉死';
          return (
            <div className="rc-notice" role="status" data-decision-pin-pending>
              <span>
                {pinExpired
                  ? '上次「' +
                    pending.meta.batchId +
                    ' ' +
                    label +
                    '」已超过 24 小时，不能直接重发，请先刷新页面核对最新结果或放弃本次未确认操作。'
                  : '上次「' +
                    pending.meta.batchId +
                    ' ' +
                    label +
                    '」尚未收到结果，请点「重试并核对结果」（不会重复执行）。'}
              </span>
              {pinExpired ? (
                <Button
                  icon="refresh-cw"
                  className="btn primary"
                  data-decision-pin-refresh
                  disabled={(!runRef && !canLookup) || pinBusy}
                  busy={lookup.loading || read.loading}
                  onClick={reload}
                >
                  刷新核对最新结果
                </Button>
              ) : (
                <Button
                  icon="refresh-cw"
                  className="btn primary"
                  data-decision-pin-replay
                  disabled={pinBusy}
                  onClick={replayPin}
                >
                  重试并核对结果
                </Button>
              )}
              <Button icon="x" data-decision-pin-abandon disabled={pinBusy} onClick={abandonPin}>
                {pinExpired ? '放弃本次未确认操作' : '放弃本次重试'}
              </Button>
            </div>
          );
        })()}
      {pinNotice && (
        <p className="rc-notice" role="status" data-decision-pin-notice>
          {pinNotice}
        </p>
      )}
      {data && (
        <>
          <div className="rd-candidate-strip-heading">
            {tab !== 'resources' ? (
              <Button
                icon="calendar-days"
                data-resource-range-entry
                data-wb-print-value
                aria-label={windowTitle}
                title={windowTitle}
                aria-expanded={rangeOpen}
                disabled={pinLocked}
                onClick={() => {
                  if (!rangeOpen) setRange({ start: data.scope.range_start, end: data.scope.range_end });
                  setRangeOpen(!rangeOpen);
                }}
              >
                <span className="rd-window-value">{windowRange.text}</span>
              </Button>
            ) : (
              <span title={windowTitle}>{windowRange.text}</span>
            )}
            <span>
              {data.scope.batch_count} 批 / {data.scope.operation_count} 道工序 · {data.candidates.length} 个候选
            </span>
          </div>
          {rangeOpen && tab !== 'resources' && (
            <form className="rc-range" onSubmit={applyRange}>
              <label>
                开始
                <input
                  type="text"
                  data-picker-type="factory-local"
                  aria-label="资源比较时间窗开始"
                  value={range.start}
                  disabled={pinLocked}
                  onChange={(event) => setRange({ ...range, start: event.target.value })}
                />
              </label>
              <label>
                结束
                <input
                  type="text"
                  data-picker-type="factory-local"
                  aria-label="资源比较时间窗结束"
                  value={range.end}
                  disabled={pinLocked}
                  onChange={(event) => setRange({ ...range, end: event.target.value })}
                />
              </label>
              <Button icon="check" type="submit" disabled={pinLocked}>
                应用时间窗
              </Button>
              <Button disabled={pinLocked} onClick={(event) => applyRange(event, true)}>
                默认时间窗
              </Button>
            </form>
          )}
          <C.ErrorBox error={rangeError} />
          <Reasons rows={result.warnings} />
          {!data.catalog_complete && (
            <p className="rc-notice">排产正在运行，已保存 {data.candidates.length} 个候选。刷新查看新增候选。</p>
          )}
          <PartialReasonBanner
            candidate={selected}
            disabled={!liveSelected || pinLocked}
            onAdjustEndDate={() => {
              if (!liveSelected || pinLocked) return;
              onNavigate('run', { ...liveData.replan_input, return_to: back });
            }}
          />
          {/* 外框 .rd-candidate-frame 只包候选卡片网格，是网格按可用宽度降列的容器查询容器（34-run-result.css），里面没有弹窗与浮层。 */}
          <div className="rd-candidate-frame">
            <CandidateTable
              data={data}
              selectedRef={intendedSelectedRef}
              referenceRef={intendedReferenceRef}
              comparisonMode={intendedComparisonMode}
              onSelect={choose}
              busy={pinLocked}
            />
          </div>
          <RunDecisionRecommendation.Panel
            data={data}
            stale={stale}
            actionsLocked={pinLocked}
            onSelect={choose}
            onSupport={support}
          />
        </>
      )}
      {/* 采用入口在整个比较页只挂载一次，位置不随读取状态变化：首读进行中、读取失败、换候选的读取进行中都不重建，打开的采用对话框不中断。 */}
      <div className={data ? 'rd-choice' : undefined}>
        {data && (
          <div className="rd-current-context">
            {intendedSelected && (
              <div className="rd-selected-name">
                <span className="rc-muted">查看：</span>
                <strong>{intendedSelected.label}</strong>
              </div>
            )}
            <label className="rd-reference-choice" ref={referenceChoice}>
              对比基准
              <select
                aria-label="候选对比基准"
                disabled={pinLocked}
                value={
                  intendedComparisonMode === 'admission_official'
                    ? 'admission_official'
                    : intendedReferenceRef
                      ? intendedReferenceRef
                      : data.candidates.length
                        ? ''
                        : 'candidates'
                }
                onChange={(event) =>
                  event.target.value === 'admission_official'
                    ? mode('admission_official')
                    : event.target.value === 'candidates'
                      ? mode('candidates')
                      : reference(data.candidates.find((row) => row.candidate_ref === event.target.value))
                }
              >
                {intendedComparisonMode === 'candidates' && !intendedReferenceRef && data.candidates.length > 0 && (
                  <option value="">请选择对比基准</option>
                )}
                {data.candidates.length === 0 && <option value="candidates">同次候选</option>}
                {data.candidates.map((row) => (
                  <option key={row.candidate_ref} value={row.candidate_ref}>
                    {row.label}
                    {liveData ? referenceOptionSuffix(liveData, row.candidate_ref) : ''}
                  </option>
                ))}
                <option value="admission_official">
                  {liveData
                    ? (liveData.scope.comparison_mode === 'admission_official' &&
                      liveData.scope.reference_state === 'available'
                        ? liveData.baseline.label
                        : '相对正式计划') + referenceOptionSuffix(liveData, 'admission_official')
                    : '相对正式计划'}
                </option>
              </select>
            </label>
            {intendedSameCandidate && (
              <span className="rd-reference-same" data-reference-same>
                当前对照为同一方案
              </span>
            )}
            {!stale &&
              data.scope.comparison_mode === 'admission_official' &&
              data.scope.reference_state !== 'available' && (
                <span className="rd-official-baseline">{referenceNotice(data)}</span>
              )}
          </div>
        )}
        <div className="rc-tools rd-current-actions">
          {/* 看甘特、试调与采用入口随展示值保留位置，读取进行中不可点（试调的实参在渲染时就要算出，只有可点时才等于当前结果）。 */}
          {selected && (
            <>
              <Button icon="chart-gantt" disabled={!liveSelected || pinLocked} onClick={gantt}>
                看甘特
              </Button>
              {renderTrial({
                candidateRef: selected.candidate_ref,
                scope: data.scope,
                query: '',
                disabled: !liveSelected || pinLocked,
                back,
              })}
            </>
          )}
          {selected && (
            <div className="rd-adoption-status">
              {renderAdoption(liveSelected ? liveSelected.candidate_ref : null, {
                candidateDisplay: liveSelected
                  ? {
                      candidate_ref: liveSelected.candidate_ref,
                      label: liveSelected.label,
                      batch_count: liveData.scope.batch_count,
                      operation_count: liveData.scope.operation_count,
                    }
                  : undefined,
                candidateCatalog: data.candidates,
                onAdopted: handleAdopted,
                externalLocked: pinLocked,
                onLockChange: handleAdoptionLock,
              })}
            </div>
          )}
        </div>
      </div>
      {data && (
        <>
          <section className="rd-candidate-section" aria-label="方案对比结果">
            <div className="rc-heading rd-result-nav">
              <div
                className="rc-tabs rd-result-tabs"
                role="tablist"
                aria-label="方案对比明细"
                onKeyDown={(event) => {
                  const index = Math.max(
                      0,
                      comparisonTabs.findIndex((row) => row[0] === primaryTab),
                    ),
                    next =
                      event.key === 'ArrowRight'
                        ? (index + 1) % comparisonTabs.length
                        : event.key === 'ArrowLeft'
                          ? (index + comparisonTabs.length - 1) % comparisonTabs.length
                          : event.key === 'Home'
                            ? 0
                            : event.key === 'End'
                              ? comparisonTabs.length - 1
                              : null;
                  if (next !== null) {
                    event.preventDefault();
                    chooseTab(comparisonTabs[next][0]);
                    event.currentTarget.querySelector('#rd-tab-' + comparisonTabs[next][0]).focus();
                  }
                }}
              >
                {comparisonTabs.map(([value, label]) => (
                  <Button
                    key={value}
                    role="tab"
                    id={'rd-tab-' + value}
                    aria-selected={primaryTab === value}
                    data-wb-print-value={primaryTab === value ? '' : undefined}
                    aria-controls="rd-result-panel"
                    tabIndex={primaryTab === value ? 0 : -1}
                    onClick={() => chooseTab(value === 'preparation' && primaryTab === 'preparation' ? tab : value)}
                  >
                    {label}
                  </Button>
                ))}
              </div>
              <div className="rc-tools rd-secondary-views" role="group" aria-label="更多结果">
                {secondaryTabs.map(([value, label]) => (
                  <Button
                    key={value}
                    className="btn link"
                    id={'rd-tab-' + value}
                    aria-pressed={tab === value}
                    data-wb-print-value={tab === value ? '' : undefined}
                    aria-controls="rd-result-panel"
                    onClick={() => {
                      chooseTab(value);
                      if (value === 'metrics') setFullPaused(false);
                    }}
                  >
                    {label}
                  </Button>
                ))}
              </div>
            </div>
            <div id="rd-result-panel" role="tabpanel" aria-labelledby={'rd-tab-' + primaryTab}>
              {primaryTab === 'preparation' && (
                <div className="rc-tabs rd-preparation-tabs" role="group" aria-label="准备与切换内容">
                  {[
                    ['preparation', '准备需求'],
                    ['changeovers', '工种切换'],
                  ].map(([value, label]) => (
                    <Button
                      key={value}
                      aria-pressed={tab === value}
                      data-wb-print-value={tab === value ? '' : undefined}
                      onClick={() => chooseTab(value)}
                    >
                      {label}
                    </Button>
                  ))}
                </div>
              )}
              {tab === 'differences' &&
                (subjectSwitching ? (
                  <p className="rc-muted" role="status" data-difference-loading>
                    正在读取对照…
                  </p>
                ) : (
                  !sameCandidate && <DifferenceSummary data={data} busy={stale} />
                ))}
              {[...comparisonTabs, ...secondaryTabs, ['changeovers']]
                .filter(([panel]) => visitedPanels.includes(panel))
                .map(([panel]) => (
                  <div key={panel + ':' + panelIdentity} hidden={tab !== panel} data-decision-panel={panel}>
                    {panel === 'metrics' ? (
                      <>
                        <FullReadStatus
                          read={fullRead}
                          parentBusy={read.loading}
                          paused={fullPaused}
                          onCancel={() => setFullPaused(true)}
                          onReload={reload}
                        />
                        {fullData && <Details data={fullData} selectedRef={data.scope.selected_candidate_ref} />}
                      </>
                    ) : panel === 'process' ? (
                      <RunDecisionProcess.Pane
                        result={result}
                        stale={stale}
                        query={processQuery}
                        onQuery={(value) => leafChange('process', value)}
                        enabled={tab === panel}
                      />
                    ) : panel === 'completion' ? (
                      selected ? (
                        <RunDecisionCompletion.Pane
                          result={result}
                          stale={stale}
                          query={completionQuery}
                          onQuery={(value) => leafChange('completion-batches', value)}
                          onSupport={support}
                          enabled={tab === panel}
                        />
                      ) : (
                        <p className="rc-empty">请选择方案查看工序安排。</p>
                      )
                    ) : panel === 'differences' && subjectSwitching ? null : selected ? (
                      panel === 'resources' ? (
                        <RunDecisionResources.Pane
                          result={result}
                          stale={stale}
                          query={leafQuery(panel)}
                          onQuery={(value) => leafChange(panel, value)}
                          onView={resourceView}
                          onRange={changeRange}
                          onDrill={drill}
                          enabled={tab === panel}
                        />
                      ) : ['preparation', 'changeovers'].includes(panel) ? (
                        <RunDecisionPreparation.Pane
                          result={result}
                          stale={stale}
                          section={panel}
                          query={leafQuery(panel)}
                          onQuery={(value) => leafChange(panel, value)}
                          onDrill={drill}
                          enabled={tab === panel}
                        />
                      ) : (
                        <RunDecisionDetails.Pane
                          result={result}
                          stale={stale}
                          subjectSwitching={subjectSwitching}
                          section={panel === 'differences' ? 'differences' : 'delivery'}
                          query={leafQuery(panel)}
                          onQuery={(value) => leafChange(panel, value)}
                          selectedBatchRef={selectedBatchRef}
                          selectedBatch={currentAnchorBatch}
                          selectedBatchWindowMatch={anchorWindowMatch}
                          onSelectBatch={selectBatch}
                          onHydrateBatch={hydrateBatch}
                          closedOutIntent={panel === 'differences' ? closedOutIntent : null}
                          pairSummary={currentPairSummary}
                          onResolvePairSummary={resolvePairSummary}
                          chainQuery={leafQuery(panel === 'differences' ? 'difference-chain' : 'delivery-chain')}
                          onChainQuery={(value) => chainQuery(panel, value)}
                          onDrill={drill}
                          onDiagnosisTarget={stale || pinLocked ? null : navigateDiagnosisTarget}
                          onPinBatch={pinBatch}
                          onPinAndReplan={pinAndReplan}
                          pinBusy={pinActionLocked}
                          liveBatchState={liveBatchState}
                          pinRevision={pinRevision}
                          onReportPinRefs={reportPinRefs}
                          onRefreshPinActions={bumpPinRevision}
                          onChooseReference={() => {
                            const target = referenceChoice.current && referenceChoice.current.querySelector('select');
                            if (target) target.focus();
                          }}
                          enabled={tab === panel}
                        />
                      )
                    ) : (
                      <div className="rc-empty">
                        <p>请选择候选查看明细。</p>
                      </div>
                    )}
                  </div>
                ))}
            </div>
          </section>
          {selected && (
            <details
              className="rd-official"
              open={historyOpen}
              onToggle={(event) => setHistoryOpen(event.currentTarget.open)}
            >
              <summary>此方案的采用记录</summary>
              <C.ErrorBox error={history.error} />
              {history.loading && <p role="status">正在读取此方案的采用记录。</p>}
              {history.shown && (
                <RunCandidateAnalysis.History
                  data={history.shown.data}
                  busy={stale || history.loading || !history.result}
                  onPlan={(plan) => onNavigate('analysis', { plan_ref: plan.plan_ref, return_to: back })}
                />
              )}
            </details>
          )}
          <details
            className="rd-official rd-data-source"
            open={sourceOpen}
            onToggle={(event) => {
              setSourceOpen(event.currentTarget.open);
              if (event.currentTarget.open) setFullPaused(false);
            }}
          >
            <summary>数据来源</summary>
            {sourceOpen && (!stale || fullSelected) && (
              <>
                <FullReadStatus
                  read={fullRead}
                  parentBusy={read.loading}
                  paused={fullPaused}
                  onCancel={() => setFullPaused(true)}
                  onReload={reload}
                />
                {fullSelected && (
                  <CandidateFacts
                    data={fullData}
                    candidate={fullSelected}
                    onCompletion={openCompletion}
                    onProcess={openProcess}
                    disabled={fullLocked}
                  />
                )}
              </>
            )}
            {stale && !fullSelected && (
              <p className="rc-muted" role="status" data-source-loading>
                正在读取对照
              </p>
            )}
            <dl className="rc-meta">
              <div>
                <dt>开始计算</dt>
                <dd>
                  <time title={runRange.startExact}>{runRange.startText}</time>
                </dd>
              </div>
              <div>
                <dt>计算结束</dt>
                <dd>
                  <time title={runRange.endExact}>{runRange.endText}</time>
                </dd>
              </div>
              <div>
                <dt>候选搜索</dt>
                <dd>
                  <RunCoverage data={data} />
                </dd>
              </div>
              {liveData && (
                <div>
                  <dt>资源和切换比较范围</dt>
                  <dd>{windowTitle}</dd>
                </div>
              )}
              {read.result && (
                <div>
                  <dt>本次刷新时间</dt>
                  <dd>{WorkbenchFormat.dateTime(read.result.meta.as_of, { seconds: true })}</dd>
                </div>
              )}
            </dl>
            <WorkbenchReference
              entries={{
                排产记录: runRef,
                所选方案: liveData ? liveData.scope.selected_candidate_ref : null,
                对比基准: liveData ? liveData.scope.reference.candidate_ref : null,
              }}
            />
          </details>
        </>
      )}
    </div>
  );
}
const RunDecisionComparison = {
  Workspace,
  CandidateTable,
  CandidateFacts,
  DifferenceSummary,
  Details,
  Coverage,
  RunCoverage,
  comparisonContext,
  comparisonReturn,
};
export {
  RunDecisionComparison,
  Workspace,
  CandidateTable,
  CandidateFacts,
  DifferenceSummary,
  Details,
  Coverage,
  RunCoverage,
  comparisonContext,
  comparisonReturn,
};
export default RunDecisionComparison;
