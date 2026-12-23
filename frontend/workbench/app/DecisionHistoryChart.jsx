import React from './shared/runtime/react.js';
import F from './WorkbenchFormat.js';
import { instant } from './PointGanttModel.js';
import A from './DecisionHistoryAPI.js';
import WorkbenchTerms from './WorkbenchTerms.js';

const known = (value) => typeof value === 'number' && Number.isFinite(value);
const hasValue = (metric) => known(metric.value) && metric.state !== 'unavailable';
function valueText(metric, definition) {
  return hasValue(metric)
    ? A.numberText(metric.value, metric.unit, definition.precision)
    : metric.state === 'not_applicable'
      ? '不适用'
      : '待确认';
}
function missingText(metric, definition) {
  const state =
    metric.state === 'not_applicable'
      ? '不适用'
      : metric.state === 'partial' || (metric.reason && metric.reason.code === 'delivery_evidence_incomplete')
        ? '资料不全'
        : metric.reason && ['history_result_missing', 'not_recorded'].includes(metric.reason.code)
          ? '未保存结果'
          : '资料缺项';
  const member = WorkbenchTerms.member_units[metric.member_unit];
  const partial =
    metric.known_count > 0 && known(metric.known_subtotal)
      ? '已知 ' +
        A.numberText(metric.known_subtotal, metric.unit, definition.precision) +
        '，另有 ' +
        metric.unknown_count +
        ' ' +
        member +
        '待确认'
      : metric.unknown_count > 0
        ? metric.unknown_count + ' ' + member + '待确认'
        : '';
  return [state, metric.reason && metric.reason.message, partial].filter(Boolean).join('；');
}
function pointText(point, metricKey, definition, entry) {
  const metric = point.metrics[metricKey],
    resourceWindow = point.resource_window;
  const baseline = A.comparisonBaselineLabel(metric, entry.source_kind);
  return (
    point.label +
    '；' +
    (point.occurred_at === null
      ? '发生时间未记录'
      : F.dateTime(point.occurred_at, { seconds: true, fractions: true })) +
    '；共 ' +
    F.number(point.scope.batch_count, { digits: 0 }) +
    ' 批' +
    '；' +
    F.number(point.scope.operation_count, { digits: 0 }) +
    ' 道工序' +
    '；' +
    definition.label +
    '：' +
    valueText(metric, definition) +
    (baseline ? '；对照基准：' + baseline : '') +
    (!hasValue(metric)
      ? '；' + missingText(metric, definition)
      : metric.unknown_count > 0
        ? '；' + metric.unknown_count + ' 项待确认'
        : '') +
    (A.windowMetric(definition)
      ? '；统计时间：' + F.dateTime(resourceWindow.start) + ' 至 ' + F.dateTime(resourceWindow.end) + '（不含结束）'
      : '') +
    (point.range_changed ? '；业务范围或资源窗口变化' : '')
  );
}
function valueDomain(values, integer) {
  const max = Math.max(0, ...values),
    step = integer ? Math.max(1, Math.ceil(max / 4)) : max / 4;
  return { min: 0, max: integer ? Math.ceil(max / step) * step : max, step };
}
const ticks = (domain) =>
  domain.max === 0
    ? [0]
    : Array.from({ length: Math.round(domain.max / domain.step) + 1 }, (_, index) => index * domain.step);
