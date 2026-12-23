import React from './shared/runtime/react.js';
import A from './DecisionHistoryAPI.js';
import C from './RunHistoryControls.jsx';
import F from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { deltaText } from './RunDecisionMetrics.jsx';
import { Pager } from './ResourceControls.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';

const savedSourceLabels = { run: '排产归档', trial: '试调归档' };
const pairLabels = { equal: '相同', different: '有变化', unknown: '待确认' };
const gateLabels = {
  comparable: '可按相同口径对照',
  different_conditions: '生产条件有变化',
  different_objective: '优化目标有变化',
  different_coverage: '统计范围或容量分母有变化',
  different_version: '指标版本或单位有变化',
  unavailable: '必要资料缺项',
};
const directionLabels = { better: '改善', worse: '变差', equal: '持平', neutral: '观测差值' };
const timeBasisLabels = {
  accepted_at_factory_local: '排产受理时间（工厂本地）',
  adopted_at_factory_local: '采用时间（工厂本地）',
  committed_at_utc_to_factory_local: '回执提交时间（UTC 转工厂本地）',
};
const fieldLabels = Object.freeze({
  availability: '资料可用性',
  start_date: '排产起日',
  end_date: '排产止日',
  ready_check: '齐套检查',
  material_strategy: '物料齐套规则',
  hold_window: '不重排时段',
  missing_resource_policy: '缺设备人员规则',
  completed_policy: '执行记录规则',
  quantity: '数量',
  due_date: '交期',
  priority: '优先级',
  ready_status: '齐套状态',
  ready_date: '齐套日期',
  status: '状态',
  piece_id: '分件编号',
  seq: '工序顺序',
  source: '安排类型',
  op_type_id: '工种',
  setup_hours: '准备定额',
  unit_hours: '单件加工定额',
  machine_id: '指定设备',
  operator_id: '指定人员',
  supplier_id: '外协供应商',
  ext_days: '外协周期',
  target_quantity: '目标数量',
  remaining_quantity: '剩余数量',
  objective: '优化目标',
  search_depth_tier: '搜索深度',
  batch_member: '所选批次成员',
  operation_member: '应排工序成员',
  frozen_member: '不重排时段成员',
  part_no: '所属零件',
  sort_strategy: '排产规则',
  priority_weight: '优先级权重',
  due_weight: '交期权重',
  ready_weight: '齐套权重',
  dispatch_mode: '工序派工方式',
  dispatch_rule: '工序派工规则',
  auto_assign_enabled: '未指定设备或人员时，系统自动分配',
  algo_mode: '算法模式',
  graph_analysis_mode: '工序图分析',
  objective_name: '目标名称',
  primary_objective: '主目标',
  target_objectives: '同时探索方向',
  material_ref: '物料标识',
  available_qty: '可用量',
  required_qty: '需求量',
  use_operation_ref: '用料工序',
  reviewed_quantity: '已核对批次数量',
  quantity_review_required: '待重新核对用料',
  end_sequence: '外协段末序',
  group_ref: '外协段标识',
  merge_mode: '外协周期计算方式',
  sequence: '外协工序序号',
  start_sequence: '外协段首序',
  total_days: '整段周期（天）',
  supplier_facts: '供应商资料',
  default_days: '默认外协周期（天）',
  internal_work_type_eligible: '工种可用于自制',
  resource_ref: '资源标识',
  work_type_ref: '设备支持工种',
  work_type_eligible: '人员具备该工种资格',
  max_concurrent_machines: '同时看机上限',
  authorization: '人员设备授权',
  is_primary: '主操设备',
  skill_rank: '技能等级序位',
  effective_hours: '当日有效工时',
  allow_normal: '允许普通件',
  allow_urgent: '允许急件',
  efficiency: '时段效率',
  end: '窗口结束',
  start: '窗口开始',
  pinned: '批次钉死',
  execution_state: '执行状态',
  first_actual_start: '首次实际开工时间',
  confirmed_finish: '已确认完工时间',
  known_completed_quantity: '已知累计完工数量',
  quantity_complete: '报工数量已达目标',
  records_complete: '报工必填项已齐全',
  target_basis: '目标数量依据',
  finish_estimate: '预计完工时间',
  open_pause_ref: '开放暂停编号',
  open_pause_at: '暂停时间',
  actual_start: '实际开始时间',
  actual_end: '实际结束时间',
  actual_machine_ref: '实际设备',
  actual_operator_ref: '实际人员',
  completed_quantity: '本次报工完工数量',
  effective_processing_hours: '本次有效加工工时',
  reserved_wall_hours: '正式安排占用时长（自然小时）',
  end_time: '正式安排结束',
  start_time: '正式安排开始',
});
const scoreFieldLabels = Object.freeze({
  failed_ops: '未安排工序',
  overdue_count: '算法超期批次',
  total_tardiness_hours: '算法总拖期',
  weighted_tardiness_hours: '算法加权拖期',
  makespan_hours: '已排跨度',
  changeover_count: '算法工种切换',
});
const number = (value, unit, precision = 0) => A.numberText(value, unit, precision);
const localTime = (value) => (value === null ? '未记录' : F.dateTime(value, { seconds: true, fractions: true }));
function Reason({ value }) {
  return value ? <p className="dh-note">{value.message}</p> : null;
}
function Raw({ value }) {
  const text = React.useMemo(() => JSON.stringify(value, null, 2), [value]);
  return <pre className="dh-saved-value">{text}</pre>;
}
// 文本取值按字段查词表（WorkbenchTerms.condition_value）：受控枚举显示中文，图号、分件编号等自由文本照原值。
function SavedSide({ value, row }) {
  const saved = value.value,
    field = row.field;
  const preview = !value.present
    ? '未保存'
    : value.state !== 'known'
      ? '待确认'
      : field === 'hold_window'
        ? WorkbenchTerms.hold_window(saved)
        : row.entity.key === 'objective' && field === 'objective'
          ? WorkbenchTerms.condition_value('objective', saved.name) +
            '（评分顺序：' +
            saved.field_order.map((item) => scoreFieldLabels[item]).join(' → ') +
            '）'
          : saved === null
            ? '空值'
            : saved === false
              ? '否'
              : saved === true
                ? '是'
                : field === 'target_objectives'
                  ? saved.map((item) => WorkbenchTerms.condition_value(field, item)).join(' · ')
                  : saved === ''
                    ? '空文本'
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
            {reference ? '记录对照' : entry.label}
          </h3>
          {!reference && (
            <p className="dh-note">
              {A.sourceLabel(entry)} · {localTime(entry.occurred_at)} · {A.stateLabel(entry.state)}
            </p>
          )}
        </div>
        <div className="dh-selected-scope">
          {number(entry.scope.batch_count, '批次')} · {number(entry.scope.operation_count, '工序')}
          <span className="dh-quantity">
            批次原数量合计 {A.metricText(entry.scope.batch_quantity, { precision: 0 })}
          </span>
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
            <small>对照记录</small>
            <strong>{reference.label}</strong>
            <span>
              {localTime(reference.occurred_at)} · {A.sourceLabel(reference)}
            </span>
          </span>
          <C.Button disabled={busy} onClick={onEndComparison}>
            结束对照
          </C.Button>
        </div>
      )}
      {entry.source.reason && <Reason value={entry.source.reason} />}
    </div>
  );
}
function MetricValue({ value, definition, sourceKind }) {
  const baseline = A.comparisonBaselineLabel(value, sourceKind);
  return (
    <>
      <strong className="dh-metric-value">{A.metricText(value, definition)}</strong>
      {value.value === null && value.known_count > 0 && value.known_subtotal !== null && (
        <p className="dh-note">已知小计 {A.numberText(value.known_subtotal, value.unit, definition.precision)}</p>
      )}
      {(!['full_admission', 'full_candidate'].includes(value.scope) || value.unknown_count > 0) && (
        <p className="dh-metric-scope">
          {WorkbenchTerms.metric_scopes[value.scope]}
          {value.unknown_count > 0 && ' · 另有 ' + value.unknown_count + ' 项待确认'}
        </p>
      )}
      {baseline && (
        <p className="dh-note" data-comparison-baseline={value.comparison_baseline || 'missing'}>
          {'对照基准：' + baseline}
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
      <table className="wb-table" aria-label="历史指标原值">
        <caption className="wb-visually-hidden">历史指标原值与对照</caption>
        <thead>
          <tr>
            <th scope="col">结果指标</th>
            <th scope="col">当前记录</th>
            {compare && (
              <>
                <th scope="col">对照记录</th>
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
                  <MetricValue value={selected} definition={definition} sourceKind={entry.source_kind} />
                </td>
                {compare && (
                  <>
                    <td>
                      <MetricValue value={before} definition={definition} sourceKind={reference.source_kind} />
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
  return (
    <div className="dh-resource-context">
      <h4>{label}统计时间</h4>
      <p>
        {localTime(value.start)} 至 {localTime(value.end)}
        <small className="dh-note">（含开始、不含结束）</small>
      </p>
      <p className="dh-note">
        {value.mode === 'absolute' ? '共同起止时间' : '各记录起点起 ' + number(value.days, '天')} · 设备{' '}
        {value.cohort.machine_count === null ? '未知' : value.cohort.machine_count} · 人员{' '}
        {value.cohort.operator_count === null ? '未知' : value.cohort.operator_count}
      </p>
      <Reason value={value.reason} />
      {metrics.length > 0 && (
        <div
          className="wb-table-frame dh-gate-table"
          data-sticky-head
          data-wb-scroll-key={'decision-history-resource:' + label}
          tabIndex={0}
          aria-label={label + '资源容量表格滚动区域'}
        >
          <table className="wb-table" aria-label={label + '资源容量与分母'}>
            <caption className="wb-visually-hidden">{label}资源容量与分母</caption>
            <thead>
              <tr>
                <th scope="col">资源</th>
                <th scope="col">窗口班内已占</th>
                <th scope="col">窗口可排总时长</th>
                <th scope="col">待确认工作</th>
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
            <th scope="col">对象</th>
            <th scope="col">条件</th>
            <th scope="col">对照记录</th>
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
        <p>增加的代价：{value.worsened_metric_keys.map((key) => names[key] || '其他指标').join('、')}</p>
      )}
      <ConditionSummary value={comparison.conditions} />
      {comparison.objective && comparison.objective.state !== 'equal' && (
        <p className="dh-note">优化目标{pairLabels[comparison.objective.state]}</p>
      )}
    </div>
  );
}
function Sources({ data, result }) {
  const [open, setOpen] = React.useState(false);
  const entry = data && data.selection.entry,
    reference = data && data.selection.reference;
  const entrySource = React.useMemo(
    () =>
      entry
        ? {
            identity: entry.identity,
            times: entry.times,
            baseline: entry.baseline,
            source: entry.source,
            scope: entry.scope,
            reading_context: entry.reading_context,
            metrics: entry.metrics,
            issues: entry.issues,
          }
        : null,
    [entry],
  );
  const referenceSource = React.useMemo(
    () =>
      reference
        ? {
            identity: reference.identity,
            times: reference.times,
            source: reference.source,
            scope: reference.scope,
            reading_context: reference.reading_context,
            metrics: reference.metrics,
          }
        : null,
    [reference],
  );
  return (
    <details className="dh-source-details" open={open} onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>数据来源</summary>
      {data && (
        <>
          <div>
            历次排产 {data.totals.run} 次 · 已采用方案 {data.totals.official} 次
          </div>
          <div>刷新时间：{F.dateTime(result.meta.as_of, { seconds: true, fractions: true })}</div>
          <WorkbenchReference value={result.meta.snapshot_ref} label="历史快照" />
          {entry && (
            <dl className="dh-detail-meta">
              <div>
                <dt>原正式基准</dt>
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
                <dd>{timeBasisLabels[entry.time_basis] || (entry.time_basis === null ? '未记录' : '其他计算方式')}</dd>
              </div>
              <div>
                <dt>保存来源</dt>
                <dd>{savedSourceLabels[entry.source.kind]}</dd>
              </div>
            </dl>
          )}
          {open && (
            <div className="dh-source-grid">
              {entrySource && <Raw value={entrySource} />}
              {referenceSource && (
                <>
                  <h4>对照记录来源</h4>
                  <Raw value={referenceSource} />
                </>
              )}
              {entry && reference && (
                <>
                  <h4>条件与指标依据</h4>
                  <Raw value={data.comparison} />
                </>
              )}
            </div>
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
            <span>对照：{reference.label}，请选择另一条记录。</span>
            <C.Button disabled={busy} onClick={onEndComparison}>
              结束对照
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
                    算法设置变化 {configurations.summary.different} 项 · 待确认 {configurations.summary.unknown} 项
                  </>
                ) : (
                  <>相同算法设置 · {configurations.summary.equal} 项</>
                )}
              </summary>
              <PairRows
                rows={configurations.rows.filter((row) =>
                  configurationChanged ? row.state !== 'equal' : row.state === 'equal',
                )}
                categories={configurations.categories}
                label={configurationChanged ? '算法设置变化' : '相同设置'}
              />
              {configurationChanged && configurations.summary.equal > 0 && (
                <details>
                  <summary>相同设置 · {configurations.summary.equal} 项</summary>
                  <PairRows
                    rows={configurations.rows.filter((row) => row.state === 'equal')}
                    categories={configurations.categories}
                    label="相同设置"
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
          <ResourceWindow entry={entry} label="所选" definitions={definitions} />
          {reference && <ResourceWindow entry={reference} label="对照" definitions={definitions} />}
        </details>
      )}
    </section>
  );
}
const DecisionHistoryDetails = { Details, Sources };
export { DecisionHistoryDetails, Details, Sources };
export default DecisionHistoryDetails;
