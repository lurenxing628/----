import M from './RunCandidateModel.js';
import F from './WorkbenchFormat.js';
import { deltaText as baseDeltaText } from './RunDecisionMetrics.jsx';

const ratios = new Set(['utilization_ratio', 'demand_ratio', 'peak_utilization', 'known_utilization_ratio']);

function scalar(value, key) {
  return value === null || value === undefined ? '未知' : ratios.has(key) ? F.percent(value) : M.number(value);
}

function metricState(value, key) {
  return key === 'balance_cv' ? value.balance_state : ratios.has(key) && value.available_hours === 0 ? 'not_applicable' : value.state;
}

function metricText(value, key) {
  return value[key] === null && metricState(value, key) === 'not_applicable' ? ratios.has(key) && value.available_hours === 0 ? '不适用（无可排时段）' : '不适用' : scalar(value[key], key);
}

function deltaText(value, key) {
  if (value === null || value === undefined) return '差值未知';
  if (value === 0) return '持平';
  return baseDeltaText({ value, state: 'comparable' }, { unit: ratios.has(key) ? '%' : key.endsWith('_hours') ? '小时' : '', precision: 3 });
}

// 资源计数的名称和单位只取后端下发的指标定义（decision_metrics.py 按设备、人员各给一条）。
function metricDefinition(field, kind, definitions) {
  return definitions.find(row => row.key === kind + '_' + field);
}

export { scalar, metricText, deltaText, metricDefinition };
