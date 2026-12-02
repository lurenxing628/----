import React from './shared/runtime/react.js';
import M from './RunCandidateModel.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

const metricState = { unavailable: '资料未记录', not_applicable: '本范围不适用', partial: '完整值待确认' };
const countText = value => value === null || value === undefined ? '资料未记录' : M.number(value);

function referenceNotice(data) {
  return data.scope.comparison_mode === 'admission_official' ? '排产时尚无正式计划。' : '选定比较基准后显示差值。';
}

function formatMetricNumber(value, definition) {
  return WorkbenchFormat.number(value, { digits: definition.precision, trim: true });
}

function formatMetricValue(value, definition, state) {
  if (value === null) return metricState[state] || '完整值待确认';
  return definition.unit === '%' ? WorkbenchFormat.percent(value)
    : formatMetricNumber(value, definition) + (definition.unit ? ' ' + definition.unit : '');
}

function deltaText(delta, definition) {
  const effort = definition.source === 'runtime_operation_effort', different = delta.state === 'different_coverage';
  if (different && !effort) return delta.reason && delta.reason.message
    || (definition.source === 'archived_changeover_events' ? '比较的安排不同' : '工序已排齐的批次不同');
  if (delta.value === null || delta.state !== 'comparable' && !different) return '差值待确认';
  if (delta.value === 0) return (effort ? '相同' : '持平') + (different ? ' · 工序计量对象不同' : '');
  const value = Math.abs(delta.value) * (definition.unit === '%' ? 100 : 1), unit = definition.unit === '%' ? ' 个百分点' : definition.unit ? ' ' + definition.unit : '';
  const tiny = Number(value.toFixed(definition.precision)) === 0;
  const amount = WorkbenchFormat.number(tiny ? Math.pow(10, -definition.precision) : value, { digits: definition.precision, trim: true }) + unit;
  return (delta.value > 0 ? '增加' : '减少') + (tiny ? '不到 ' : ' ') + amount + (different ? ' · 工序计量对象不同' : '');
}

// 变化方向的中文：差值为空写“完整差值待确认”，有数（含 0）查方向词表。neutral 既交给没有差值的比较，也交给不评好坏的真实变化，
// 只看方向会把前者说成“变化”。与后端 decision_export_cells.delta_direction_text 同一读法。
function deltaDirectionText(delta) {
  return delta.value === null ? '完整差值待确认' : WorkbenchTerms.delta_directions[delta.direction];
}

function metricCoverage(metric, definition) {
  const unit = WorkbenchTerms.member_units[metric.member_unit];
  const label = definition.key === 'weighted_tardiness_hours' ? '加权拖期' : definition.key === 'overdue_count' ? '超期' : definition.key === 'total_tardiness_hours' ? '拖期'
    : definition.key && definition.key.includes('setup_hours') ? '准备' : definition.key && definition.key.includes('processing_hours') ? '加工' : definition.label || '小计';
  const valueText = formatMetricValue(metric.value, definition, metric.state);
  const subtotalText = metric.known_subtotal === null ? null : formatMetricValue(metric.known_subtotal, definition);
  return {
    value: valueText,
    subtotal: subtotalText,
    pending: metric.unknown_count > 0 ? countText(metric.unknown_count) + ' ' + unit + '待确认' : valueText,
    known: metric.known_count > 0 && subtotalText !== null ? '已知' + label + ' ' + subtotalText : null,
    title: '已知 ' + countText(metric.known_count) + ' / ' + countText(metric.total_count) + ' ' + unit + '；待确认 ' + countText(metric.unknown_count) + ' ' + unit
  };
}

function Metric({ metric, definition, delta }) {
  const change = delta && deltaText(delta, definition);
  const deltaMessage = delta && delta.reason && delta.reason.message;
  const reasons = [...new Set([metric.reason && metric.reason.message, deltaMessage !== change ? deltaMessage : null].filter(Boolean))];
  const coverage = metricCoverage(metric, definition);
  return <><strong title={coverage.title}>{metric.value === null ? coverage.pending : coverage.value}</strong>
    {metric.value === null && coverage.known && <small>{coverage.known}</small>}
    {metric.value !== null && delta && <small className={'rd-change rd-' + delta.direction}>{change}</small>}
    {(metric.value === null || reasons.length > 0) && <details className="rd-metric-reasons"><summary>资料说明</summary>{metric.value === null && <><small>{coverage.title}</small><small>保存小计 {coverage.subtotal === null ? '未记录' : coverage.subtotal}</small>{delta && <small className={'rd-change rd-' + delta.direction}>{change}</small>}</>}{reasons.map(message => <small key={message}>{message}</small>)}</details>}</>;
}

function CompactValue({ metric, definition }) {
  const coverage = metricCoverage(metric, definition), label = metric.value === null ? coverage.pending : coverage.value;
  return <span className="rd-compact-value" data-metric-state={metric.state}><strong title={metric.value === null ? coverage.title + '；保存小计 ' + (coverage.subtotal === null ? '未记录' : coverage.subtotal) : label}>{label}</strong>
    {metric.value === null && coverage.known && <small>{coverage.known}</small>}</span>;
}

export { Metric, CompactValue, formatMetricNumber, formatMetricValue, deltaText, deltaDirectionText, metricCoverage, referenceNotice };
