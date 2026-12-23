import M from './RunCandidateModel.js';
import F from './WorkbenchFormat.js';
import { deltaText as baseDeltaText } from './RunDecisionMetrics.jsx';

const ratios = new Set(['utilization_ratio', 'demand_ratio', 'peak_utilization', 'known_utilization_ratio']);

function scalar(value, key) {
  return value === null || value === undefined ? '未知' : ratios.has(key) ? F.percent(value) : M.number(value);
}

// 比例只在这一侧确认没有可排容量时不适用（与后端 resource_ratio_deltas 的单侧判据一致）；缺安排或班表未知的 0 容量仍是未知。
function metricState(value, key) {
  return key === 'balance_cv'
    ? value.balance_state
    : ratios.has(key) && value.available_hours === 0 && (value.state === 'complete' || value.state === 'not_applicable')
      ? 'not_applicable'
      : value.state;
}

function metricText(value, key) {
  return value[key] === null && metricState(value, key) === 'not_applicable'
    ? ratios.has(key) && value.available_hours === 0
      ? '不适用（无可排时段）'
      : '不适用'
    : scalar(value[key], key);
}

function deltaDefinition(key) {
  return { unit: ratios.has(key) ? '%' : key.endsWith('_hours') ? '小时' : '', precision: 3 };
}

function deltaText(value, key) {
  if (value === null) return '差值未知';
  return baseDeltaText({ value, state: 'comparable' }, deltaDefinition(key));
}

// 带状态的差值（后端 metric_delta 与 resource_ratio_deltas：可比较、两侧不适用、缺值）与决策总览差值格同一读法：两侧不适用写“本范围不适用”，缺值写“差值待确认”。
function metricDeltaText(delta, key) {
  return baseDeltaText(delta, deltaDefinition(key));
}

// 三项比例与占用分布差异读带状态的差值（metric_deltas），其余时长与计数读数值差值（deltas）。
function differenceText(target, key) {
  return ratios.has(key) || key === 'balance_cv'
    ? metricDeltaText(target.metric_deltas[key], key)
    : deltaText(target.deltas[key], key);
}

// 资源计数的名称和单位只取后端下发的指标定义（decision_metrics.py 按设备、人员各给一条）。
function metricDefinition(field, kind, definitions) {
  return definitions.find((row) => row.key === kind + '_' + field);
}

export { scalar, metricText, metricDeltaText, differenceText, metricDefinition };
