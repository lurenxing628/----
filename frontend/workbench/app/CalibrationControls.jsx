import React from './shared/runtime/react.js';
import { Button, ErrorBox, Pager, EmptyState } from './ResourceControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import ResourceTableHeader from './ResourceTableHeader.jsx';
import CalibrationAPI from './CalibrationAPI.js';

const missingValue = (value) => value === null || value === undefined;
const text = (value, missing = '未知') => (missingValue(value) ? missing : String(value));
// 数字一律走 WorkbenchFormat：小时最多 3 位小数、去掉尾零；缺值只写缺值说明，不拼单位。
const amount = (value, missing = '未知') =>
  missingValue(value) ? missing : WorkbenchFormat.number(value, { digits: 3, trim: true });
const hours = (value, missing = '未填写') =>
  missingValue(value) ? missing : WorkbenchFormat.hours(value, { digits: 3, trim: true });
const unitHours = (value, missing = '未填写') => (missingValue(value) ? missing : hours(value) + '/件');
const percent = (value, missing = '未计算') =>
  missingValue(value)
    ? missing
    : (value > 0 ? '+' : '') + WorkbenchFormat.percent(value / 100, { digits: 1, trim: true });
const source = (value) => WorkbenchTerms.operation_sources[value] || '未确认';
// 来源筛选的自制、外协两项取自工序来源词表；“全部来源”和“未确认”是筛选专用项。
const operationSources = Object.entries(WorkbenchTerms.operation_sources);
const statusText = (value) => (value === 'insufficient_data' ? '数据不足' : '已有建议');

function Filters({ value, queryDraft, onQueryDraftChange, onSearch, onClear, onChange, disabled }) {
  return (
    <form
      className="ca-tools"
      aria-label="校准筛选"
      onSubmit={(event) => {
        event.preventDefault();
        onSearch();
      }}
    >
      <label className="ca-search">
        <input
          type="search"
          aria-label="搜索校准明细"
          placeholder="搜索图号、零件名、工序或序号"
          maxLength={200}
          value={queryDraft}
          disabled={disabled}
          onChange={(event) => onQueryDraftChange(event.target.value)}
        />
      </label>
      <Button icon="search" type="submit" aria-label="搜索" className="primary" disabled={disabled} />
      <label>
        工序来源
        <select
          aria-label="工序来源"
          disabled={disabled}
          value={value.source || ''}
          onChange={(event) => onChange({ source: event.target.value || null })}
        >
          <option value="">全部来源</option>
          {operationSources.map(([code, label]) => (
            <option key={code} value={code}>
              {label}
            </option>
          ))}
          <option value="unknown">未确认</option>
        </select>
      </label>
      <label>
        状态
        <select
          aria-label="建议状态"
          disabled={disabled}
          value={value.status}
          onChange={(event) => onChange({ status: event.target.value })}
        >
          <option value="all">全部状态</option>
          <option value="suggested">已有建议</option>
          <option value="collecting">积累中</option>
          <option value="has_samples">已有可用记录</option>
          <option value="insufficient_data">数据不足</option>
        </select>
      </label>
      <label className="ca-check">
        <input
          type="checkbox"
          checked={value.deviation === 'over_20_percent'}
          disabled={disabled}
          onChange={(event) => onChange({ deviation: event.target.checked ? 'over_20_percent' : 'all' })}
        />
        仅看绝对偏差 &gt; 20%
      </label>
      <Button icon="x" aria-label="清除筛选" disabled={disabled} onClick={onClear} />
    </form>
  );
}

function Page({ page, onChange, disabled, label = '' }) {
  return (
    <Pager
      page={page.number}
      pages={page.pages}
      total={page.total}
      size={page.size}
      sizes={Array.from(new Set([10, 20, 50, page.size])).sort((a, b) => a - b)}
      disabled={disabled}
      label={label}
      onPage={(number) => onChange({ page: number })}
      onSize={(size) => onChange({ size, page: 1 })}
    />
  );
}

