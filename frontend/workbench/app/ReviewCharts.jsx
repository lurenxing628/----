import React from './shared/runtime/react.js';
import { Button, EmptyState, Pager } from './ResourceControls.jsx';
import { Table } from './ReportTable.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import { DistributionChart, TrendChart, resourceColumns } from './ReviewChartViews.jsx';
import { noFeedback } from './ReportEvidence.jsx';

const title = '趋势、偏差与资源分析';
const resourceKey = (row) => row.resource_ref || 'unassigned';
function insightHours(value) {
  const hours = WorkbenchFormat.hoursWithTitle(value);
  return <span title={hours.title}>{hours.text}</span>;
}

// disabled：报表读取进行中或还没有当前结果；按资源筛选和资源工时翻页要接着当前结果，这时不放开。
function ResourceHours({ data, onSelect, view, onChange, loading, disabled }) {
  const { kind, page } = view;
  const hasResult = Boolean(data);
  const rows = data ? data.resources[kind === 'machine' ? 'machines' : 'people'] : [],
    pages = Math.max(1, Math.ceil(rows.length / 6));
  const current = Math.min(page, pages),
    maximum = Math.max(1, ...rows.map((row) => row.known_effective_processing_hours || 0));
  const visible = rows.slice((current - 1) * 6, current * 6);
  const field = kind === 'machine' ? 'actual_machine_ref' : 'actual_operator_ref';
  const activeActualRef = data ? data.scope[field] : null;
  const selectedRow = visible.find((row) => resourceKey(row) === activeActualRef);
  const toggle = (row) => {
    onSelect({ [field]: row === selectedRow ? null : resourceKey(row) });
  };
  return (
    <section className="er-section er-resource-hours" aria-label="实际资源工时">
      <div className="rw-section-heading">
        <h3>实际资源工时</h3>
        <div className="seg" role="group" aria-label="资源工时类型">
          {[
            ['machine', '设备'],
            ['operator', '人员'],
          ].map(([key, label]) => (
            <Button
              key={key}
              aria-pressed={kind === key}
              className={'seg-btn' + (kind === key ? ' on' : '')}
              onClick={() => onChange({ kind: key, page: 1 })}
            >
              {label}
            </Button>
          ))}
        </div>
      </div>
      <div className="er-resource-list">
        {visible.map((row) => {
          const refKey = resourceKey(row),
            active = row === selectedRow;
          const incomplete = row.unknown_hour_events > 0;
          const hours = WorkbenchFormat.hoursWithTitle(
            incomplete ? row.known_effective_processing_hours : row.effective_processing_hours,
          );
          const tip = incomplete
            ? '已知小计 ' + hours.title + '；待补 ' + row.unknown_hour_events + ' 条'
            : '有效工时 ' + hours.title;
          return (
            <div
              className="er-resource-row"
              key={refKey}
              data-resource-ref={refKey}
              data-active={active ? 'true' : undefined}
            >
              <Button
                className="lnk er-resource-name"
                aria-pressed={active}
                disabled={disabled}
                onClick={() => toggle(row)}
              >
                {row.resource_label}
              </Button>
              <Button
                className="er-resource-bar"
                aria-label={(active ? '取消按实际资源筛选 ' : '按实际资源筛选 ') + row.resource_label}
                aria-pressed={active}
                disabled={disabled}
                onClick={() => toggle(row)}
                title={tip}
              >
                {row.known_effective_processing_hours !== null && (
                  <i
                    aria-hidden="true"
                    style={{ width: (row.known_effective_processing_hours / maximum) * 100 + '%' }}
                  />
                )}
              </Button>
              <span className="er-resource-value" title={hours.title}>
                {incomplete
                  ? '总工时未知 · 已知小计 ' + hours.text + ' · 待补 ' + row.unknown_hour_events + ' 条'
                  : hours.text}
              </span>
            </div>
          );
        })}
        {!rows.length && (loading || hasResult) && (
          <EmptyState
            kind={loading ? 'loading' : 'empty'}
            title={loading ? '正在加载...' : '当前范围没有资源工时记录'}
          />
        )}
      </div>
      <Pager
        page={data ? current : page}
        pages={data ? pages : undefined}
        total={data ? rows.length : undefined}
        size={6}
        unit="组"
        label="资源工时"
        disabled={disabled}
        onPage={(number) => onChange({ kind, page: number })}
      />
      <p className="er-method">
        点击资源按实际报工精准筛选明细与导出；再次点击已选资源可取消该维筛选，切换设备/人员可叠加筛选。
      </p>
      {!loading && hasResult && (
        <Table
          selectedRow={selectedRow}
          data={{ topic: kind === 'machine' ? 'machines' : 'people', rows: visible, columns: resourceColumns() }}
          title={kind === 'machine' ? '当前筛选范围的设备工时' : '当前筛选范围的人员工时'}
        />
      )}
    </section>
  );
}

