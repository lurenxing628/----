import React from './shared/runtime/react.js';

const groups = {
  material: [['total', '物料总数', 'primary'], ['active', '启用', 'ok'], ['low_stock', '低库存', 'warn'], ['inactive', '停用', 'neutral']],
  op_int: [['internal', '自制工种', 'primary'], ['linked_machines', '关联设备', 'neutral'], ['available_operators', '可用人员', 'ok'], ['without_machines', '未关联设备', 'warn']],
  op_ext: [['external', '外协工种', 'primary'], ['available_suppliers', '可用供应商', 'ok'], ['merged', '合并周期规则', 'neutral'], ['separate', '分别周期规则', 'neutral']],
  machine: [['total', '设备总数', 'primary'], ['active', '可用', 'ok'], ['maintain', '停机', 'warn'], ['groups', '设备组', 'neutral']],
  operator: [['total', '人员总数', 'primary'], ['active', '在岗', 'ok'], ['leave', '请假', 'warn'], ['skills', '技能登记', 'neutral']],
  supplier: [['total', '供应商总数', 'primary'], ['active', '启用', 'ok'], ['pending_review', '待复核', 'warn'], ['inactive', '停用', 'neutral']]
};
function ResourceMetrics({ node, data }) {
  return <div className="statline wb-metrics" style={{ '--wb-columns': 4 }}>
    {groups[node].map(([key, label, tone]) => {
      const known = Boolean(data) && key !== 'low_stock';
      const reason = data ? data.metrics.basis[key] : undefined;
      return <div key={key} className="stat wb-metric" data-tone={known ? tone : 'neutral'} title={reason}>
        <span className="sl wb-metric-label">{label}</span>
        <span className="sv wb-metric-value" style={!known ? { fontSize: 16 } : undefined}>{!data ? '未读取' : known ? data.metrics.counts[key] : '未设阈值'}</span>
      </div>;
    })}
  </div>;
}

export { ResourceMetrics };
export default ResourceMetrics;