function prepare(data, metricKey) {
  const points = data.trend.points,
    definition = data.metric_definitions.find((item) => item.key === metricKey);
  const entries = new Map(data.entries.map((entry) => [entry.entry_ref, entry])),
    indexes = new Map(),
    labels = new Map(),
    units = new Map();
  const plotted = [],
    missing = [],
    untimed = [],
    untimedPrefix = [0],
    changedPrefix = [0],
    missingPrefix = [0];
  points.forEach((point, index) => {
    const metric = point.metrics[metricKey],
      timed = known(instant(point.occurred_at)),
      value = hasValue(metric);
    indexes.set(point.entry_ref, index);
    labels.set(point.entry_ref, pointText(point, metricKey, definition, entries.get(point.entry_ref)));
    untimedPrefix.push(untimedPrefix[index] + Number(!timed));
    changedPrefix.push(
      changedPrefix[index] + Number(index > 0 && !A.sameMetricDefinition(points[index - 1].metrics[metricKey], metric)),
    );
    missingPrefix.push(missingPrefix[index] + Number(!value));
    if (!value) missing.push(point);
    else if (!timed) untimed.push(point);
    else {
      plotted.push(point);
      if (!units.has(metric.unit)) units.set(metric.unit, []);
      units.get(metric.unit).push({ point, index });
    }
  });
  const series = [];
  let hasGaps = false;
  for (const [unit, records] of units) {
    const unitPoints = records.map((record) => record.point),
      segments = [];
    for (let index = 1; index < records.length; index++) {
      const from = records[index - 1].index,
        to = records[index].index;
      if (untimedPrefix[to + 1] - untimedPrefix[from] || changedPrefix[to + 1] - changedPrefix[from + 1]) continue;
      segments.push({ from: index - 1, to: index, gap: missingPrefix[to] - missingPrefix[from + 1] });
    }
    const gaps = segments.filter((segment) => segment.gap > 0),
      domain = valueDomain(
        unitPoints.map((point) => point.metrics[metricKey].value),
        definition.precision === 0 && unit !== '%',
      );
    const y = (value) => (domain.max === 0 ? 210 : 210 - (value / domain.max) * 180);
    const tickRows = ticks(domain).map((value) => ({
      value,
      y: y(value),
      title: A.numberText(value, unit, definition.precision),
      text:
        unit === '%'
          ? F.percent(value, { digits: definition.precision, trim: true })
          : F.number(value, { digits: definition.precision, trim: true }),
    }));
    series.push({
      unit,
      points: unitPoints,
      segments,
      gaps,
      ticks: tickRows,
      ys: unitPoints.map((point) => y(point.metrics[metricKey].value)),
    });
    hasGaps = hasGaps || gaps.length > 0;
  }
  return { points, definition, entries, indexes, labels, plotted, missing, untimed, series, hasGaps };
}
function Chart({ data, metricKey, selectedEntryRef, onSelect, busy = false, missingOpen = false, onMissingToggle }) {
  const id = React.useId(),
    prepared = React.useMemo(() => prepare(data, metricKey), [data, metricKey]);
  const { points, definition, entries, indexes, labels, plotted, missing, untimed, series, hasGaps } = prepared;
  const selectedIndex = indexes.get(selectedEntryRef) ?? -1,
    selected = points[selectedIndex];
  const selectedBaseline = selected
    ? A.comparisonBaselineLabel(selected.metrics[metricKey], entries.get(selected.entry_ref).source_kind)
    : null;
  function choose(index, reveal = false) {
    if (!busy && points[index]) onSelect(entries.get(points[index].entry_ref), reveal);
  }
  function keyboard(event) {
    if (event.defaultPrevented || busy || !points.length || event.altKey || event.ctrlKey || event.metaKey) return;
    const button = event.target && event.target.closest && event.target.closest('[data-dh-chart-choice]');
    if (event.target && event.target !== event.currentTarget && !button) return;
    const current = button ? (indexes.get(button.getAttribute('data-dh-chart-choice')) ?? -1) : selectedIndex;
    let next;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = Math.min(current + 1, points.length - 1);
    else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp')
      next = current < 0 ? points.length - 1 : Math.max(current - 1, 0);
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = points.length - 1;
    else if (event.key === 'Enter') next = current < 0 ? 0 : current;
    else return;
    event.preventDefault();
    choose(next, event.key === 'Enter');
  }
  return (
    <figure
      className="dh-chart"
      data-dh-chart-metric={metricKey}
      data-dh-chart-timeline={data.filters.timeline}
      aria-busy={busy}
    >
      <div className="dh-chart-head">
        <figcaption className="dh-chart-caption" id={id + '-caption'}>
          {definition.label}
        </figcaption>
        <span className="dh-muted">
          本页 {points.length} 条记录 · 图中 {plotted.length} 条有数值
        </span>
      </div>
      <p className="dh-chart-note">有数值的记录 · 按发生顺序排列</p>
      {series.length > 1 && <p className="dh-chart-note">记录单位不同，各图保留对应单位的原值。</p>}
      <div
        className="dh-chart-keyboard"
        role="group"
        tabIndex={0}
        aria-labelledby={id + '-caption'}
        aria-describedby={id + '-keys ' + id + '-selected'}
        aria-disabled={busy || undefined}
        onKeyDown={keyboard}
      >
        {series.map(({ unit, points: unitPoints, segments, gaps, ticks, ys }) => {
          return (
            <div className="dh-chart-series" key={unit} data-metric-unit={unit}>
              {unit && <div className="dh-chart-unit">{unit === '%' ? '百分比（%）' : unit}</div>}
              <div className="dh-chart-scroll" data-wb-scroll-key={'decision-history-chart:' + unit}>
                <div className="dh-chart-plot">
                  <div className="dh-chart-y-axis" aria-hidden="true">
                    {ticks.map((tick) => (
                      <span key={tick.value} style={{ top: tick.y }} title={tick.title}>
                        {tick.text}
                      </span>
                    ))}
                  </div>
                  <div className="dh-chart-grid" style={{ minWidth: unitPoints.length * 80 }}>
                    <div className="dh-chart-gridlines" aria-hidden="true">
                      {ticks.map((tick) => (
                        <span key={tick.value} style={{ top: tick.y }} />
                      ))}
                    </div>
                    <svg
                      className="dh-chart-lines"
                      viewBox={'0 0 ' + unitPoints.length * 100 + ' 220'}
                      preserveAspectRatio="none"
                      aria-hidden="true"
                    >
                      {segments.map((segment) => (
                        <line
                          key={segment.to}
                          data-from-entry={unitPoints[segment.from].entry_ref}
                          data-to-entry={unitPoints[segment.to].entry_ref}
                          data-gap-count={segment.gap}
                          x1={segment.from * 100 + 50}
                          y1={ys[segment.from]}
                          x2={segment.to * 100 + 50}
                          y2={ys[segment.to]}
                          vectorEffect="non-scaling-stroke"
                        />
                      ))}
                    </svg>
                    <div
                      className="dh-chart-records"
                      style={{ gridTemplateColumns: 'repeat(' + unitPoints.length + ', minmax(80px, 1fr))' }}
                    >
                      {unitPoints.map((point, index) => (
                        <button
                          type="button"
                          className="dh-chart-entry"
                          key={point.entry_ref}
                          data-dh-chart-choice={point.entry_ref}
                          data-entry-ref={point.entry_ref}
                          data-metric-value={point.metrics[metricKey].value}
                          data-metric-version={point.metrics[metricKey].metric_version}
                          data-metric-scope={point.metrics[metricKey].scope}
                          aria-pressed={point.entry_ref === selectedEntryRef}
                          disabled={busy}
                          title={labels.get(point.entry_ref)}
                          aria-label={labels.get(point.entry_ref)}
                          onClick={() => choose(indexes.get(point.entry_ref), true)}
                        >
                          <span className="dh-chart-point-space" style={{ '--dh-point-y': ys[index] + 'px' }}>
                            <span className="dh-chart-value">{valueText(point.metrics[metricKey], definition)}</span>
                            <span className="dh-chart-point" aria-hidden="true" />
                          </span>
                          <span className="dh-chart-label">{point.label}</span>
                          <span className="dh-chart-scale">
                            {'共 ' + F.number(point.scope.batch_count, { digits: 0 }) + ' 批'}
                          </span>
                        </button>
                      ))}
                    </div>
                    {gaps.length > 0 && (
                      <div className="dh-chart-gap-notes">
                        {gaps.map((segment) => (
                          <span
                            key={segment.to}
                            style={{
                              left: (segment.to / unitPoints.length) * 100 + '%',
                              width: 100 / unitPoints.length + '%',
                            }}
                          >
                            {segment.gap} 条待确认／不适用
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              </div>
            </div>
          );
        })}
        {plotted.length === 0 && <p className="dh-chart-note">本页没有可绘制的数值</p>}
        {hasGaps && <p className="dh-chart-note">虚线跨过待确认记录。</p>}
        <div className="dh-chart-selected" id={id + '-selected'} aria-live="polite">
          {selected ? (
            <>
              <div>
                <small className="dh-muted">当前记录</small>
                <strong>{selected.label}</strong>
                <p className="dh-note">
                  {selected.occurred_at === null
                    ? '发生时间未记录'
                    : F.dateTime(selected.occurred_at, { seconds: true, fractions: true })}{' '}
                  · {F.number(selected.scope.batch_count, { digits: 0 }) + ' 批'} /{' '}
                  {F.number(selected.scope.operation_count, { digits: 0 }) + ' 道工序'}
                </p>
                {selectedBaseline && <p className="dh-note">{'对照基准：' + selectedBaseline}</p>}
              </div>
              <strong className="dh-chart-selected-value">
                {definition.label}：{valueText(selected.metrics[metricKey], definition)}
              </strong>
              {!hasValue(selected.metrics[metricKey]) && (
                <p className="dh-chart-selected-reason">{missingText(selected.metrics[metricKey], definition)}</p>
              )}
            </>
          ) : (
            <p className="dh-note">选择记录查看结果。</p>
          )}
        </div>
        {missing.length > 0 && (
          <details
            className="dh-chart-missing"
            open={missingOpen}
            onToggle={(event) => onMissingToggle && onMissingToggle(event.currentTarget.open)}
          >
            <summary>另外 {missing.length} 条结果待确认／不适用</summary>
            <div className="dh-chart-missing-list">
              {missing.map((point) => (
                <button
                  type="button"
                  className="dh-chart-missing-entry"
                  key={point.entry_ref}
                  data-dh-chart-choice={point.entry_ref}
                  data-entry-ref={point.entry_ref}
                  aria-pressed={point.entry_ref === selectedEntryRef}
                  disabled={busy}
                  title={labels.get(point.entry_ref)}
                  onClick={() => choose(indexes.get(point.entry_ref), true)}
                >
                  <span>
                    {point.label}
                    <small>
                      {point.occurred_at === null
                        ? '发生时间未记录'
                        : F.dateTime(point.occurred_at, { seconds: true, fractions: true })}
                    </small>
                  </span>
                  <span>
                    {definition.label}：{valueText(point.metrics[metricKey], definition)}
                    <small>{missingText(point.metrics[metricKey], definition)}</small>
                  </span>
                  <span>查看</span>
                </button>
              ))}
            </div>
          </details>
        )}
        {untimed.length > 0 && (
          <section className="dh-chart-untimed" aria-label="发生时间未记录的历史条目">
            <h4>发生时间未记录</h4>
            <div className="dh-chart-missing-list">
              {untimed.map((point) => (
                <button
                  type="button"
                  className="dh-chart-missing-entry"
                  key={point.entry_ref}
                  data-dh-chart-choice={point.entry_ref}
                  data-entry-ref={point.entry_ref}
                  aria-pressed={point.entry_ref === selectedEntryRef}
                  disabled={busy}
                  title={labels.get(point.entry_ref)}
                  onClick={() => choose(indexes.get(point.entry_ref), true)}
                >
                  <span>
                    {point.label}
                    <small>发生时间未记录</small>
                  </span>
                  <span>
                    {definition.label}：{valueText(point.metrics[metricKey], definition)}
                  </span>
                  <span>查看</span>
                </button>
              ))}
            </div>
          </section>
        )}
        <p className="wb-visually-hidden" id={id + '-keys'}>
          方向键切换记录，Home / End 选择首末条，Enter 查看当前记录。
        </p>
      </div>
    </figure>
  );
}
const DecisionHistoryChart = { Chart };
export { DecisionHistoryChart, Chart };
export default DecisionHistoryChart;
