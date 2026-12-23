import React from './shared/runtime/react.js';
import { Button } from './ResourceControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

// 过程点只来自共同优化存档：每点都有排法计算序号 seq 与指向保存评价范围的 scope_ref；评价范围不知道评分分量时，
// 评分只存未安排工序数，其余分量读出来是 undefined。
const known = (value) => typeof value === 'number';
const phaseText = WorkbenchTerms.search_stage;
const flagsText = (point) => point.flags.map(WorkbenchTerms.process_flag).join('、');
const number = (value) => (known(value) ? WorkbenchFormat.number(value, { digits: 3, trim: true }) : '—');
const seqText = (value) => '第 ' + number(value) + ' 次';
const metricValue = (value, unit) => (known(value) ? number(value) + ' ' + unit : '—');
const scopeLabels = {
  all_batches: '本次参与计算的全部批次',
  completed_batches_only: '本次计算范围内工序已排齐的批次',
  unknown: '未知',
};
const sameScope = (left, right) => left.scope_ref === right.scope_ref;
// 未选状态的两种原因：当前方向没保存来源候选首次发现序号的点，或那个点在改善阶段窗口之外。
const unselectedNotes = {
  anchor_not_saved: '当前方向未保存该候选对应序号的过程点；可拖动记录点、用方向键或点击圆点查看保存点。',
  anchor_after_window:
    '该候选对应过程点位于改善阶段之后，切换到全过程可定位；也可拖动记录点、用方向键或点击圆点查看当前范围的保存点。',
};
// 绘图点上保存的在任方案跨搜索阶段连续显示；评价范围变化处断开另起一段。
function segments(plotted) {
  const groups = [];
  let group = [];
  const finish = () => {
    if (group.length > 1) groups.push(group);
    group = [];
  };
  plotted.forEach(({ point }) => {
    if (group.length && !sameScope(group[group.length - 1], point)) finish();
    group.push(point);
  });
  finish();
  return groups;
}
// 相邻两个绘图点之间真实发生的阶段或评价范围变化。
function markers(plotted) {
  const result = [];
  plotted.forEach(({ point }, index) => {
    if (!index) return;
    const before = plotted[index - 1].point,
      changes = [];
    if (before.phase !== point.phase) changes.push('phase');
    if (!sameScope(before, point)) changes.push('scope');
    if (changes.length) result.push({ before, point, changes });
  });
  return result;
}
function markerText({ before, point, changes }) {
  const descriptions = changes.map((change) =>
    change === 'phase'
      ? '阶段：' + phaseText(before.phase) + ' → ' + phaseText(point.phase)
      : '评价范围：' + sharedScopeText(before.shared_scope) + ' → ' + sharedScopeText(point.shared_scope),
  );
  return seqText(point.seq) + '排法计算；' + descriptions.join('；') + '。';
}
function sharedScopeText(scope) {
  return (
    scopeLabels[scope.objective_scope] +
    '；已安排 ' +
    number(scope.scheduled_operation_count) +
    ' 道工序，已排齐 ' +
    number(scope.complete_batch_count) +
    ' 批；' +
    (scope.is_complete ? '完整安排范围' : '部分安排范围') +
    '；' +
    (scope.components_known ? '评分已知' : '评分缺项')
  );
}
function pointText(point, index, total, definition, observed) {
  return (
    '第 ' +
    (index + 1) +
    ' / ' +
    total +
    ' 个保存点，' +
    seqText(point.seq) +
    '排法计算；' +
    definition.label +
    ' ' +
    metricValue(observed, definition.unit) +
    '；' +
    sharedScopeText(point.shared_scope) +
    '；阶段 ' +
    phaseText(point.phase) +
    (point.flags.length ? '；事件标记：' + flagsText(point) : '') +
    '。'
  );
}
// 曲线可观察的评分分量；名称、单位与评分序号直接用后端交出的评分字段。
const businessMetrics = [
  'overdue_count',
  'total_tardiness_hours',
  'weighted_tardiness_hours',
  'makespan_hours',
  'changeover_count',
];
const savedValue = (point, field) => point.score[field.index];
function pointName(point, index) {
  if (point.flags.includes('first_valid')) return '首个有效方案';
  if (point.flags.includes('final')) return '最终结果';
  if (point.flags.includes('strict_improvement')) return '评分改善';
  return '保存点 ' + (index + 1);
}
// 横轴刻度：0 到 limit 之间至多 5 个互不相同的整数序号，刻度位置与刻度文字用同一个整数。
function sequenceTicks(limit) {
  const steps = Math.min(4, limit);
  return Array.from({ length: steps + 1 }, (_, index) => Math.round((index * limit) / steps));
}
// 悬停取横向最近的绘图点；等距（如同一序号的多个事件）时留在当前选中点上，否则取保存顺序靠前的。
function nearestPoint(plotted, value, cursor) {
  const distance = (item) => Math.abs(item.point.seq - value);
  return plotted.reduce((best, item) => {
    const gap = distance(item) - distance(best);
    return gap < 0 || (gap === 0 && item.windowIndex === cursor) ? item : best;
  });
}
function stepPath(group, x, y, end) {
  let path = group
    .map((point, index) =>
      index
        ? 'H' + x(point).toFixed(3) + ' V' + y(point).toFixed(3)
        : 'M' + x(point).toFixed(3) + ' ' + y(point).toFixed(3),
    )
    .join(' ');
  if (end !== null && x(group[group.length - 1]) < end) path += ' H' + end.toFixed(3);
  return path;
}
// 纵轴值域：上下各留取值跨度的 12%；取值全相同时按量级留余量，跨度极小（如相差一微秒）时余量至少 2e-5，
// 值域上下界因此恒不相等，五等分刻度的间距不小于 5e-6，6 位小数内必互不相同。
function domain(values) {
  if (!values.length) return null;
  const min = Math.min(...values),
    max = Math.max(...values),
    padding = Math.max((max - min) * 0.12, max === min ? Math.max(Math.abs(min) * 0.02, 0.5) : 2e-5);
  return { min: Math.max(0, min - padding), max: max + padding };
}
// 纵轴刻度：值域五等分，刻度文字取让五个刻度互不相同的最少小数位（从 1 位起）；网格线位置与刻度文字共用同一个刻度值。
function ticks(range) {
  if (!range) return [];
  const values = Array.from({ length: 5 }, (_, index) => range.min + ((range.max - range.min) * index) / 4);
  for (let digits = 1; ; digits += 1) {
    const labels = values.map((value) => WorkbenchFormat.number(value, { digits, trim: true }));
    if (new Set(labels).size === values.length) return values.map((value, index) => ({ value, label: labels[index] }));
  }
}
// 横轴上限至少是首个保存点的序号 1，纵轴值域见 domain：两轴上下界都不相等。
function ratio(value, range) {
  return (value - range.min) / (range.max - range.min);
}
// 方案对比页只在有候选的运行里挂载本组件：首个通过发布复核的排法计算就给每个方向留下保存点，超出保存上限的采样也不会删空，P 不为空；
// 评分改善之前必有带首个有效标记的点（采样必留），改善阶段的 W 至少含它，W 也不为空。
// 三层点集：P 是当前方向全部保存事件（按保存顺序带 savedIndex，同一序号的多个事件靠它区分），负责首末事实、事件总数与采样说明；
// W 是 P 中 seq 不超过当前窗口上限的事件，光标、滑杆、键盘、前后按钮、选中详情与读屏都在 W 里按窗口下标走；P 按保存顺序即 seq 非降，
// W 恒是 P 的前缀，窗口下标就是 savedIndex。
// D 是 W 中当前观察指标有已知值的绘图点（带窗口下标 windowIndex），负责圆点、折线、阶段标记、引导线、悬停命中与纵轴值域。
// 同一方向的保存点评分分量要么都已知、要么都未知（后端 decision_process._ordered_points 同一前提），D 要么就是 W、要么为空，
// 所以 D 的下标也就是窗口下标。
// 手选存 savedIndex；没手选时选中 W 里第一个 seq 等于 anchorSeq（来源候选首次发现序号）的事件，没有就是未选状态。
// 组件按运行、方向与来源候选挂 key，换身份时手选随组件重置。
function Chart({ progress, objective, consumedDecodes, scopes, anchorSeq, lastImprovementSeq }) {
  const id = React.useId(),
    svg = React.useRef(null);
  const [picked, setPicked] = React.useState(null),
    [metricKey, setMetricKey] = React.useState(objective.primary_metric_key),
    [windowMode, setWindowMode] = React.useState('full');
  const saved = React.useMemo(
    () => progress.points.map((point, savedIndex) => ({ ...point, savedIndex, shared_scope: scopes[point.scope_ref] })),
    [progress, scopes],
  );
  const {
    definitions,
    definition,
    value,
    full,
    improvements,
    hasImprovement,
    activeWindow,
    windowed,
    plotted,
    xDomain,
    yDomain,
    x,
    y,
    sampled,
    lineGroups,
    phaseMarkers,
    xTicks,
    yTicks,
    chartLabel,
    initial,
    final,
    lastVisible,
    continueToEnd,
  } = React.useMemo(() => {
    const definitions = objective.score_fields.filter((field) => businessMetrics.includes(field.key)),
      definition = definitions.find((field) => field.key === metricKey);
    const value = (point) => savedValue(point, definition);
    // 横轴是排法计算序号：全过程到本次已用排法计算次数（与保存点的最大序号取大），改善阶段截到当前方向最后一次评分改善。
    const full = Math.max(consumedDecodes, ...saved.map((point) => point.seq)),
      hasImprovement = lastImprovementSeq !== null;
    const improvements = hasImprovement ? Math.min(full, lastImprovementSeq) : full;
    const activeWindow = hasImprovement ? windowMode : 'full',
      limit = activeWindow === 'improvements' ? improvements : full;
    const windowed = saved.filter((point) => point.seq <= limit);
    const plotted = known(value(windowed[0])) ? windowed.map((point, windowIndex) => ({ point, windowIndex })) : [];
    const xDomain = { min: 0, max: limit },
      yDomain = domain(plotted.map((item) => value(item.point)));
    const x = (point) => 8 + ratio(point.seq, xDomain) * 784,
      y = (point) => 232 - ratio(value(point), yDomain) * 224;
    const sampled = progress.event_total_count > saved.length;
    const lineGroups = segments(plotted),
      phaseMarkers = markers(plotted);
    const xTicks = sequenceTicks(limit),
      yTicks = ticks(yDomain);
    const chartLabel = definition.label + '（' + definition.unit + '）';
    const initial = saved.find((point) => point.flags.includes('first_valid')),
      final = saved.find((point) => point.flags.includes('final'));
    const lastVisible = plotted.length ? plotted[plotted.length - 1].point : null,
      nextSaved = lastVisible && saved[lastVisible.savedIndex + 1];
    const continueToEnd =
      lastVisible !== null &&
      (lastVisible === final ||
        (activeWindow === 'improvements' && nextSaved !== undefined && sameScope(lastVisible, nextSaved)));
    return {
      definitions,
      definition,
      value,
      full,
      improvements,
      hasImprovement,
      activeWindow,
      windowed,
      plotted,
      xDomain,
      yDomain,
      x,
      y,
      sampled,
      lineGroups,
      phaseMarkers,
      xTicks,
      yTicks,
      chartLabel,
      initial,
      final,
      lastVisible,
      continueToEnd,
    };
  }, [saved, progress, objective, metricKey, consumedDecodes, lastImprovementSeq, windowMode]);
  const pickedIndex = picked !== null && picked < windowed.length ? picked : -1,
    anchorIndex = windowed.findIndex((point) => point.seq === anchorSeq);
  const cursor = pickedIndex >= 0 ? pickedIndex : anchorIndex >= 0 ? anchorIndex : null,
    selected = cursor === null ? null : windowed[cursor];
  const unselected = selected
    ? null
    : saved.some((point) => point.seq === anchorSeq)
      ? 'anchor_after_window'
      : 'anchor_not_saved';
  const last = windowed.length - 1;
  function choose(windowIndex) {
    setPicked(windowIndex);
  }
  // 记录点滑杆的 1..N 对应窗口里第 1..N 个事件；0 只在未选状态下出现，表示尚未选择，选中后滑杆从 1 起。
  function slide(event) {
    const position = Number(event.target.value);
    if (position > 0) choose(position - 1);
  }
  // 换显示范围不改选中规则：手选点落到新窗口之外就清掉手选，回到按来源候选定位。
  function showWindow(key) {
    if (picked !== null && saved[picked].seq > (key === 'improvements' ? improvements : full)) setPicked(null);
    setWindowMode(key);
  }
  function step(delta) {
    choose(cursor === null ? (delta > 0 ? 0 : last) : Math.min(last, Math.max(0, cursor + delta)));
  }
  function keyboard(event) {
    if (event.altKey || event.metaKey) return;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') step(1);
    else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') step(-1);
    else if (event.key === 'Home') choose(0);
    else if (event.key === 'End') choose(last);
    else return;
    event.preventDefault();
  }
  function pointer(event) {
    if (!plotted.length) return;
    const box = svg.current.getBoundingClientRect(),
      relative = ((event.clientX - box.left) / box.width) * 800;
    if (relative < 8 || relative > 792) return;
    choose(
      nearestPoint(plotted, xDomain.min + ((relative - 8) / 784) * (xDomain.max - xDomain.min), cursor).windowIndex,
    );
  }
  const selectedPlotted = plotted.length && cursor !== null ? plotted[cursor] : null;
  const selectionText = selected
    ? pointText(selected, cursor, windowed.length, definition, value(selected))
    : unselectedNotes[unselected];
  return (
    <figure className="rd-process-chart" data-process-metric={definition.key} data-process-window={activeWindow}>
      <div className="rd-process-chart-toolbar">
        <figcaption className="rd-process-chart-caption" id={id + '-caption'}>
          保留方案的计算过程
        </figcaption>
        <label>
          观察指标
          <select
            aria-label="计算过程观察指标"
            value={definition.key}
            onChange={(event) => setMetricKey(event.target.value)}
          >
            {definitions.map((field) => (
              <option key={field.key} value={field.key}>
                {field.label + '（' + field.unit + '）'}
              </option>
            ))}
          </select>
        </label>
      </div>
      <div className="rd-process-chart-summary">
        <div>
          <span>首个有效方案</span>
          {initial ? (
            <>
              <strong title={String(value(initial))}>{number(value(initial))}</strong>
              {' ' + definition.unit}
            </>
          ) : (
            <strong>—</strong>
          )}
        </div>
        <div data-process-winner-reason={final ? undefined : progress.winner_reason_code}>
          <span>最终结果</span>
          {final ? (
            <>
              <strong title={String(value(final))}>{number(value(final))}</strong>
              {' ' + definition.unit}
            </>
          ) : (
            <strong>{progress.winner_reason_text}</strong>
          )}
        </div>
        {hasImprovement && (
          <div data-process-last-improvement-seq={lastImprovementSeq}>
            <span>最后一次评分改善</span>
            <strong>{seqText(lastImprovementSeq)}排法计算</strong>
          </div>
        )}
      </div>
      <div className="rd-process-chart-controls">
        <div className="rc-tabs" role="group" aria-label="计算过程显示范围">
          {[
            ['improvements', '改善阶段', improvements],
            ['full', '全过程', full],
          ].map(([key, label, end]) => (
            <Button
              key={key}
              aria-pressed={activeWindow === key}
              data-wb-print-value
              disabled={key === 'improvements' && !hasImprovement}
              onClick={() => showWindow(key)}
            >
              {label} · {key === 'improvements' && !hasImprovement ? '无改善记录' : '至' + seqText(end)}
            </Button>
          ))}
        </div>
      </div>
      <div className="rd-process-plot">
        <div className="rd-process-y-axis" aria-hidden="true">
          {yTicks.map((tick) => (
            <span
              key={tick.value}
              style={{ top: ((8 + (1 - ratio(tick.value, yDomain)) * 224) / 240) * 100 + '%' }}
              title={String(tick.value) + ' ' + definition.unit}
            >
              {tick.label}
            </span>
          ))}
        </div>
        <div className="rd-process-svg-host">
          <svg
            ref={svg}
            className="rd-process-svg"
            viewBox="0 0 800 240"
            preserveAspectRatio="none"
            role="group"
            tabIndex={0}
            aria-labelledby={id + '-caption'}
            aria-describedby={id + '-keys ' + id + '-selected'}
            onKeyDown={keyboard}
            onPointerMove={pointer}
          >
            <title>{chartLabel}；排法计算序号</title>
            {yTicks.map((tick) => (
              <line
                className="rd-process-gridline"
                key={tick.value}
                x1="8"
                x2="792"
                y1={232 - ratio(tick.value, yDomain) * 224}
                y2={232 - ratio(tick.value, yDomain) * 224}
                vectorEffect="non-scaling-stroke"
                aria-hidden="true"
              />
            ))}
            {phaseMarkers.map((marker, index) => (
              <line
                className="rd-process-phase-marker"
                key={index}
                x1={x(marker.point)}
                x2={x(marker.point)}
                y1="8"
                y2="232"
                strokeWidth="1"
                strokeDasharray="3 4"
                vectorEffect="non-scaling-stroke"
                aria-hidden="true"
                data-process-phase={marker.point.phase}
                data-process-changes={marker.changes.join(' ')}
              >
                <title>{markerText(marker)}</title>
              </line>
            ))}
            {lineGroups.map((group, index) => (
              <path
                className="rd-process-line"
                key={index}
                data-sampled={sampled || undefined}
                d={stepPath(group, x, y, continueToEnd && group[group.length - 1] === lastVisible ? 792 : null)}
                fill="none"
                vectorEffect="non-scaling-stroke"
                aria-hidden="true"
              />
            ))}
            {selectedPlotted && (
              <line
                className="rd-process-guide"
                x1={x(selected)}
                x2={x(selected)}
                y1="8"
                y2="232"
                strokeDasharray="3 4"
                vectorEffect="non-scaling-stroke"
                aria-hidden="true"
              />
            )}
            {plotted.map(({ point, windowIndex }) => (
              <circle
                className="rd-process-point"
                key={point.savedIndex}
                cx={x(point)}
                cy={y(point)}
                r={windowIndex === cursor ? 6 : 4}
                vectorEffect="non-scaling-stroke"
                focusable="false"
                aria-hidden="true"
                data-progress-seq={point.seq}
                data-progress-flags={point.flags.join(' ')}
                data-primary-value={point.primary_value}
                data-metric-value={value(point)}
                data-selected={windowIndex === cursor || undefined}
                onClick={() => {
                  choose(windowIndex);
                  svg.current.focus({ preventScroll: true });
                }}
              >
                <title>
                  {pointText(point, windowIndex, windowed.length, definition, value(point))} 观察值原数：
                  {String(value(point))}。
                </title>
              </circle>
            ))}
          </svg>
        </div>
        <div className="rd-process-x-axis" aria-hidden="true">
          {xTicks.map((tick) => (
            <span key={tick} style={{ left: ((8 + ratio(tick, xDomain) * 784) / 800) * 100 + '%' }}>
              {number(tick)}
            </span>
          ))}
        </div>
      </div>
      <p className="rd-process-axis-title">排法计算序号 · {chartLabel}</p>
      <div className="rd-process-chart-legend">
        <span>{lineGroups.length ? (sampled ? '采样后的保留方案趋势' : '当时保留的方案') : '真实保存点'}</span>
        {sampled && (
          <span>
            已保存 {saved.length} / {progress.event_total_count} 个进展事件；虚线间存在未保存变化。
          </span>
        )}
        <span>选择或悬停定位保存的排法计算。</span>
      </div>
      {!plotted.length && (
        <p className="rd-process-chart-note">所选指标缺项，当前没有可定位的点；仍可用键盘查看保存详情。</p>
      )}
      <div className="rd-process-point-picker">
        <Button aria-label="上一个过程保存点" disabled={cursor === 0} onClick={() => step(-1)}>
          ←
        </Button>
        <label htmlFor={id + '-point'}>记录点</label>
        <input
          id={id + '-point'}
          type="range"
          min={cursor === null ? 0 : 1}
          max={windowed.length}
          step="1"
          value={cursor === null ? 0 : cursor + 1}
          aria-label="查看过程保存点"
          aria-valuetext={selected ? undefined : '未选择保存点'}
          onChange={slide}
        />
        <span>
          {cursor === null ? '未选择' : cursor + 1} / {windowed.length}
        </span>
        <Button aria-label="下一个过程保存点" disabled={cursor === last} onClick={() => step(1)}>
          →
        </Button>
      </div>
      <p className="rd-process-chart-keys wb-visually-hidden" id={id + '-keys'}>
        聚焦图表后，用方向键选择保存点，Home / End 到首末点；点击、悬停和记录点选择均定位保存的排法计算。
      </p>
      {selected && (
        <div className="rd-process-point-card">
          <div>
            <strong>
              {pointName(selected, cursor)} · {seqText(selected.seq)}排法计算
            </strong>
            <span>{phaseText(selected.phase)}</span>
          </div>
          <div className="rd-process-point-values">
            {definitions.map((field) => {
              const metric = savedValue(selected, field),
                isKnown = known(metric);
              return (
                <div key={field.key}>
                  <span>{field.label}</span>
                  <strong title={isKnown ? String(metric) : undefined}>
                    {number(metric)}
                    {isKnown && ' ' + field.unit}
                  </strong>
                </div>
              );
            })}
          </div>
          <small>{sharedScopeText(selected.shared_scope)}完整交付和待料工序在“交期与未排”中查看。</small>
        </div>
      )}
      {unselected && (
        <p className="rd-process-chart-note" data-process-unselected={unselected}>
          {unselectedNotes[unselected]}
        </p>
      )}
      <p className="rd-process-selected wb-visually-hidden" id={id + '-selected'} aria-live="polite" aria-atomic="true">
        {selectionText}
      </p>
      <p className="rd-process-chart-note">图中各指标沿同一保留方案的保存事件显示，评分改善时次要指标仍可能增加。</p>
    </figure>
  );
}
const RunDecisionProcessChart = { Chart, sharedScopeText };
export { RunDecisionProcessChart, Chart, sharedScopeText };
export default RunDecisionProcessChart;
