import WorkbenchTerms from './WorkbenchTerms.js';

// 一道安排由谁执行的唯一展示出口：计划甘特、候选甘特、试调、实际甘特、现场记录、值班台与报表的条形副标题、悬浮、详情、搜索文字与外协泳道名都从这里取。
// source 是这一版安排冻结的工序来源：internal 自制由本厂设备、人员承接；external 外协由外协供应商承接，不占本厂设备与人员。
// 外协一侧的名称用这一版安排冻结的供应商名，由调用方按自己的数据传入：正式计划、候选、实际甘特、值班台读任务的 supplier_label，
// 试调的原安排读 task.original.supplier_label、调整后读 task.supplier_label，现场任务读 planned_supplier_label；没记供应商写“未指定外协供应商”。
// 自制一侧的设备、人员文字（含各页自己的缺省说法）由调用方给出，这里原样返回。说法与后端 core/services/report/plan_labels.py 同字。
const terms = WorkbenchTerms.arrangement_executors;

const isExternal = (source) => source === 'external';
// 外协供应商名称本身（详情行、表格的供应商列）。
const supplierName = (label) => label || terms.unassigned_supplier;
// 一句话说明这道外协工序由谁承接（条形副标题、悬浮、计划资源列），与后端 _planned_resource_label 同形。
const supplierText = (label) => (label ? terms.supplier + '：' + label : terms.unassigned_supplier);
// 本厂设备或人员位置：外协写“不适用”，自制原样返回调用方给的文字。
const slot = (source, internalText) => (isExternal(source) ? terms.not_applicable : internalText);
// 外协供应商位置（与 slot 对称）：自制写“不适用”，外协写冻结的供应商名，没记写“未指定外协供应商”；
// 与后端实际甘特导出 _planned_executor 的「计划外协供应商」一格同字。
const supplierSlot = (source, label) => (isExternal(source) ? supplierName(label) : terms.not_applicable);
// 计划资源一格：外协写供应商说明，自制原样返回调用方拼好的设备、人员文字。
const summary = (source, supplierLabel, internalText) =>
  isExternal(source) ? supplierText(supplierLabel) : internalText;
// 搜索文字：外协按冻结的供应商名能搜到，自制按调用方给的设备、人员名称。
const searchWords = (source, { supplier, machine, operator }) =>
  isExternal(source) ? [supplier || ''] : [machine, operator];

const ArrangementExecutor = Object.freeze({
  terms,
  isExternal,
  supplierName,
  supplierText,
  slot,
  supplierSlot,
  summary,
  searchWords,
});
export default ArrangementExecutor;
