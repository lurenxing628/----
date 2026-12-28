import React from './shared/runtime/react.js';
import A from './DecisionHistoryAPI.js';
import C from './RunHistoryControls.jsx';
import F from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { deltaText } from './RunDecisionMetrics.jsx';
import { Pager } from './ResourceControls.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import {
  HISTORY_FIELD_LABELS,
  HISTORY_PAIR_STATE_LABELS,
  HISTORY_SCORE_FIELD_LABELS,
  HISTORY_TIME_BASIS_LABELS,
} from './shared/generated/workbench-terms.generated.js';

const savedSourceLabels = { run: '排产归档', trial: '试调归档' };
const pairLabels = HISTORY_PAIR_STATE_LABELS;
const gateLabels = {
  comparable: '条件一致，可直接对比',
  different_conditions: '生产条件有变化',
  different_objective: '优化目标有变化',
  different_coverage: '比较范围不同',
  different_version: '计算方式或单位不同',
  unavailable: '资料不全，无法对比',
};
const directionLabels = { better: '改善', worse: '变差', equal: '持平', neutral: '仅供参考' };
const timeBasisLabels = HISTORY_TIME_BASIS_LABELS;
const fieldLabels = HISTORY_FIELD_LABELS;
const scoreFieldLabels = HISTORY_SCORE_FIELD_LABELS;
const number = (value, unit, precision = 0) => A.numberText(value, unit, precision);
const localTime = (value) => (value === null ? '未记录' : F.dateTime(value, { seconds: true }));
function Reason({ value }) {
  return value ? <p className="dh-note">{value.message}</p> : null;
}
// 文本取值按字段查词表（WorkbenchTerms.condition_value）：受控枚举显示中文，图号等自由文本照原值。
function SavedSide({ value, row }) {
  const hasDisplay = value.display_value !== null && value.display_value !== undefined;
  const saved = hasDisplay ? value.display_value : value.value,
    field = row.field;
  const preview = !value.present
    ? '未保存'
    : value.state !== 'known'
      ? '待确认'
      : hasDisplay
        ? typeof saved === 'boolean'
          ? saved
            ? '是'
            : '否'
          : String(saved)
        : field === 'hold_window'
          ? WorkbenchTerms.hold_window(saved)
          : row.entity.key === 'objective' && field === 'objective'
            ? WorkbenchTerms.condition_value('objective', saved.name) +
              '（评分顺序：' +
              saved.field_order.map((item) => scoreFieldLabels[item]).join(' → ') +
              '）'
            : saved === null || saved === ''
              ? '未填写'
              : saved === false
                ? '否'
                : saved === true
                  ? '是'
                  : field === 'target_objectives'
                    ? saved.map((item) => WorkbenchTerms.condition_value(field, item)).join(' · ')
                    : typeof saved === 'string'
                      ? WorkbenchTerms.condition_value(field, saved)
                      : String(saved);
  return (
    <div data-history-saved-state={value.state} data-history-value-present={value.present}>
      <span>{preview}</span>
      {value.state !== 'known' && <Reason value={value.reason} />}
    </div>
  );
}
function Navigation({ entry, onOpen, busy }) {
  return (
    <div className="dh-actions">
      {entry.navigation.map((target, index) => (
        <div key={target.view + ':' + index}>
          <C.Button
            icon="arrow-right"
            disabled={busy || !target.enabled}
            title={target.reason || undefined}
            onClick={() => onOpen(target)}
          >
            {target.label}
          </C.Button>
          {!target.enabled && target.reason && <p className="dh-note">{target.reason}</p>}
        </div>
      ))}
    </div>
  );
}
function EntryIdentity({ entry, reference, onEndComparison, busy }) {
  return (
    <div className="dh-selected-record">
      <div className="dh-detail-heading">
        <div>
          <h3 data-history-detail-title tabIndex={-1}>
            {reference ? '记录对比' : entry.label}
          </h3>
          {!reference && (
            <p className="dh-note">
              {A.sourceLabel(entry)} · {localTime(entry.occurred_at)} · {A.stateLabel(entry.state)}
            </p>
          )}
        </div>
        <div className="dh-selected-scope">
          {number(entry.scope.batch_count, '批')} · {number(entry.scope.operation_count, '道工序')}
          <span className="dh-quantity">计划生产总数 {A.metricText(entry.scope.batch_quantity, { precision: 0 })}</span>
        </div>
      </div>
      {reference && (
        <div className="dh-comparison-pair">
          <span>
            <small>当前记录</small>
            <strong>{entry.label}</strong>
            <span>
              {localTime(entry.occurred_at)} · {A.sourceLabel(entry)}
            </span>
          </span>
          <span>
            <small>对比基准</small>
            <strong>{reference.label}</strong>
            <span>
              {localTime(reference.occurred_at)} · {A.sourceLabel(reference)}
            </span>
          </span>
          <C.Button disabled={busy} onClick={onEndComparison}>
            结束对比
          </C.Button>
        </div>
      )}
      {entry.source.reason && <Reason value={entry.source.reason} />}
    </div>
  );
}
function MetricValue({ value, definition }) {
  const baseline = value.comparison_baseline_label;
  return (
    <>
      <strong className="dh-metric-value">{A.metricText(value, definition)}</strong>
      {value.value === null && value.known_count > 0 && value.known_subtotal !== null && (
        <p className="dh-note">已统计部分：{A.numberText(value.known_subtotal, value.unit, definition.precision)}</p>
      )}
      {(!['full_admission', 'full_candidate'].includes(value.scope) || value.unknown_count > 0) && (
        <p className="dh-metric-scope">
          {WorkbenchTerms.metric_scopes[value.scope]}
          {value.unknown_count > 0 &&
            ' · 另有 ' + value.unknown_count + ' ' + WorkbenchTerms.member_units[value.member_unit] + '待确认'}
        </p>
      )}
      {baseline && (
        <p className="dh-note" data-comparison-baseline={value.comparison_baseline || 'missing'}>
          {'对比基准：' + baseline}
        </p>
      )}
      {value.value === null && <Reason value={value.reason} />}
    </>
  );
}
function MetricTable({ entry, reference, definitions, comparison, compare }) {
  return (
    <div
      className="wb-table-frame dh-metric-table"
      data-sticky-head
      data-wb-scroll-key="decision-history-metrics"
      tabIndex={0}
      aria-label="历史指标表格滚动区域"
    >
      <table className="wb-table" aria-label="历史指标数值">
        <caption className="wb-visually-hidden">历史指标数值与对比</caption>
        <thead>
          <tr>
            <th scope="col">结果指标</th>
            <th scope="col">当前记录</th>
            {compare && (
              <>
                <th scope="col">对比基准</th>
                <th scope="col">变化</th>
              </>
            )}
          </tr>
        </thead>
        <tbody>
          {definitions.map((definition) => {
            const selected = entry.metrics[definition.key],
              before = reference && reference.metrics[definition.key],
              delta = comparison.metric_deltas[definition.key];
            const comparable = Boolean(delta && delta.state === 'comparable');
            return (
              <tr key={definition.key} data-history-metric={definition.key}>
                <th scope="row">{definition.label}</th>
                <td>
                  <MetricValue value={selected} definition={definition} />
                </td>
                {compare && (
                  <>
                    <td>
                      <MetricValue value={before} definition={definition} />
                    </td>
                    <td data-direction={comparable ? delta.direction : undefined}>
                      {delta ? (
                        <>
                          <strong>
                            {comparable
                              ? deltaText(delta, { ...definition, unit: selected.unit })
                              : gateLabels[delta.state]}
                          </strong>
                          {comparable && delta.direction !== 'equal' && (
                            <p className="dh-note">{directionLabels[delta.direction]}</p>
                          )}
                          {!comparable &&
                            delta.reason &&
                            delta.reason.message.replace(/。$/, '') !== gateLabels[delta.state] && (
                              <Reason value={delta.reason} />
                            )}
                        </>
                      ) : (
                        '待确认'
                      )}
                    </td>
                  </>
                )}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
function ResourceWindow({ entry, label, definitions }) {
  const value = entry.reading_context.resource_window,
    metrics = ['machine', 'operator']
      .map((kind) =>
        definitions.find(
          (definition) =>
            definition.source === 'archived_resource_calendar' &&
            definition.key.startsWith(kind + '_') &&
            /(?:utilization_ratio|balance_cv)$/.test(definition.key),
        ),
      )
      .filter(Boolean);
  const range = value.start !== null && value.end !== null ? F.rangeParts(value.start, value.end) : null;
  return (
    <div className="dh-resource-context">
      <h4>{label}统计时段</h4>
      <p title={range ? range.title : undefined}>
        {range
          ? range.text
          : (value.start === null ? '未记录' : F.dateTime(value.start)) +
            ' 至 ' +
            (value.end === null ? '未记录' : F.dateTime(value.end))}
      </p>
      <p className="dh-note">
        {value.mode === 'absolute' ? '统一统计时段' : '各次排产开始后 ' + number(value.days, '天')} · 设备{' '}
        {value.cohort.machine_count === null ? '待确认' : value.cohort.machine_count} · 人员{' '}
        {value.cohort.operator_count === null ? '待确认' : value.cohort.operator_count}
      </p>
      <Reason value={value.reason} />
      {metrics.length > 0 && (
        <div
          className="wb-table-frame dh-gate-table"
          data-sticky-head
          data-wb-scroll-key={'decision-history-resource:' + label}
          tabIndex={0}
          aria-label={label + '资源工时表格滚动区域'}
        >
          <table className="wb-table" aria-label={label + '资源工时汇总'}>
            <caption className="wb-visually-hidden">{label}资源工时汇总</caption>
            <thead>
              <tr>
                <th scope="col">资源</th>
                <th scope="col">班表内已排工时</th>
                <th scope="col">班表可排总工时</th>
                <th scope="col">待确认工序数</th>
              </tr>
            </thead>
            <tbody>
              {metrics.map((definition) => {
                const metric = entry.metrics[definition.key];
                return (
                  <tr key={definition.key}>
                    <th scope="row">{definition.key.startsWith('machine_') ? '设备' : '人员'}</th>
                    <td>{number(metric.numerator_hours, '小时', 3)}</td>
                    <td>{number(metric.denominator_hours, '小时', 3)}</td>
                    <td>{number(metric.unknown_workload_count, '项')}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
// 条件行的分类由后端按同一份分类清单生成（history_entries/conditions.py 的 _CATEGORIES 与算法配置的 algorithm），行里的分类一定在 categories 里。
function PairRows({ rows, categories, label }) {
  const names = Object.fromEntries(categories.map((category) => [category.key, category.label]));
  return rows.length ? (
    <div
      className="wb-table-frame dh-condition-table"
      data-sticky-head
      data-wb-scroll-key={'decision-history-conditions:' + label}
      tabIndex={0}
      aria-label={label + '表格滚动区域'}
    >
      <table className="wb-table" aria-label={label}>
        <caption className="wb-visually-hidden">{label}保存值</caption>
        <thead>
          <tr>
            <th scope="col">项目</th>
            <th scope="col">条件</th>
            <th scope="col">对比基准</th>
            <th scope="col">当前记录</th>
            <th scope="col">结果</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.category + ':' + row.entity.key + ':' + row.field} data-history-condition-state={row.state}>
              <td>
                {row.entity.label}
                <small className="dh-note">{names[row.category]}</small>
              </td>
              <th scope="row">{fieldLabels[row.field]}</th>
              <td>
                <SavedSide value={row.before} row={row} />
              </td>
              <td>
                <SavedSide value={row.after} row={row} />
              </td>
              <td>{pairLabels[row.state]}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  ) : (
    <p className="dh-note">本页没有{label}。</p>
  );
}
function ConditionSummary({ value }) {
  const attention = value.summary.different + value.summary.unknown;
  return attention === 0 ? (
    <p className="dh-note">生产条件相同，共 {value.summary.equal} 项</p>
  ) : (
    <div className="dh-condition-summary">
      <p>
        生产条件变化 {value.summary.different} 项 · 待确认 {value.summary.unknown} 项
      </p>
      {value.categories
        .filter((category) => category.summary.different + category.summary.unknown > 0)
        .map((category) => (
          <span key={category.key}>
            {category.label} · 变化 {category.summary.different} 项 · 待确认 {category.summary.unknown} 项
          </span>
        ))}
    </div>
  );
}
function Conditions({ value, onQuery, busy }) {
  return (
    <>
      <PairRows rows={value.rows} categories={value.categories} label="生产条件" />
      <div className="dh-page" data-history-condition-pager tabIndex={-1}>
        <Pager
          page={value.page}
          sizes={[20, 50]}
          unit="项"
          label="生产条件"
          sizeLabel="生产条件每页数量"
          busy={busy}
          onPage={(page) => onQuery({ condition_page: page }, true)}
          onSize={(size) => onQuery({ condition_page: 1, condition_size: size }, true)}
        />
      </div>
    </>
  );
}
function Conclusion({ comparison, definitions }) {
  const value = comparison.conclusion,
    names = Object.fromEntries(definitions.map((definition) => [definition.key, definition.label]));
  return (
    <div className="dh-conclusion">
      <h4>主要变化</h4>
      <p data-history-conclusion={value.state} aria-live="polite">
        <strong>{value.message}</strong>
      </p>
      {value.improved_metric_keys.length > 0 && (
        <p>改善：{value.improved_metric_keys.map((key) => names[key] || '其他指标').join('、')}</p>
      )}
      {value.worsened_metric_keys.length > 0 && (
        <p>变差：{value.worsened_metric_keys.map((key) => names[key] || '其他指标').join('、')}</p>
      )}
      <ConditionSummary value={comparison.conditions} />
      {comparison.objective && comparison.objective.state !== 'equal' && (
        <p className="dh-note">优化目标{pairLabels[comparison.objective.state]}</p>
      )}
    </div>
  );
}
function Sources({ data, result }) {
  const entry = data && data.selection.entry,
    reference = data && data.selection.reference;
  return (
    <details className="dh-source-details">
      <summary>数据来源</summary>
      {data && (
        <>
          <div>
            历次排产 {data.totals.run} 次 · 已采用方案 {data.totals.official} 次
          </div>
          <div>刷新时间：{F.dateTime(result.meta.as_of, { seconds: true })}</div>
          {entry && <WorkbenchReference value={entry.entry_ref} label="当前记录编号" />}
          {reference && <WorkbenchReference value={reference.entry_ref} label="对比基准编号" />}
          {entry && (
            <dl className="dh-detail-meta">
              <div>
                <dt>排产时的正式计划</dt>
                <dd>
                  {entry.baseline.version === null
                    ? '版本未记录'
                    : entry.baseline.version === 0
                      ? '当时无正式计划'
                      : '第 ' + entry.baseline.version + ' 版'}
                </dd>
              </div>
              <div>
                <dt>应排需求</dt>
                <dd>{number(entry.scope.demand_hours, '小时', 3)}</dd>
              </div>
              <div>
                <dt>时间来源</dt>
                <dd>{timeBasisLabels[entry.time_basis] || (entry.time_basis === null ? '未记录' : '其他时间来源')}</dd>
              </div>
              <div>
                <dt>保存来源</dt>
                <dd>{savedSourceLabels[entry.source.kind]}</dd>
              </div>
            </dl>
          )}
        </>
      )}
    </details>
  );
}
function Details({ data, onQuery, onOpen, busy, onEndComparison, conditionsOpen, onConditionsToggle }) {
  const entry = data.selection.entry,
    reference = data.selection.reference;
  if (!entry || (reference && reference.entry_ref === entry.entry_ref))
    return (
      <div className="dh-selection-prompt" data-history-detail-title tabIndex={-1} aria-label="记录详情">
        {reference ? (
          <>
            <span>对比基准：{reference.label}，请选择另一条记录。</span>
            <C.Button disabled={busy} onClick={onEndComparison}>
              结束对比
            </C.Button>
          </>
        ) : (
          '选择记录查看结果'
        )}
      </div>
    );
  // 每条记录都按请求的指标键交出定型指标对象（不可用的也带状态与原因），按请求键直接读。
  const definitions = data.metric_definitions.filter((definition) => data.filters.metric_keys.includes(definition.key)),
    compare = reference !== null;
  const configurations = data.comparison.configurations,
    configurationChanged = configurations.summary.different + configurations.summary.unknown > 0;
  return (
    <section
      className="dh-detail"
      aria-label="记录详情"
      aria-busy={busy || undefined}
      data-history-detail={entry.entry_ref}
    >
      <EntryIdentity entry={entry} reference={reference} onEndComparison={onEndComparison} busy={busy} />
      {compare && <Conclusion comparison={data.comparison} definitions={definitions} />}
      <MetricTable
        entry={entry}
        reference={reference}
        definitions={definitions}
        comparison={data.comparison}
        compare={compare}
      />
      <div className="dh-next-step">
        <h4>下一步</h4>
        <Navigation entry={entry} onOpen={onOpen} busy={busy} />
      </div>
      {compare && (
        <>
          <details
            className="dh-condition-details"
            open={conditionsOpen}
            onToggle={(event) => onConditionsToggle(event.currentTarget.open)}
          >
            <summary>生产条件详情 · {data.comparison.conditions.page.total} 项</summary>
            <Conditions value={data.comparison.conditions} onQuery={onQuery} busy={busy} />
          </details>
          {data.comparison.objective && data.comparison.objective.state !== 'equal' && (
            <details className="dh-condition-details">
              <summary>优化目标详情</summary>
              <PairRows
                rows={[data.comparison.objective]}
                categories={data.comparison.configurations.categories}
                label="优化目标"
              />
            </details>
          )}
          {configurations.rows.length > 0 && (
            <details className="dh-condition-details">
              <summary>
                {configurationChanged ? (
                  <>
                    排产算法设置变化 {configurations.summary.different} 项 · 待确认 {configurations.summary.unknown} 项
                  </>
                ) : (
                  <>相同排产算法设置 · {configurations.summary.equal} 项</>
                )}
              </summary>
              <PairRows
                rows={configurations.rows.filter((row) =>
                  configurationChanged ? row.state !== 'equal' : row.state === 'equal',
                )}
                categories={configurations.categories}
                label={configurationChanged ? '排产算法设置变化' : '相同排产算法设置'}
              />
              {configurationChanged && configurations.summary.equal > 0 && (
                <details>
                  <summary>相同排产算法设置 · {configurations.summary.equal} 项</summary>
                  <PairRows
                    rows={configurations.rows.filter((row) => row.state === 'equal')}
                    categories={configurations.categories}
                    label="相同排产算法设置"
                  />
                </details>
              )}
            </details>
          )}
        </>
      )}
      {definitions.some(A.windowMetric) && (
        <details className="dh-condition-details">
          <summary>统计时段与资源范围</summary>
          <ResourceWindow entry={entry} label="当前记录" definitions={definitions} />
          {reference && <ResourceWindow entry={reference} label="对比基准" definitions={definitions} />}
        </details>
      )}
    </section>
  );
}
const DecisionHistoryDetails = { Details, Sources };
export { DecisionHistoryDetails, Details, Sources };
export default DecisionHistoryDetails;