// expanded：执行复盘页把图表当主体，直接展开，不再折叠；报表中心仍是可折叠的辅助区。
// data 是展示用的报表结果（读取期间是上一次读回的）；disabled 时钻取明细、按资源筛选与资源工时翻页都不放开。
// onChange 只报用户点开或收起：open 由渲染设定（恢复展开）时也会触发 toggle 事件，与 open 相同的不报。
function Charts({
  data,
  open,
  onChange,
  onDrill,
  onActualResource,
  resourceView,
  onResourceView,
  expanded = false,
  loading,
  disabled,
}) {
  const toggle = (event) => {
    if (event.currentTarget.open !== open) onChange(event.currentTarget.open);
  };
  if (!expanded && !open)
    return (
      <details className="er-chart-disclosure" open={open} onToggle={toggle}>
        <summary>{title}</summary>
      </details>
    );
  const hasResult = Boolean(data);
  const insights = data ? data.charts.insights : null;
  const points = data
    ? data.charts.trend.map((row) => ({
        time: new Date(row.date + 'T00:00:00').getTime(),
        label: row.date,
        planned: row.planned,
        actual: row.actual,
      }))
    : [];
  let hasDistributionData = false;
  const items = (rows, tone) =>
    rows.map((row) => {
      if (row.count > 0) hasDistributionData = true;
      return { ...row, id: row.label, tone };
    });
  const finish = data ? items(data.charts.finish, 'info') : [];
  const aging = data ? items(data.charts.aging, 'warning') : [];
  const bothDistributionsEmpty = hasResult && !loading && !hasDistributionData;
  const body = (
    <>
      <div className="er-overview-grid">
        <section className="er-section er-trend">
          <h3>计划与实际累计完工</h3>
          <TrendChart points={points} label="范围内工序累计完工" loading={loading} hasResult={hasResult} />
        </section>
        <section className="er-section er-insights">
          <h3>记录要点</h3>
          {insights && (
            <>
              <p>
                已确认晚完成 {insights.finish_late} 道；到期未确认 {insights.unclosed_due} 道。
              </p>
              <p>逐次报工 {insights.production_reports} 条。</p>
              {!noFeedback(insights) && (
                <p>
                  {insights.processing_hours_applicable === false ? (
                    '有效加工工时 不适用（外协工序不计有效工时）。'
                  ) : insights.unknown_hour_events > 0 ? (
                    <>
                      有效加工工时 {insightHours(insights.effective_processing_hours)}；已知小计{' '}
                      {insightHours(insights.known_effective_processing_hours)}；工时未知 {insights.unknown_hour_events}{' '}
                      条。
                    </>
                  ) : (
                    <>有效加工工时 {insightHours(insights.effective_processing_hours)}。</>
                  )}
                </p>
              )}
              <div className="rw-actions">
                {[
                  ['finish_late', '晚完成明细'],
                  ['unclosed', '未确认明细'],
                  [data.scope.focus, '工序明细'],
                ].map(([focus, label]) => (
                  <Button
                    key={label}
                    icon="arrow-right"
                    disabled={disabled}
                    onClick={() => onDrill('delivery', { focus })}
                  >
                    {label}
                  </Button>
                ))}
              </div>
            </>
          )}
        </section>
      </div>
      <div className="er-distribution-grid">
        <DistributionChart items={finish} label="已确认整道完工偏差" loading={loading} hasResult={hasResult} />
        <DistributionChart items={aging} label="到期未确认已过时长" loading={loading} hasResult={hasResult} />
      </div>
      <p className="er-method">按当前完工记录汇总每日累计完工数；待确认时长从计划完工时间起计算。</p>
      <ResourceHours
        data={data}
        loading={loading}
        disabled={disabled}
        onSelect={onActualResource}
        view={resourceView}
        onChange={onResourceView}
      />
    </>
  );
  if (expanded)
    return (
      <section
        className="er-chart-disclosure er-chart-expanded"
        data-expanded="true"
        data-distributions-empty={bothDistributionsEmpty ? 'true' : undefined}
        aria-label={title}
      >
        <h3 className="er-chart-title">{title}</h3>
        {body}
      </section>
    );
  return (
    <details className="er-chart-disclosure" open={open} onToggle={toggle}>
      <summary>{title}</summary>
      {body}
    </details>
  );
}

const ReviewCharts = Charts;

export { ReviewCharts, Charts, ResourceHours };
export default ReviewCharts;
