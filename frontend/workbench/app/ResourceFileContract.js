import C from './resource-contract.js';
import M from './ResourceMaterialContract.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { failure } from './shared/contract/kit.js';
import WorkbenchTerms from './WorkbenchTerms.js';

const labels = { op_type: '工种', machine: '设备', operator: '人员', supplier: '供应商' };
// 提示按资源类型拼：工种没有工种列表这类关联列，不出现那句；设备权限只和设备、人员有关。
const importHint =
  '按编号更新已有资料，新增尚未登记的编号。文件里没有的记录保持原样。更新已有资料时，可写项目留空会保留原值。';
const codeListHint = '工种列表可填多个工种编号，用顿号分开。';
const authorizationHint = '设备权限需在人员或设备详情设置。';
// 人员的“技能已声明”这一格是否为空会参与导入解释；上传前拿不到后端说明，这里写清前提，再指向 Excel 模板的「填写说明」和说明书“人员”一节。
const operatorImportHint =
  '同时看机上限可填 1 到 16 的整数，新增留空默认为 1，已有记录留空保持原值，不能清除。原来没登记技能的人，在‘技能工种编号’填‘清除’时，保留‘技能已声明’这一格原样，仍算没登记。清空这一格或删掉这一列再导入，就算明确登记为没有技能。详见 Excel 模板的「填写说明」，或在“帮助”里打开“阅读整本说明书”看“人员”一节。';
const importHints = {
  machine: importHint + codeListHint + authorizationHint,
  operator: importHint + codeListHint + authorizationHint + operatorImportHint,
  supplier: importHint + codeListHint,
};
const templateHint = '模板的数据表只含表头。各列的填法见 Excel 模板的「填写说明」。';
const clearHints = {
  op_type: '外协周期策略和备注要清空，请填 \\N（大写）。',
  machine: '设备组编号要清空，请填 \\N（大写）。可做工种编号要全部移除，请填‘清除’。',
  operator: '班次编号要清空，请填 \\N（大写）。技能工种编号要全部移除，请填‘清除’。',
  supplier: '外协工种编号要全部移除，请填‘清除’。',
};
const detailFields = {
  skill_details: { op_type_code: '工种编号', skill_level: '技能级别', is_primary: '是否主要', created_at: '创建时间' },
  machine_authorizations: {
    machine_code: '设备编号',
    operator_code: '工号',
    skill_level: '技能级别',
    is_primary: '是否主要',
    created_at: '创建时间',
  },
};
function displayValue(key, value) {
  if (key === 'default_days') return WorkbenchFormat.number(value, { exact: true }) + ' 天';
  if (key === 'max_concurrent_machines') return value + ' 台';
  if (!C.own(detailFields, key)) return undefined;
  if (!value.length) return '未选';
  return value
    .map((item) =>
      Object.keys(detailFields[key])
        .map((field) => {
          let text = item[field];
          if (field === 'skill_level') text = WorkbenchTerms.skill_levels[text];
          else if (field === 'is_primary') text = WorkbenchTerms.primary_machine[text];
          return detailFields[key][field] + '：' + text;
        })
        .join(' · '),
    )
    .join('；');
}
function opTypeImportHint(category) {
  const label = WorkbenchTerms.op_type_categories[category];
  const both = WorkbenchTerms.op_type_categories.both;
  return (
    importHint +
    '当前入口归属可填' +
    label +
    '或' +
    both +
    '（新增留空默认' +
    label +
    '）；按每行实际归属决定是否可填外协周期策略。'
  );
}
function create(kind, category) {
  if (!C.own(labels, kind)) throw failure('不支持这类基础资料的文件操作。');
  const shared = M.create(kind, labels[kind]);
  return {
    ...shared,
    displayValue,
    resourceLabel: (value) => C.resourceName(kind, value),
    templateHint: templateHint + clearHints[kind],
    importHint: kind === 'op_type' ? opTypeImportHint(category) : importHints[kind],
  };
}
const APSResourceFile = { create };
export { APSResourceFile, create };
export default APSResourceFile;
