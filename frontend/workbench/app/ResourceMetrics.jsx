import React from './shared/runtime/react.js';

// 每类资料的统计卡都取后端这次读取真实算出的计数；物料没有低库存口径，不设这张卡。设备页的设备组数是筛选范围内设备实际绑定的组数。
const groups = {
  material: [
    ['total', '物料总数', 'primary'],
    ['active', '启用', 'ok'],
    ['inactive', '停用', 'neutral'],
  ],
  op_int: [
    ['internal', '自制工种', 'primary'],
    ['linked_machines', '关联设备', 'neutral'],
    ['available_operators', '可用人员', 'ok'],
    ['without_machines', '未关联设备', 'warn'],
  ],
  op_ext: [
    ['external', '外协工种', 'primary'],
    ['available_suppliers', '可用供应商', 'ok'],
    ['merged', '合并周期规则', 'neutral'],
    ['separate', '分别周期规则', 'neutral'],
  ],
  machine: [
    ['total', '设备总数', 'primary'],
    ['active', '可用', 'ok'],
    ['maintain', '停机', 'warn'],
    ['groups', '已关联设备组', 'neutral'],
  ],
  operator: [
    ['total', '人员总数', 'primary'],
    ['active', '在岗', 'ok'],
    ['leave', '请假', 'warn'],
    ['skills', '技能登记', 'neutral'],
  ],
  supplier: [
    ['total', '供应商总数', 'primary'],
    ['active', '启用', 'ok'],
    ['pending_review', '待复核', 'warn'],
    ['inactive', '停用', 'neutral'],
  ],
};
function ResourceMetrics({ node, data }) {
  return (
    <div className="statline wb-metrics" style={{ '--wb-columns': groups[node].length }}>
      {groups[node].map(([key, label, tone]) => (
        <div
          key={key}
          className="stat wb-metric"
          data-tone={data ? tone : 'neutral'}
          title={data ? data.metrics.basis[key] : undefined}
        >
          <span className="sl wb-metric-label">{label}</span>
          <span className="sv wb-metric-value" style={!data ? { fontSize: 16 } : undefined}>
            {data ? data.metrics.counts[key] : '未读取'}
          </span>
        </div>
      ))}
    </div>
  );
}

export { ResourceMetrics };
export default ResourceMetrics;
