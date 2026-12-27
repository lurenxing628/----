import React from './shared/runtime/react.js';
import C from './RunCandidateControls.jsx';
import { Button } from './ResourceControls.jsx';
import T from './WorkbenchTerms.js';
import RunCandidateModel from './RunCandidateModel.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import {
  Metric,
  deltaText,
  deltaValueText,
  referenceNotice,
  isUnknownStabilityBaseline,
} from './RunDecisionMetrics.jsx';
import RunGenerationContract from './RunGenerationContract.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';

const supports = { batch: '查看批次', operation: '查看工序', preparation: '查看准备', changeover: '查看切换' };
const countText = (value) => RunCandidateModel.number(value);
// 一侧没有数值时只看这一侧自己的状态：这一侧不适用写“本范围不适用”，首次排产无正式基准的稳定性指标写“未知”，其余写“资料待确认”。
function amount(value, sideState, item) {
  if (value === null) {
    if (sideState === 'not_applicable') return T.delta_states.not_applicable;
    if (isUnknownStabilityBaseline(item.metric_key, item.reason)) return '未知';
    return '资料待确认';
  }
  return item.unit === '%'
    ? WorkbenchFormat.percent(value)
    : WorkbenchFormat.number(value, { digits: item.precision, trim: true }) + (item.unit ? ' ' + item.unit : '');
}
// onSupport 为空：推荐说明是过渡展示值，依据链接保留位置但不可点。打开工种切换明细的依据（整页或某台设备）都写“查看切换”，
// 某台设备只在当前基准一侧切换（detail_query.event_side）时同样标明基准。
function Support({ targets, onSupport, compact = false }) {
  return targets.length ? (
    <span className="rd-supports">
      {(compact ? targets.slice(0, 1) : targets).map((target, index) => {
        const drill = target.drill,
          changeovers = drill.comparison_tab === 'changeovers';
        const action = changeovers
          ? '查看切换'
          : target.kind !== 'resource'
            ? supports[target.kind] || '查看明细'
            : drill.detail_query.resource_kind === 'machine'
              ? '查看设备'
              : '查看人员';
        const label =
          (target.side === 'reference' || (changeovers && drill.detail_query.event_side === 'reference')
            ? '对比基准 · '
            : '') + action;
        return (
          <Button
            key={index}
            icon="chevron-right"
            className="btn link"
            aria-label={label}
            title={target.label || label}
            disabled={!onSupport}
            onClick={() => onSupport(target)}
          >
            {compact && target.side === 'reference' ? '查看对比基准' : compact ? action : label}
          </Button>
        );
      })}
    </span>
  ) : null;
}
function TradeoffItems({ items, batchCount, onSupport }) {
  return (
    <ul>
      {items.map((item) => (
        <li key={item.metric_key} data-recommendation-metric={item.metric_key}>
          <span>
            <strong>{item.label}</strong>
            <span className={'rd-change rd-' + item.direction}>
              {deltaText(item, item)}
              {T.partial_common_batch_note(item, batchCount)}
            </span>
          </span>
          <Support targets={item.supporting_refs} onSupport={onSupport} compact />
        </li>
      ))}
    </ul>
  );
}
function Differences({ items, onSupport }) {
  const reasons = Array.from(new Set(items.filter((item) => item.reason).map((item) => item.reason.message)));
  return (
    <div className="wb-table-frame" data-sticky-head>
      <table className="wb-table rd-recommend-differences" aria-label="推荐方案全部差值与明细">
        <thead>
          <tr>
            <th scope="col">指标与解释</th>
            <th scope="col">对比基准</th>
            <th scope="col">推荐方案</th>
            <th scope="col">差值 / 状态</th>
            <th scope="col">查看明细</th>
          </tr>
        </thead>
        <tbody>
          {items.map((item) => {
            const reasonNumber = item.reason ? reasons.indexOf(item.reason.message) + 1 : 0;
            // 原因原文只在表下说明里出现一次：正文就是“指标：原因”时折叠成状态词，差值格只写差值本身。
            const folded = Boolean(item.reason && item.text === item.label + '：' + item.reason.message);
            const unknownStability = isUnknownStabilityBaseline(item.metric_key, item.reason);
            const change = deltaValueText(item, item),
              stateLabel = unknownStability && item.state === 'unavailable' ? '未知' : T.delta_states[item.state];
            return (
              <tr key={item.metric_key} data-recommendation-difference={item.metric_key}>
                <th scope="row">
                  <strong>{item.label}</strong>
                  <small
                    title={folded ? undefined : item.text}
                    aria-describedby={item.reason ? 'rd-recommend-reason-' + reasonNumber : undefined}
                  >
                    {folded ? stateLabel : item.text}
                    {item.reason && '（说明 ' + reasonNumber + '）'}
                  </small>
                </th>
                <td>{amount(item.reference_value, item.reference_state, item)}</td>
                <td>{amount(item.selected_value, item.selected_state, item)}</td>
                <td>
                  <span className={'rd-change rd-' + item.direction}>{change}</span>
                  {change !== stateLabel && <small>{stateLabel}</small>}
                </td>
                <td>
                  <Support targets={item.supporting_refs} onSupport={onSupport} />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {reasons.map((message, index) => (
        <p className="rc-muted" key={message} id={'rd-recommend-reason-' + (index + 1)}>
          说明 {index + 1}：{message}
        </p>
      ))}
    </div>
  );
}
// B 卡切点结论（后端 core/services/workbench/run/solve_outcome.py 的 _CUT_STATUSES 七态）：B 卡未产出可用方案时只写真实失败原因，
// all_released_unmet 按超期与待确认急单分开说；其余五态查这张表。
const cutStatusLabels = {
  latest_feasible: '按最小顺延找到可行解',
  relaxed_feasible: '允许调整原计划设备后，急单全部按期',
  reused_insert_only: '沿用 A 原计划不动·见缝插针方案',
  no_rush_reused_insert_only: '无急单，沿用 A 原计划不动·见缝插针方案',
  no_rush_recomputed: '无急单，已重新排出可用方案',
};
function splitRushUnmet(rush) {
  const unknownIds = rush.unknown_rush_batch_ids;
  const unknownSet = new Set(unknownIds);
  const overdueIds = rush.unmet_rush_batch_ids.filter((id) => !unknownSet.has(id));
  return { overdueIds, unknownIds };
}
function cutStatusText(rush, overdueIds) {
  if (rush.available === false) {
    return '未产出可用方案：' + rush.failure_reason;
  }
  if (rush.cut_status === 'all_released_unmet') {
    const outcome =
      overdueIds.length > 0 ? '放开可调整的原计划后，仍有急单超期' : '放开可调整的原计划后，急单交付待确认';
    return rush.reused_from_role === 'insert_only' ? outcome + '，沿用 A 原计划不动·见缝插针方案' : outcome;
  }
  return cutStatusLabels[rush.cut_status];
}
function SelectionEvidence({ basis, data }) {
  // 推荐与各方向代表都取自本次排产的候选，摘要列出全部候选，按编号必能找到。
  const name = (reference) => data.candidates.find((candidate) => candidate.candidate_ref === reference).label;
  const G = RunGenerationContract;
  const strategy = basis.strategy_cards;
  const rush = strategy && strategy.rush_minimal_shift;
  const rushSplit = rush ? splitRushUnmet(rush) : null;
  const globalOpt = strategy && strategy.global_reoptimize;
  // 有在用正式计划时另列主目标方向代表：保存的主目标方向赢家，主目标没有赢家时不列（逐方向代表处写缺项说明）。
  const primaryWinner = strategy ? basis.objective_winners[basis.primary_objective] : null;
  return (
    <>
      <h4>{strategy ? '推荐方案与选择依据' : '共同优化的推荐规则与数值'}</h4>
      <dl className="rd-selection-facts">
        {basis.selected_candidate_ref !== null && (
          <>
            <div>
              <dt>主目标</dt>
              <dd>{G.objectiveLabel(basis.primary_objective)}</dd>
            </div>
            <div>
              <dt>本轮推荐</dt>
              <dd>
                {name(basis.selected_candidate_ref)}
                <WorkbenchReference value={basis.selected_candidate_ref} label="候选永久编号" />
              </dd>
            </div>
            {primaryWinner !== null && (
              <div data-strategy-objective-winner>
                <dt>主目标方向代表</dt>
                <dd>{name(primaryWinner)}</dd>
              </div>
            )}
            {rush && (
              <div data-strategy-cut-status>
                <dt>B 方案求解结论</dt>
                <dd>
                  {cutStatusText(rush, rushSplit.overdueIds)}
                  {rush.machine_change_count > 0
                    ? ' · 较排产时正式计划换设备 ' + countText(rush.machine_change_count) + ' 道'
                    : ''}
                </dd>
              </div>
            )}
            {rushSplit && rushSplit.overdueIds.length > 0 && (
              <div data-strategy-unmet-rush>
                <dt>未满足急单（超期）</dt>
                <dd>{rushSplit.overdueIds.join('、')}</dd>
              </div>
            )}
            {rushSplit && rushSplit.unknownIds.length > 0 && (
              <div data-strategy-unknown-rush>
                <dt>急单交付待确认</dt>
                <dd>{rushSplit.unknownIds.join('、')}</dd>
              </div>
            )}
            {globalOpt && globalOpt.reused_label && (
              <div data-strategy-global-reused>
                <dt>C 全厂统筹说明</dt>
                <dd>{globalOpt.reused_label}</dd>
              </div>
            )}
            {basis.target_objectives.map((objective) => {
              const reference = basis.objective_winners[objective],
                reason = basis.objective_winner_reasons[objective];
              return (
                <div key={objective} data-selection-objective={objective}>
                  <dt>{G.objectiveLabel(objective)}代表</dt>
                  <dd>
                    {reference === null ? '本轮未保存该方向代表' : name(reference)}
                    <WorkbenchReference
                      label="方向代表记录"
                      entries={{ 业务方向: objective, 候选永久编号: reference, 代表缺项说明: reason }}
                    />
                  </dd>
                </div>
              );
            })}
            <div>
              <dt>推荐评分范围</dt>
              <dd>
                <C.ScoringScope value={basis.scoring_scope} />
              </dd>
            </div>
            <div>
              <dt>选择记录</dt>
              <dd>
                {basis.evidence_state === 'complete' ? '已保存完整评分依据' : '已保存部分评分依据'}
                <WorkbenchReference
                  label="查看保存的选择依据"
                  entries={{
                    选择原因: basis.reason_code,
                    主目标指标顺序: basis.objective_field_order[basis.primary_objective],
                    主目标保存评分: basis.selected_score,
                  }}
                />
              </dd>
            </div>
          </>
        )}
        {basis.explanation.entries.map((entry) => (
          <div key={entry.key} data-selection-evidence={entry.key}>
            <dt>{entry.label}</dt>
            <dd>
              {entry.text}
              {entry.selected_value !== null && (
                <small className="rd-evidence-values">
                  <span title={String(entry.selected_value)}>
                    本项值 {WorkbenchFormat.number(entry.selected_value, { digits: 6, trim: true })}
                    {' ' + entry.unit}
                  </span>
                </small>
              )}
            </dd>
          </div>
        ))}
      </dl>
      {basis.explanation.issues.length > 0 && (
        <div className="rc-notice">
          <strong>推荐理由缺少资料</strong>
          <ul>
            {basis.explanation.issues.map((issue) => (
              <li key={issue.code}>{issue.message}</li>
            ))}
          </ul>
        </div>
      )}
    </>
  );
}
function RemainingMetrics({ work, definitions, label, className = 'rd-remaining-work', completion = false }) {
  const metrics = definitions.filter((row) => Object.prototype.hasOwnProperty.call(work.metrics, row.key));
  const reasons = Array.from(
    new Set(metrics.filter((row) => work.metrics[row.key].reason).map((row) => work.metrics[row.key].reason.message)),
  );
  return (
    <>
      <div className="wb-table-frame" data-sticky-head>
        <table className={'wb-table ' + className} aria-label={label}>
          <thead>
            <tr>
              <th scope="col">剩余需求指标</th>
              <th scope="col">保存值与缺项</th>
            </tr>
          </thead>
          <tbody>
            {metrics.map((definition) => (
              <tr key={definition.key} {...(completion ? { 'data-completion-metric': definition.key } : {})}>
                <th scope="row">{definition.label}</th>
                <td>
                  <Metric metric={work.metrics[definition.key]} definition={definition} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {reasons.map((message) => (
        <p className="rc-muted" key={message}>
          {message}
        </p>
      ))}
    </>
  );
}
function CompletionEvidence({ scope, data, candidateRef, onSupport }) {
  return (
    <>
      <h4>工序安排与未安排工序</h4>
      <dl className="rd-selection-facts">
        {[
          ['complete_batch_count', '工序已排齐', '批'],
          ['closed_out_batch_count', '已结案退出', '批'],
          ['incomplete_batch_count', '工序未排齐', '批'],
          ['ordinary_incomplete_batch_count', '其他未排齐', '批'],
          ['deferred_batch_count', '仅因缺料未排齐', '批'],
          ['unknown_batch_count', '工序安排待确认', '批'],
          ['unplanned_operation_count', '其他未安排工序', '道'],
          ['deferred_operation_count', '缺料未安排工序', '道'],
        ].map(([key, label, unit]) => (
          <div key={key}>
            <dt>{label}</dt>
            <dd>
              {countText(scope[key])} {unit}
            </dd>
          </div>
        ))}
      </dl>
      {scope.remaining_work.operation_count > 0 && scope.drill && (
        <Support
          targets={[
            {
              kind: 'preparation',
              label: '查看未安排工序',
              ref: null,
              candidate_ref: candidateRef,
              drill: scope.drill,
            },
          ]}
          onSupport={onSupport}
        />
      )}
      <RemainingMetrics
        work={scope.remaining_work}
        definitions={data.metric_definitions}
        label="推荐方案剩余准备与加工需求"
      />
    </>
  );
}
// 方案对比页唯一挂载点只用紧凑版：推荐摘要一行，取舍与依据收进“推荐详情”。
// stale：data 是方案对比页读取进行中的过渡展示值（见 RunDecisionComparison.Workspace）。
function Panel({ data, stale, actionsLocked = false, onSelect, onSupport }) {
  const recommendation = data.recommendation,
    comparison = recommendation.current_comparison,
    support = stale || actionsLocked ? null : onSupport;
  const selected = data.candidates.find((row) => row.candidate_ref === recommendation.candidate_ref),
    scope = recommendation.completion_scope;
  const completionSummary = scope ? T.completion_summary(scope) : '';
  const mainCause = (selected && data.selection_basis.explanation.headline) || recommendation.headline;
  let supplement = '',
    tradeoffs = null,
    common = null;
  if (!stale) {
    const mainBenefit = comparison.benefits[0],
      mainCost = comparison.costs[0];
    common = comparison.common_completed_delivery;
    const sameReference =
      comparison.reference.kind === 'candidate' && comparison.reference.candidate_ref === recommendation.candidate_ref;
    const batchCount = data.scope.batch_count;
    const tradeoffSummary = (item) =>
      item && item.label + '，' + deltaText(item, item) + T.partial_common_batch_note(item, batchCount);
    supplement =
      data.scope.reference_state === 'available' && !sameReference
        ? [tradeoffSummary(mainBenefit), tradeoffSummary(mainCost)].filter(Boolean).join('；')
        : '';
    tradeoffs = (
      <div className="rd-tradeoffs" aria-label={'推荐方案相对' + (data.baseline.label || '对比基准')}>
        <h4 className="rd-tradeoffs-title">当前比较：推荐方案相对{data.baseline.label || '对比基准'}</h4>
        {[
          ['benefits', '主要收益', 'better'],
          ['costs', '主要代价', 'worse'],
        ].map(([key, label, tone]) => (
          <div className={'rd-tradeoff rd-' + tone} key={key}>
            <span className="rd-tradeoff-heading">{label}</span>
            {comparison[key].length ? (
              <TradeoffItems items={comparison[key]} batchCount={batchCount} onSupport={support} />
            ) : (
              <p>{data.scope.reference_state === 'available' ? '暂无明确' + label.slice(2) : referenceNotice(data)}</p>
            )}
          </div>
        ))}
      </div>
    );
  }
  return (
    <section
      className="rd-recommendation rd-recommendation-compact"
      aria-label="推荐方案与推荐理由"
      data-recommendation-type={recommendation.recommendation_type}
    >
      <div className="rd-recommend-main">
        <div className="rd-recommend-heading">
          <h3>{selected ? '本次建议：' + selected.label : '本次排产暂无推荐方案'}</h3>
          {selected && (
            <Button
              icon="chevron-right"
              className="btn link"
              aria-label={'查看推荐方案：' + selected.label}
              disabled={actionsLocked}
              onClick={() => onSelect(selected)}
            >
              查看方案
            </Button>
          )}
        </div>
      </div>
      <p className="rd-recommend-cause">{mainCause}</p>
      {stale ? (
        <small className="rd-recommend-tradeoff" role="status" data-recommendation-loading>
          正在读取对照
        </small>
      ) : (
        supplement && (
          <small className="rd-recommend-tradeoff">
            相对{data.baseline.label || '对比基准'}：{supplement}
          </small>
        )
      )}
      <details className="rd-recommend-evidence">
        <summary>推荐详情</summary>
        {selected && completionSummary && <p>{completionSummary}</p>}
        {stale ? (
          <p className="rc-muted" role="status" data-recommendation-loading>
            正在读取对照，对比基准相关差值更新后显示。
          </p>
        ) : (
          tradeoffs
        )}
        <SelectionEvidence basis={data.selection_basis} data={data} />
        {scope && (
          <CompletionEvidence
            scope={scope}
            data={data}
            candidateRef={recommendation.candidate_ref}
            onSupport={support}
          />
        )}
        {!stale && (
          <>
            <h4>推荐方案相对{data.baseline.label || '对比基准'}的全部差值</h4>
            {common && (
              <p>
                {common.batch_count === 0
                  ? common.reason.message
                  : common.reason
                    ? '双方工序都已排齐 ' + countText(common.batch_count) + ' 批；' + common.reason.message
                    : '交付变化比较双方工序都已排齐的 ' + countText(common.batch_count) + ' 批。'}
              </p>
            )}
            <Differences items={comparison.all_differences} onSupport={support} />
          </>
        )}
      </details>
    </section>
  );
}
const RunDecisionRecommendation = {
  Panel,
  SelectionEvidence,
  CompletionEvidence,
  RemainingMetrics,
  amount,
  Support,
  TradeoffItems,
  Differences,
  splitRushUnmet,
};
export {
  RunDecisionRecommendation,
  Panel,
  SelectionEvidence,
  CompletionEvidence,
  RemainingMetrics,
  amount,
  Support,
  TradeoffItems,
  Differences,
  splitRushUnmet,
};
export default RunDecisionRecommendation;