function Table({
  rows,
  hasResult,
  selected,
  onSelect,
  onPart,
  disabled,
  scope,
  onSort,
  onFilter,
  widths,
  onResize,
  total,
  loading = false,
}) {
  // 默认列宽合计 980px（含详情列 60px）。“可用记录数”还需留出列筛选按钮的位置。
  // 偏差列格里写带正负的偏差，排序按绝对偏差：只给这一列传排序名，取同页排序下拉的叫法。
  const columns = [
    ['part_no', '图号 / 零件', 190],
    ['operation_label', '工序 / 来源', 160],
    ['old_unit_hours', '原定额（小时/件）', 145],
    ['suggested_unit_hours', '建议（小时/件）', 130],
    ['sample_count', '可用记录数', 110],
    ['absolute_deviation_percent', '偏差', 90, CalibrationAPI.sorts.absolute_deviation_percent],
    ['status', '状态', 95],
  ];
  const actionWidth = 60;
  const width = (key, value) => widths[key] || value;
  // 标准表框固定列：首列“图号 / 零件”是键列（wb-col-key）贴左，“详情”是操作列（wb-col-actions）贴右；
  // 中间业务列挤到不够读时由壳层 WorkbenchScrollShadows 释放固定，阴影与选中行配色都走 21-table-frame 的共同规则。
  return (
    <div
      className="ca-table-scroll wb-table-frame"
      data-sticky-head
      data-sticky-actions
      tabIndex={0}
      role="region"
      aria-label="校准明细滚动区域"
    >
      <table
        className="ca-table wb-table"
        aria-label="校准明细"
        style={{ minWidth: actionWidth + columns.reduce((sum, [key, , value]) => sum + width(key, value), 0) }}
      >
        <caption className="wb-visually-hidden">当前筛选范围的校准建议；建议不直接修改已有批次定额。</caption>
        <thead>
          <tr>
            {columns.map(([key, title, value, sortTitle], index) => (
              <th
                key={key}
                scope="col"
                className={index === 0 ? 'wb-col-key' : undefined}
                style={{ width: width(key, value) }}
                aria-sort={scope.sort === key ? (scope.direction === 'asc' ? 'ascending' : 'descending') : 'none'}
              >
                <ResourceTableHeader
                  column={{ key, title, sortTitle }}
                  kind="calibration"
                  scope={scope}
                  sort={scope.sort}
                  direction={scope.direction}
                  sortActive
                  onSort={onSort}
                  onFilter={(rule) => onFilter(key, rule)}
                  filter={scope.column_filters[key]}
                  matchingCount={total}
                  width={width(key, value)}
                  onResize={(value) => onResize(key, Math.min(16384, value))}
                  disabled={disabled}
                  scopeTransform={CalibrationAPI.facetScope}
                />
              </th>
            ))}
            <th scope="col" className="wb-col-actions" style={{ width: actionWidth }}>
              详情
            </th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.suggestion_ref} data-ref={row.suggestion_ref} data-selected={selected === row.suggestion_ref}>
              <td className="wb-col-key">
                <Button
                  className="lnk"
                  aria-label={'查看零件 ' + row.part_no}
                  disabled={disabled}
                  onClick={() => onPart(row)}
                >
                  {row.part_no}
                </Button>
                <small>{row.part_name}</small>
              </td>
              <td>
                {row.sequence} · {row.operation_label}
                <small>{source(row.source)}</small>
              </td>
              <td className="ca-number">{amount(row.old_unit_hours, '未填写')}</td>
              <td className="ca-number">{amount(row.suggested_unit_hours, '暂无建议')}</td>
              <td className="ca-number">
                {row.sample_count}
                {row.missing_sample_count > 0 && <small>还差 {row.missing_sample_count} 条</small>}
              </td>
              <td className={'ca-number ' + (row.over_20_percent ? 'ca-deviation-over' : 'ca-deviation-within')}>
                {percent(row.deviation_percent)}
              </td>
              <td>{statusText(row.status)}</td>
              <td className="wb-col-actions">
                <Button
                  icon="arrow-right"
                  className="mini"
                  aria-label={'查看 ' + row.part_no + ' ' + row.sequence + ' ' + row.operation_label}
                  disabled={disabled}
                  onClick={() => onSelect(row.suggestion_ref)}
                />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {!rows.length && (loading || hasResult) && (
        <EmptyState
          kind={loading ? 'loading' : 'empty'}
          title={loading ? '正在加载...' : '当前筛选没有记录'}
          hint={loading ? undefined : '调整图号、工序来源或建议状态后重新查询。'}
        />
      )}
    </div>
  );
}

const CalibrationControls = {
  Button,
  ErrorBox,
  Filters,
  Page,
  Table,
  text,
  amount,
  hours,
  unitHours,
  percent,
  source,
  statusText,
};

export {
  CalibrationControls,
  Button,
  ErrorBox,
  Filters,
  Page,
  Table,
  text,
  amount,
  hours,
  unitHours,
  percent,
  source,
  statusText,
};
export default CalibrationControls;
