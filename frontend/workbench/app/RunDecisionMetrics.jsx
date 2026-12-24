import React from './shared/runtime/react.js';
import M from './RunCandidateModel.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

const metricState = { unavailable: '资料未记录', not_applicable: '本范围不适用', partial: '完整值待确认' };
const STABILITY_METRIC_KEYS = new Set(['changed_operation_count', 'machine_change_count']);
const countText = (value) => (value === null || value === undefined ? '资料未记录' : M.number(value));

function isUnknownStabilityBaseline(key, reason) {
  return STABILITY_METRIC_KEYS.has(key) && Boolean(reason && reason.code === 'no_admission_baseline');
}

function referenceNotice(data) {
  return data.scope.comparison_mode === 'admission_official' ? '排产时尚无正式计划。' : '选定对比基准后显示差值。';
}

function formatMetricNumber(value, definition) {
  return WorkbenchFormat.number(value, { digits: definition.precision, trim: true });
}

function formatMetricValue(value, definition, state) {
  if (value === null) return metricState[state] || '完整值待确认';
  return definition.unit === '%'
    ? WorkbenchFormat.percent(value)
    : formatMetricNumber(value, definition) + (definition.unit ? ' ' + definition.unit : '');
}

// 只写差值本身：两侧不适用写“本范围不适用”；首次排产无正式基准的稳定性指标写“未知”；比较范围不同（工序计量对象不同的工时除外）写“比较范围不同”；其余缺值写“差值待确认”。
function deltaValueText(delta, definition) {
  if (delta.state === 'not_applicable') return WorkbenchTerms.delta_states.not_applicable;
  if (isUnknownStabilityBaseline(definition.key || definition.metric_key, delta.reason)) return '未知';
  const effort = definition.source === 'runtime_operation_effort',
    different = delta.state === 'different_coverage';
  if (different && !effort) return WorkbenchTerms.delta_states.different_coverage;
  if (delta.value === null || (delta.state !== 'comparable' && !(different && effort))) return '差值待确认';
  const scaled = delta.value * (definition.unit === '%' ? 100 : 1);
  const unit = definition.unit === '%' ? ' 个百分点' : definition.unit ? ' ' + definition.unit : '';
  return (
    WorkbenchFormat.directionalDelta(scaled, {
      digits: definition.precision,
      trim: true,
      positive: '增加',
      negative: '减少',
      zero: effort ? '相同' : '持平',
      unit,
    }) + (different ? ' · 两侧统计的工序不一致' : '')
  );
}

// 差值格的完整说法：比较范围不同（工时除外）固定保留状态主词“比较范围不同”，有具体原因时拼接原因原文；其余同 deltaValueText。
function deltaText(delta, definition) {
  if (delta.state === 'different_coverage' && definition.source !== 'runtime_operation_effort') {
    return WorkbenchTerms.different_coverage_text(delta.reason);
  }
  return deltaValueText(delta, definition);
}

// 变化方向的中文：两侧不适用或无数值的比较范围不同按共同状态词表写，其余差值为空写“完整差值待确认”，有数（含 0）查方向词表。neutral 既交给没有差值的
// 比较，也交给不评好坏的真实变化，只看方向会把前者说成“变化”（XLSX 导出已在独立状态列写“比较范围不同”，方向列仍按导出契约写“完整差值待确认”）。
function deltaDirectionText(delta) {
  if (delta.state === 'not_applicable' || (delta.state === 'different_coverage' && delta.value === null)) {
    return WorkbenchTerms.delta_states[delta.state];
  }
  return delta.value === null ? '完整差值待确认' : WorkbenchTerms.delta_directions[delta.direction];
}

function metricCoverage(metric, definition) {
  const unit = WorkbenchTerms.member_units[metric.member_unit];
  const label =
    definition.key === 'weighted_tardiness_hours'
      ? '加权拖期'
      : definition.key === 'overdue_count'
        ? '超期'
        : definition.key === 'total_tardiness_hours'
          ? '总拖期'
          : definition.key && definition.key.includes('setup_hours')
            ? '准备'
            : definition.key && definition.key.includes('processing_hours')
              ? '加工'
              : definition.label || '小计';
  const unknownStability = metric.value === null && isUnknownStabilityBaseline(definition.key, metric.reason);
  const valueText = unknownStability ? '未知' : formatMetricValue(metric.value, definition, metric.state);
  const subtotalText = metric.known_subtotal === null ? null : formatMetricValue(metric.known_subtotal, definition);
  return {
    value: valueText,
    subtotal: subtotalText,
    pending: unknownStability
      ? '未知'
      : metric.unknown_count > 0
        ? countText(metric.unknown_count) + ' ' + unit + '待确认'
        : valueText,
    known: metric.known_count > 0 && subtotalText !== null ? '已知' + label + ' ' + subtotalText : null,
    title:
      '已知 ' +
      countText(metric.known_count) +
      ' / ' +
      countText(metric.total_count) +
      ' ' +
      unit +
      '；待确认 ' +
      countText(metric.unknown_count) +
      ' ' +
      unit,
  };
}

function Metric({ metric, definition, delta }) {
  const change = delta && deltaText(delta, definition);
  const deltaMessage = delta && delta.reason && delta.reason.message;
  const reasons = [
    ...new Set(
      [
        metric.reason && metric.reason.message,
        deltaMessage && !change.includes(deltaMessage) ? deltaMessage : null,
      ].filter(Boolean),
    ),
  ];
  const coverage = metricCoverage(metric, definition);
  return (
    <>
      <strong title={coverage.title}>{metric.value === null ? coverage.pending : coverage.value}</strong>
      {metric.value === null && coverage.known && <small>{coverage.known}</small>}
      {metric.value !== null && delta && <small className={'rd-change rd-' + delta.direction}>{change}</small>}
      {(metric.value === null || reasons.length > 0) && (
        <details className="rd-metric-reasons">
          <summary>资料说明</summary>
          {metric.value === null && (
            <>
              <small>{coverage.title}</small>
              <small>保存小计 {coverage.subtotal === null ? '未记录' : coverage.subtotal}</small>
              {delta && <small className={'rd-change rd-' + delta.direction}>{change}</small>}
            </>
          )}
          {reasons.map((message) => (
            <small key={message}>{message}</small>
          ))}
        </details>
      )}
    </>
  );
}

function CompactValue({ metric, definition }) {
  const coverage = metricCoverage(metric, definition),
    label = metric.value === null ? coverage.pending : coverage.value;
  return (
    <span className="rd-compact-value" data-metric-state={metric.state}>
      <strong
        title={
          metric.value === null
            ? coverage.title + '；保存小计 ' + (coverage.subtotal === null ? '未记录' : coverage.subtotal)
            : label
        }
      >
        {label}
      </strong>
      {metric.value === null && coverage.known && <small>{coverage.known}</small>}
    </span>
  );
}

export {
  Metric,
  CompactValue,
  formatMetricNumber,
  formatMetricValue,
  deltaText,
  deltaValueText,
  deltaDirectionText,
  metricCoverage,
  referenceNotice,
  isUnknownStabilityBaseline,
};
