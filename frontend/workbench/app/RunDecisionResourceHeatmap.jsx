import React from './shared/runtime/react.js';
import { Pager, Button } from './ResourceControls.jsx';
import { scalar, metricText, metricDeltaText, metricDefinition } from './RunDecisionResourceMetrics.js';
import T from './WorkbenchTerms.js';
import F from './WorkbenchFormat.js';

const modes = [
  ['after', '所选方案占用'],
  ['before', '对比基准占用'],
  ['delta', '占用差值'],
];
const grains = { hour: '小时', shift: '班次', day: '天', week: '周' };
function cellValue(cell, mode) {
  return mode === 'delta' ? cell.metric_deltas.utilization_ratio.value : cell[mode].utilization_ratio;
}
function knownRest(value) {
  return (
    value.calendar_state === 'complete' &&
    value.available_hours === 0 &&
    value.off_shift_actual_work === false &&
    value.zero_capacity_reservation === false &&
    value.conflict === false
  );
}
function zeroCapacityHit(value) {
  return value.off_shift_actual_work === true || value.zero_capacity_reservation === true;
}
function zeroCapacityLabel(value) {
  if (value.off_shift_actual_work === true && value.zero_capacity_reservation === true)
    return '非工作时段报工 / 排在非工作时段';
  if (value.off_shift_actual_work === true) return '非工作时段报工';
  return '排在非工作时段';
}
function cellText(cell, mode, baselineState) {
  // 差值格读后端带状态的差值：缺值（含没有参照安排）写“待确认”，两侧确认无可排容量写“本范围不适用”。
  if (mode === 'delta') {
    const delta = cell.metric_deltas.utilization_ratio;
    return delta.state === 'unavailable' ? '待确认' : metricDeltaText(delta, 'utilization_ratio');
  }
  if (mode === 'before' && baselineState !== 'available') return '对照未记录';
  const value = cell[mode];
  if (value.available_hours === 0 && value.utilization_ratio === null)
    return zeroCapacityHit(value) ? zeroCapacityLabel(value) : knownRest(value) ? '休息' : '待确认';
  if (value.utilization_ratio === null) return '待确认';
  return metricText(value, 'utilization_ratio');
}
function displayResourceLabel(row, codes) {
  return F.resourceLabel(codes[row.resource_ref], row.label);
}
function cellPresentation(row, cell, mode, pressureLabel, baselineState, codes) {
  const missing = mode === 'before' && baselineState !== 'available',
    value = missing ? null : cellValue(cell, mode),
    text = cellText(cell, mode, baselineState),
    side = mode === 'delta' || missing ? null : cell[mode];
  const sides = (mode === 'delta' ? ['after', 'before'] : [mode]).map((key) => ({
    key,
    label: key === 'before' ? '对比基准' : '所选方案',
    value: cell[key],
  }));
  const warningFields = [
    ['high_pressure', pressureLabel, pressureLabel + '待确认'],
    ['off_shift_actual_work', '非工作时段报工', '非工作时段报工待确认'],
    ['zero_capacity_reservation', '排在非工作时段', '排在非工作时段待确认'],
    ['demand_overload', '需求超载', '需求超载待确认'],
    ['conflict', '班表内冲突', '班表内冲突待确认'],
  ];
  const signals = sides.flatMap((item) =>
    item.key === 'before' && baselineState !== 'available'
      ? []
      : warningFields
          .filter(([field]) => item.value[field] === true || item.value[field] === null)
          .map(([field, known, unknown]) => ({
            key: item.key + ':' + field,
            confirmed: item.value[field] === true,
            text: (mode === 'delta' ? item.label + '：' : '') + (item.value[field] === null ? unknown : known),
          })),
  );
  const facts = sides.map(
    (item) =>
      item.label +
      (item.key === 'before' && baselineState !== 'available'
        ? '：对照缺失，归档可排 ' + scalar(item.value.available_hours) + ' 小时'
        : '：可排 ' +
          scalar(item.value.available_hours) +
          ' 小时，班表内占用 ' +
          scalar(item.value.occupied_hours) +
          ' 小时' +
          (mode === 'delta' ? '，占用比例 ' + metricText(item.value, 'utilization_ratio') : '')),
  );
  const valueState =
    value !== null
      ? side
        ? side.state
        : 'complete'
      : mode === 'delta'
        ? cell.metric_deltas.utilization_ratio.state === 'not_applicable'
          ? 'not_applicable'
          : 'unknown'
        : side && side.available_hours === 0 && (zeroCapacityHit(side) || knownRest(side))
          ? 'not_applicable'
          : 'unknown';
  const pressure =
      side &&
      (side.high_pressure === true ||
        side.utilization_ratio >= 1 ||
        (cell.grain === 'week' && side.high_pressure_period_count > 0)),
    zeroCapacity = Boolean(side && zeroCapacityHit(side)),
    conflict = side && side.conflict === true;
  // 非工作时段实绩与零容量时段预约：零容量格的主文字已经写明；有容量（或容量待确认）的格在非工作时段有已保存实绩或零容量预约时，用状态行写明告警色的来由。
  const status = side
    ? conflict
      ? side.overlap_hours === null
        ? '已确认重叠'
        : '重叠 ' + scalar(side.overlap_hours) + ' 小时'
      : zeroCapacity
        ? side.available_hours === 0
          ? null
          : zeroCapacityLabel(side)
        : side.utilization_ratio >= 1
          ? '满载'
          : side.high_pressure === true
            ? '接近满载'
            : side.demand_overload === true
              ? '需求超载'
              : null
    : null;
  const markers =
    mode === 'delta'
      ? sides.flatMap((item) =>
          item.key === 'before' && baselineState !== 'available'
            ? []
            : item.value.conflict === true
              ? [(item.key === 'after' ? '当前' : '对照') + '有重叠']
              : zeroCapacityHit(item.value)
                ? [(item.key === 'after' ? '当前' : '对照') + zeroCapacityLabel(item.value)]
                : item.value.high_pressure === true
                  ? [(item.key === 'after' ? '当前' : '对照') + '高负荷']
                  : [],
        )
      : [];
  const range = F.rangeParts(cell.start, cell.end);
  return {
    value,
    text,
    compactText: range.text,
    side,
    sides,
    valueState,
    status,
    pressure,
    zeroCapacity,
    conflict,
    markers,
    name:
      displayResourceLabel(row, codes) +
      '，' +
      range.title +
      '，' +
      modes.find((item) => item[0] === mode)[1] +
      ' ' +
      text +
      '，' +
      facts.join('；') +
      (signals.length ? '；' + signals.map((item) => item.text).join('，') : '') +
      '。按 Enter 查看时段安排。',
  };
}
function cursor(row, cell, trigger = 'cell') {
  return {
    resource_ref: row.resource_ref,
    bucket_key: cell.bucket_key,
    date: cell.date,
    start: cell.start,
    end: cell.end,
    trigger,
  };
}
// disabled：data 只是展示值（资源影响读取进行中或方案对比页过渡展示）时为真，热力图指标、分页与时段交互全部不可用。
function Heatmap({ data, definitions, mode, focus, onMode, onCursor, onFocus, onPage, onSize, disabled }) {
  const heatmap = data.heatmap,
    host = React.useRef(null),
    grain = heatmap.grain;
  const pressureLabel = metricDefinition('high_pressure_count', data.filters.resource_kind, definitions).label;
  const prepared = React.useMemo(() => {
    const resources = new Map(data.items.map((item) => [item.resource_ref, item])),
      rowIndex = new Map();
    const rows = heatmap.items.map((row, index) => {
      rowIndex.set(row.resource_ref, index);
      const groups = new Map(),
        columns = new Map();
      row.cells.forEach((cell, column) => {
        columns.set(cell.bucket_key, column);
        if (!groups.has(cell.group_key))
          groups.set(cell.group_key, { cells: [], continuations: [], byStart: new Map() });
        const group = groups.get(cell.group_key);
        group.cells.push({ cell, column });
        if (!group.byStart.has(cell.start)) group.byStart.set(cell.start, column);
      });
      row.continuations.forEach((item) => {
        if (!groups.has(item.group_key))
          groups.set(item.group_key, { cells: [], continuations: [], byStart: new Map() });
        groups.get(item.group_key).continuations.push(item);
      });
      return { row, groups, columns, resource: resources.get(row.resource_ref) };
    });
    return { rows, rowIndex, first: rows.findIndex((value) => value.row.cells.length) };
  }, [heatmap, data.items]);
  const presentations = React.useMemo(() => {
    const values = new Map();
    let unknown = false;
    for (const { row } of prepared.rows)
      for (const cell of row.cells) {
        const value = cellPresentation(
          row,
          cell,
          mode,
          pressureLabel,
          data.baseline.state,
          data.resource_business_codes,
        );
        values.set(cell, value);
        if (value.valueState === 'unknown') unknown = true;
      }
    return { values, unknown };
  }, [prepared, mode, pressureLabel, data.baseline.state, data.resource_business_codes]);
  const selectedRow =
    focus && prepared.rowIndex.has(focus.resource_ref) ? prepared.rowIndex.get(focus.resource_ref) : -1;
  const selectedCell = selectedRow >= 0 ? prepared.rows[selectedRow].columns.get(focus.bucket_key) : undefined;
  const cursorRow = selectedRow >= 0 ? selectedRow : prepared.first,
    cursorCell = selectedCell === undefined ? 0 : selectedCell;
  const shown = heatmap.display_scope,
    shownRange = shown && shown.start && shown.end ? F.rangeParts(shown.start, shown.end) : null,
    scopeLabel = grain === 'hour' ? '当前显示时段' : '所选日期范围';
  function keyboard(event, row, column) {
    if (disabled) return;
    if (event.altKey || event.metaKey) return;
    let nextRow = row,
      nextColumn = column;
    if (event.key === 'ArrowRight') nextColumn = Math.min(column + 1, heatmap.items[row].cells.length - 1);
    else if (event.key === 'ArrowLeft') nextColumn = Math.max(0, column - 1);
    else if (event.key === 'ArrowDown') nextRow = Math.min(row + 1, heatmap.items.length - 1);
    else if (event.key === 'ArrowUp') nextRow = Math.max(0, row - 1);
    else if (event.key === 'Home') {
      nextColumn = 0;
      if (event.ctrlKey) nextRow = 0;
    } else if (event.key === 'End') {
      if (event.ctrlKey) nextRow = heatmap.items.length - 1;
      nextColumn = heatmap.items[nextRow].cells.length - 1;
    } else return;
    event.preventDefault();
    if (nextRow !== row && ['ArrowDown', 'ArrowUp'].includes(event.key)) {
      const origin = heatmap.items[row].cells[column],
        group = origin.group_key;
      const sameGroup = prepared.rows[nextRow].groups.get(group);
      if (sameGroup && sameGroup.cells.length)
        nextColumn = sameGroup.byStart.has(origin.start)
          ? sameGroup.byStart.get(origin.start)
          : sameGroup.cells[0].column;
    }
    nextColumn = Math.min(nextColumn, heatmap.items[nextRow].cells.length - 1);
    const target = host.current.querySelector(
      '[data-heatmap-row="' + nextRow + '"][data-heatmap-column="' + nextColumn + '"]',
    );
    if (target) {
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      // 吸顶表头恒在顶边；资源列与合计列只在实际仍贴边（computed position 为 sticky）时扣减：中区不够读时壳层写 data-sticky-release 释放固定，
      // 被释放的列随表横滚、不再遮挡单元格，按它扣减会让横滚停在留白处。
      const line = target.closest('tr'),
        frozen = (selector) => {
          const node = line.querySelector(selector);
          return getComputedStyle(node).position === 'sticky' ? node.getBoundingClientRect().width : 0;
        };
      const owner = host.current,
        box = owner.getBoundingClientRect(),
        head = owner.querySelector('thead th.wb-col-key').getBoundingClientRect(),
        cell = target.getBoundingClientRect();
      const top = box.top + owner.clientTop + head.height,
        left = box.left + owner.clientLeft + frozen('.wb-col-key'),
        right = box.right - owner.clientLeft - frozen('.wb-col-actions');
      if (cell.top < top) owner.scrollTop -= top - cell.top;
      if (cell.left < left) owner.scrollLeft -= left - cell.left;
      if (cell.right > right) owner.scrollLeft += cell.right - right;
    }
  }
  return (
    <section className="rres-heatmap" aria-label="资源时段热力图">
      <div className="rc-heading rres-display-controls">
        <span className="rres-window-note" title={shownRange ? shownRange.title : undefined}>
          {shownRange && (
            <>
              显示 {shownRange.text}
              {grain === 'hour' && ' · 筛选当前时段'}
            </>
          )}
        </span>
        <details className="rres-filter-details">
          <summary>显示设置</summary>
          <div className="rc-tools">
            <label>
              显示
              <select
                aria-label="资源热力图指标"
                value={mode}
                disabled={disabled}
                onChange={(event) => onMode(event.target.value)}
              >
                {modes.map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <label>
              每页
              <select
                aria-label="资源热力图日期每页"
                value={heatmap.page.size}
                disabled={disabled}
                onChange={(event) => onSize(Number(event.target.value))}
              >
                {[7, 14, 31].map((size) => (
                  <option key={size} value={size}>
                    {size} {grain === 'shift' ? '天' : grains[grain]}
                  </option>
                ))}
              </select>
            </label>
          </div>
        </details>
      </div>
      {heatmap.items.length && heatmap.buckets.length ? (
        <div ref={host} className="wb-table-frame rres-heatmap-frame" data-sticky-head data-sticky-actions>
          <table
            className="wb-table rres-heatmap-table"
            role="grid"
            aria-label={T.resource_kinds[data.filters.resource_kind] + '时段占用比例与安排'}
            style={{ '--rres-day-columns': heatmap.buckets.length }}
          >
            <caption className="wb-visually-hidden">
              方向键移动，Home / End 到行首尾，Ctrl + Home / End 到图首尾；Enter 查看所选资源的真实时段安排
            </caption>
            <thead>
              <tr>
                <th scope="col" className="wb-col-key">
                  {T.resource_kinds[data.filters.resource_kind]}
                </th>
                {heatmap.buckets.map((bucket) => (
                  <th key={bucket.key} scope="col" title={F.rangeParts(bucket.start, bucket.end).title}>
                    {bucket.label}
                  </th>
                ))}
                <th scope="col" className="rres-total-column wb-col-actions">
                  {mode === 'delta' ? '范围占用差值' : mode === 'before' ? '对照范围平均' : '范围平均'}
                  <small>{mode !== 'after' ? '所选方案高负荷' : '高负荷时段'}</small>
                </th>
              </tr>
            </thead>
            <tbody>
              {prepared.rows.map(({ row, groups, resource }, rowIndex) => {
                const summary = resource.filter_summary,
                  rowTitle = displayResourceLabel(row, data.resource_business_codes);
                return (
                  <tr key={row.resource_ref}>
                    <th scope="row" className="wb-col-key">
                      <Button
                        className="btn link"
                        data-resource-entry={row.resource_ref}
                        data-wb-print-value
                        disabled={disabled}
                        onClick={() => onFocus(row)}
                      >
                        {rowTitle}
                      </Button>
                    </th>
                    {heatmap.buckets.map((bucket) => {
                      const { cells, continuations } = groups.get(bucket.key) || { cells: [], continuations: [] };
                      return (
                        <td
                          key={bucket.key}
                          role="gridcell"
                          aria-selected={cells.some(
                            ({ cell }) =>
                              focus && focus.resource_ref === row.resource_ref && focus.bucket_key === cell.bucket_key,
                          )}
                        >
                          <div className="rres-period-cells">
                            {continuations.map((item) => {
                              const contRange = F.rangeParts(item.continuation_start, item.continuation_end),
                                fullSpan = F.rangeParts(item.start, item.end).title;
                              return (
                                <Button
                                  key={item.bucket_key}
                                  className="btn link rres-continuation"
                                  data-resource-ref={row.resource_ref}
                                  data-resource-continuation={item.bucket_key}
                                  data-wb-print-value
                                  disabled={disabled}
                                  aria-label={
                                    rowTitle + '，班段延续 ' + contRange.text + '；查看原完整班段 ' + fullSpan
                                  }
                                  title={'原完整班段：' + fullSpan}
                                  onFocus={() => onCursor(cursor(row, item, 'continuation'))}
                                  onClick={() => onFocus(row, item, 'continuation')}
                                >
                                  <span>班段延续</span>
                                  <small>{contRange.text}</small>
                                </Button>
                              );
                            })}
                            {cells.map(({ cell, column: columnIndex }) => {
                              const presentation = presentations.values.get(cell),
                                { value } = presentation,
                                selected =
                                  focus &&
                                  focus.resource_ref === row.resource_ref &&
                                  focus.bucket_key === cell.bucket_key;
                              return (
                                <button
                                  key={cell.bucket_key}
                                  type="button"
                                  className="rres-day-cell"
                                  disabled={disabled}
                                  data-heatmap-row={rowIndex}
                                  data-heatmap-column={columnIndex}
                                  data-resource-ref={row.resource_ref}
                                  data-resource-date={cell.date}
                                  data-resource-bucket={cell.bucket_key}
                                  data-value-state={presentation.valueState}
                                  data-pressure={presentation.pressure || undefined}
                                  data-zero-capacity={presentation.zeroCapacity || undefined}
                                  data-conflict={presentation.conflict || undefined}
                                  data-change={
                                    mode === 'delta' && value !== null
                                      ? value > 0
                                        ? 'increase'
                                        : value < 0
                                          ? 'decrease'
                                          : 'equal'
                                      : undefined
                                  }
                                  style={{
                                    '--rres-intensity': value === null ? 0 : 0.03 + Math.min(Math.abs(value), 1) * 0.22,
                                  }}
                                  aria-label={presentation.name}
                                  title={presentation.name}
                                  aria-pressed={!!selected}
                                  tabIndex={rowIndex === cursorRow && columnIndex === cursorCell ? 0 : -1}
                                  onFocus={() => onCursor(cursor(row, cell, 'cell'))}
                                  onKeyDown={(event) => keyboard(event, rowIndex, columnIndex)}
                                  onClick={() => onFocus(row, cell, 'cell')}
                                >
                                  {grain === 'shift' && <small>{presentation.compactText}</small>}
                                  <span>{presentation.text}</span>
                                  {grain === 'week' &&
                                    presentation.sides
                                      .filter((item) => item.key !== 'before' || data.baseline.state === 'available')
                                      .map((item) => (
                                        <small key={item.key}>
                                          {mode === 'delta' && item.label + '：'}日峰值{' '}
                                          {metricText(item.value, 'peak_utilization')} · 高负荷{' '}
                                          {scalar(item.value.high_pressure_period_count)} 天
                                        </small>
                                      ))}
                                  {presentation.status &&
                                    (grain !== 'week' || presentation.conflict || presentation.zeroCapacity) && (
                                      <small>{presentation.status}</small>
                                    )}
                                  {presentation.markers.length > 0 && <small>{presentation.markers.join(' · ')}</small>}
                                </button>
                              );
                            })}
                          </div>
                        </td>
                      );
                    })}
                    <td className="rres-resource-total wb-col-actions">
                      <strong>
                        {mode === 'delta'
                          ? metricDeltaText(resource.metric_deltas.utilization_ratio, 'utilization_ratio')
                          : mode === 'before' && data.baseline.state !== 'available'
                            ? '对照未记录'
                            : metricText(resource[mode], 'utilization_ratio')}
                      </strong>
                      <small>
                        {(mode !== 'after' ? '所选方案：' : '') +
                          (summary.high_pressure_period_count === 0
                            ? '暂无高负荷'
                            : '高负荷 ' +
                              scalar(summary.high_pressure_period_count) +
                              ' ' +
                              (grain === 'week' ? '天' : grains[grain]))}
                      </small>
                      {grain === 'week' && (
                        <small>
                          {(mode !== 'after' ? '所选方案：' : '') +
                            '日峰值 ' +
                            metricText(resource.after, 'peak_utilization')}
                        </small>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="rc-empty">{scopeLabel}没有符合筛选的资源记录。</p>
      )}
      <div className="rc-heading">
        <div className="rres-heatmap-legend">
          <span>
            <i className="rres-swatch" />
            班内占用
          </span>
          <span>
            <i className="rres-swatch rres-swatch-pressure" />
            高负荷 / 满载
          </span>
          <span>
            <i className="rres-swatch rres-swatch-conflict" />
            班内冲突
          </span>
          <span>
            <i className="rres-swatch rres-swatch-rest" />
            休息
          </span>
          {presentations.unknown && <span>待确认</span>}
        </div>
        <Pager
          label="热力图日期"
          page={heatmap.page.number}
          pages={heatmap.page.pages}
          disabled={disabled}
          onPage={onPage}
        />
      </div>
    </section>
  );
}
const RunDecisionResourceHeatmap = { Heatmap, cellText, cellPresentation, cursor };
export { RunDecisionResourceHeatmap, Heatmap, cellText, cellPresentation, cursor };
export default RunDecisionResourceHeatmap;
